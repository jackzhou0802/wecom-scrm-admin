# -*- coding: utf-8 -*-
"""客户初始化引擎（W10 T2，w10_design.md §1.3）。

目标：60 万联系关系，从「逐客户 get（60 万次调用）」降为「约 6000+ 次 batch 调用」，
一次跑完，支持断点续跑。

流程（§1.3.3）：
① 白名单 get_follow_user_list（失败 → 任务 failed）
② 成员分片：≤100/片 → 建 shard 行（pending）
③ 逐 shard：batch/get_by_user(≤100 成员) cursor 分页 → entries
④ 共享 upsert_contact_details 落库（shard 级事务，每 shard 一次 commit）
⑤ shard 终态更新 + 主任务计数推进（进度可实时轮询）
⑥ 全 shard 终态 → 主任务 + wecom_sync_task 收尾（completed/failed/partial）

成员级失败隔离（不中断同步）：shard 批量调用失败 → 二分降级到单成员，只跳过
真正失败的成员（记 wecom_sync_log 留痕），同 shard 其余成员照常落库、shard 记 done；
成员已离职/不在可见范围（60111）属良性跳过不计失败。被跳过成员的新增关系由后续
客户增量同步自动补齐。仅鉴权类错误 / 接口整体异常（熔断）/ 落库异常才让 shard failed。

断点续跑语义（§1.3.1）：
- shard 失败自动重试 SCRM_INIT_SHARD_RETRY（默认 2）次（指数退避复用 retry.py 口径），
  超限终态 failed；不回滚其它 shard，不整装重来
- 全部 shard 终态后收尾：failed_shards==0 → completed；>0 → failed（可 resume）
- resume 只重跑非 done 分片；进程崩溃残留 running 分片置回 pending
- 初始化不做全量快照解除判定（首次全量无「上次快照」语义；重跑 shard 内 upsert 幂等 skip）

频控：初始化单独低并发（SCRM_INIT_RATE_CONCURRENCY 默认 2 + SCRM_INIT_RATE_INTERVAL
默认 0.1，纯 API 耗时 ≈ 15~30 分钟量级，60 万客户 ≈ 6000+ 次分页调用）。

安全：落库统一走 customer_common（加密盲索引/软删/占位成员口径单一来源，§六.6）；
日志一律 sanitize_errmsg 脱敏。
"""
import asyncio
import json
import logging
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    WeComCustomerInitShard,
    WeComCustomerInitTask,
    WeComSyncLog,
    WeComSyncTask,
)
from app.sync.contacts import _TaskTracker, _error_of
from app.sync.rule_tags import refresh_rule_tag_budget
from app.sync.customer_common import (
    OBJECT_CUSTOMER,
    entries_to_maps,
    refresh_customer_tags,
    upsert_contact_details,
)
from app.sync.retry import MEMBER_GONE_MSG, call_members_with_degrade, call_with_retry
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.sync.customer_init")

OBJECT_SHARD = "init_shard"
# 被跳过的成员对象日志类型（shard 完成但有成员失败/离职时留痕）
OBJECT_INIT_MEMBER_SKIP = "init_member_skip"

# 成员分片上限（batch/get_by_user 一次 ≤100 成员）
SHARD_MEMBER_LIMIT = 100

# shard 失败自动重试次数（指数退避；retry.py 同口径参数）
SHARD_RETRY_MAX = int(os.getenv("SCRM_INIT_SHARD_RETRY", "2"))
SHARD_RETRY_BASE = float(os.getenv("SCRM_INIT_RATE_INTERVAL", "0.1"))

# 初始化专用频控（低于全量同步；runner 构建 client 时使用）
INIT_RATE_CONCURRENCY = int(os.getenv("SCRM_INIT_RATE_CONCURRENCY", "2"))
INIT_RATE_INTERVAL = float(os.getenv("SCRM_INIT_RATE_INTERVAL", "0.1"))

# shard 并发度（T5 提速；env 可调）。并发只并行「batch 拉取 + 独立 Session 落库」，
# 落库经 asyncio.Lock 串行（避免共享客户跨 shard 并发 INSERT 撞 uk_external_userid），
# 计数由主协程 gather 后串行回写。
INIT_SHARD_CONCURRENCY = max(1, int(os.getenv("SCRM_INIT_SHARD_CONCURRENCY", "3")))

# 分片内对象日志的提交间隔（条；下限 50 = 通讯录同步的默认口径）。
# 原先沿用 _TaskTracker 默认的 50 条一提交：一个 1.6 万联系人的分片要提交 600+ 次，
# 且 Session 默认 expire_on_commit=True → 每次提交把会话内已加载的全部对象置为过期，
# 后续循环逐行触发 SELECT 重载（QA 实测单分片 5 万条单行 SELECT，落库 173 秒/片）。
# 默认 2000：配合 expire_on_commit=False 后单次提交已很便宜，这里只减少 fsync 次数；
# 分片仍是独立事务单元（失败整片回滚/重跑，upsert 幂等）。
SHARD_LOG_FLUSH_EVERY = max(50, int(os.getenv("SCRM_INIT_SHARD_FLUSH_EVERY", "2000")))


def _recover_stale_running_shards(db: Session, init_task_id: int) -> int:
    """进程崩溃恢复：残留 status=running 的分片置回 pending（running 只存在于
    持有者进程内存 + DB 快照，重启后视为未执行）。返回恢复的分片数。"""
    stale = db.execute(
        select(WeComCustomerInitShard).where(
            WeComCustomerInitShard.init_task_id == init_task_id,
            WeComCustomerInitShard.status == "running",
        )
    ).scalars().all()
    for shard in stale:
        shard.status = "pending"
        shard.error_msg = "进程重启恢复（running 状态视为未执行）"
    if stale:
        db.add_all(stale)
        db.flush()
        logger.warning("初始化任务 #%s 崩溃恢复：%s 个 running 分片置回 pending",
                       init_task_id, len(stale))
    return len(stale)


def recover_crashed_tasks(db: Session) -> int:
    """服务启动期崩溃恢复（w10_design.md §1.3.1，T5 压测 kill -9 链路实证缺口）。

    单进程架构：服务重启瞬间必然无活跃执行者，DB 中残留 status=running 的
    初始化/增量任务均为崩溃残留——不恢复则永久卡死（resume 路由仅放行
    failed/paused，且 running 总账任务持续阻塞 MUTEX_GROUP_INIT_DELTA 互斥组，
    触发任何新 init/delta 均 409）。

    - customer_init：主任务 + 总账 running → failed（可 resume），running 分片 → pending
    - customer_delta：总账 running → failed（可重新触发）

    返回恢复的任务数（供启动日志）。"""
    now = datetime.now()
    recovered = 0
    remark = "进程崩溃恢复（服务重启时残留 running，视为失败可续跑/重触发）"

    init_rows = db.execute(
        select(WeComCustomerInitTask).where(WeComCustomerInitTask.status == "running")
    ).scalars().all()
    for init_task in init_rows:
        _recover_stale_running_shards(db, init_task.id)
        init_task.status = "failed"
        init_task.end_time = now
        init_task.remark = remark[:255]
        db.add(init_task)
        task = db.get(WeComSyncTask, init_task.sync_task_id)
        if task is not None and task.status == "running":
            task.status = "failed"
            task.end_time = now
            task.remark = remark[:255]
            db.add(task)
        recovered += 1

    # 通讯录/客户全量等也跑在本进程内，重启后残留 running 会让再次触发一直 409
    for task_type in ("contact", "customer", "groups", "tags", "stats", "customer_delta"):
        rows = db.execute(
            select(WeComSyncTask).where(
                WeComSyncTask.task_type == task_type,
                WeComSyncTask.status == "running",
            )
        ).scalars().all()
        for task in rows:
            task.status = "failed"
            task.end_time = now
            task.remark = remark[:255]
            db.add(task)
            recovered += 1

    if recovered:
        db.commit()
        logger.warning("服务启动崩溃恢复：%s 个残留 running 任务置 failed（init %s）",
                       recovered, len(init_rows))
    return recovered


def _plan_shards(db: Session, init_task: WeComCustomerInitTask, whitelist: List[str],
                 operator: str) -> int:
    """成员分片：≤100/片 → 建 shard 行（pending）。返回总分片数（幂等：已有分片不重建）。"""
    existing = db.execute(
        select(WeComCustomerInitShard.id).where(
            WeComCustomerInitShard.init_task_id == init_task.id)
        .limit(1)
    ).scalar_one_or_none()
    if existing is not None:
        return init_task.total_shards
    for i in range(0, len(whitelist), SHARD_MEMBER_LIMIT):
        members = whitelist[i:i + SHARD_MEMBER_LIMIT]
        db.add(WeComCustomerInitShard(
            init_task_id=init_task.id,
            shard_index=i // SHARD_MEMBER_LIMIT,
            member_userids=json.dumps(members, ensure_ascii=False),
            member_count=len(members),
            status="pending",
        ))
    init_task.total_shards = (len(whitelist) + SHARD_MEMBER_LIMIT - 1) // SHARD_MEMBER_LIMIT
    init_task.total_members = len(whitelist)
    init_task.updater = operator
    db.flush()
    return init_task.total_shards


async def _fetch_shard_entries(
    client: Any, members: List[str]
) -> Tuple[List[Dict[str, Any]], Dict[str, WeComApiError]]:
    """单 shard batch/get_by_user cursor 分页 → (entries, failed)。

    API 级重试复用 retry.py；整批调用失败 → 二分降级到单成员：failed 为单成员仍
    失败者 {userid: WeComApiError}（调用方记日志并跳过），其余成员 entries 照常返回。
    鉴权类错误 / 接口整体异常（熔断）原样上抛 → shard failed（可 resume）。
    """

    async def _fetch_pages(sub: List[str]) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        cursor = ""
        while True:
            page = await call_with_retry(
                lambda m=sub, c=cursor: client.batch_get_by_user(m, c)
            )
            entries.extend(page.get("external_contact_list") or [])
            cursor = page.get("next_cursor") or ""
            if not cursor:
                break
        return entries

    return await call_members_with_degrade(members, _fetch_pages)


def _fail_init_task(db: Session, task_id: int, init_task_id: int,
                    error_code: str, error_msg: str) -> None:
    """初始化任务级失败（白名单拉取失败等）：主任务 + 总账同步收敛 failed。"""
    db.rollback()
    task = db.get(WeComSyncTask, task_id)
    init_task = db.get(WeComCustomerInitTask, init_task_id)
    remark = f"[{error_code}] {sanitize_errmsg(error_msg, limit=180) or ''}"
    if task is not None:
        task.status = "failed"
        task.end_time = datetime.now()
        task.remark = remark[:255]
        db.add(task)
    if init_task is not None:
        init_task.status = "failed"
        init_task.end_time = datetime.now()
        init_task.remark = remark[:255]
        db.add(init_task)
    db.add(WeComSyncLog(
        sync_task_id=task_id,
        object_type=OBJECT_CUSTOMER,
        object_key="*",
        action="skip",
        status=0,
        error_code=str(error_code)[:32],
        error_msg=sanitize_errmsg(error_msg, limit=255),
        sync_time=datetime.now(),
    ))
    db.commit()
    logger.error("客户初始化任务 #%s 失败：%s", task_id, remark)


def _persist_shard(session_factory: Any, task_id: int,
                   entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """线程池内执行：独立 Session + 本地 tracker（count_task=False）落库并提交。

    - 每 shard 独立 Session/事务：单 shard 失败回滚只回滚本 shard（不碰共享任务行）。
    - tracker 只缓冲本 shard 的 wecom_sync_log（逐条 INSERT，无跨 shard 行冲突），
      不写 wecom_sync_task 计数（由主协程 gather 后串行回写）。
    """
    s = session_factory()
    t = _TaskTracker(s, task_id, flush_every=SHARD_LOG_FLUSH_EVERY, count_task=False)
    try:
        contact_map, follow_info_map, relations = entries_to_maps(entries)
        result = upsert_contact_details(s, t, contact_map, follow_info_map,
                                        relations, t.now)
        refresh_customer_tags(s, result["customer_ids"], t.now)
        # 必须经 tracker 提交：把尚未达到提交阈值的尾部对象日志一并落库。
        # 原先直接 s.commit() 会丢掉每个分片末尾不足一批的日志（旧阈值 50 时最多丢 49 条）。
        t.commit()
        return {
            "customer_actions": result["customer_actions"],
            "follow_actions": result["follow_actions"],
            "counts": t.counts(),
        }
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


async def _run_shard(sem: asyncio.Semaphore, persist_lock: asyncio.Lock,
                     client: Any, session_factory: Any, task_id: int,
                     init_task_id: int, spec: Dict[str, Any]) -> Dict[str, Any]:
    """并发执行单分片：batch 拉取（Semaphore 限流 + 全局 RateLimiter）→ 独立 Session
    落库（persist_lock 串行，规避共享客户跨 shard 撞唯一键）→ 返回结果供主协程回写。

    spec 为纯数据（shard_id/members/shard_index），避免把主协程已过期 ORM 对象
    传入并发协程（过期对象惰性刷新会跨协程触碰主 Session）。
    """
    members: List[str] = spec["members"]
    attempts_used = 1
    ok = False
    code: str = ""
    msg: str = ""
    payload: Optional[Dict[str, Any]] = None
    skipped: List[Tuple[str, str, str, bool]] = []
    async with sem:
        for attempt_left in range(SHARD_RETRY_MAX + 1):
            if attempt_left > 0:
                attempts_used += 1
            try:
                shard_entries, shard_failed = await _fetch_shard_entries(client, members)
                # 单成员仍失败者：跳过并留痕（member_gone=离职/不可见，属良性）
                skipped = [
                    (
                        uid,
                        str(exc.errcode) if exc.errcode is not None else "WECOM",
                        exc.errmsg or "",
                        exc.member_gone,
                    )
                    for uid, exc in shard_failed.items()
                ]
                entries = shard_entries
                async with persist_lock:
                    payload = await asyncio.to_thread(
                        _persist_shard, session_factory, task_id, entries
                    )
                ok = True
                break
            except WeComApiError as exc:
                c2, m2 = _error_of(exc)
                code, msg = str(c2 or "WECOM"), m2
            except Exception as exc:  # noqa: BLE001
                code, msg = "INTERNAL", type(exc).__name__
                logger.exception("分片 #%s 执行异常 init_task=%s", spec["shard_index"], init_task_id)
            if attempt_left < SHARD_RETRY_MAX:
                delay = min(SHARD_RETRY_BASE * (2 ** attempt_left), 8.0)
                logger.warning("分片 #%s 第 %s 次失败（%s: %s），%.2fs 后重试",
                               spec["shard_index"], attempt_left + 1, code, msg, delay)
                await asyncio.sleep(delay)
    return {
        "shard_id": spec["shard_id"],
        "ok": ok,
        "code": code,
        "msg": msg,
        "attempts_used": attempts_used,
        "customer_actions": payload["customer_actions"] if ok else {},
        "follow_actions": payload["follow_actions"] if ok else {},
        "counts": payload["counts"] if ok else (0, 0, 0),
        "skipped_members": skipped if ok else [],
    }


async def run_customer_init(db: Session, client: Any, task_id: int,
                            init_task_id: int, *, resume: bool = False) -> str:
    """执行客户初始化（阻塞至完成）。返回总账任务最终状态。

    - client：ExternalContactClient 或任意实现 get_follow_user_list / batch_get_by_user 的可 mock 对象
    - init_task_id：主任务行（runner/resume 路由预先创建）
    - resume=True：崩溃/失败恢复路径——只重跑非 done 分片（不重新拉白名单）
    """
    tracker = _TaskTracker(db, task_id)
    init_task = db.get(WeComCustomerInitTask, init_task_id)
    if init_task is None:
        raise RuntimeError(f"初始化主任务 #{init_task_id} 不存在")
    logger.info("客户初始化开始 task_id=%s init_task_id=%s resume=%s", task_id, init_task_id, resume)

    # ---------------- ① 白名单（resume 复用已建分片，不重拉） ----------------
    if not resume:
        try:
            follow_users: List[Dict[str, Any]] = await call_with_retry(client.get_follow_user_list)
        except WeComApiError as exc:
            code, msg = _error_of(exc)
            _fail_init_task(db, task_id, init_task_id, code or "WECOM", msg)
            return "failed"
        except Exception as exc:  # noqa: BLE001
            code, msg = _error_of(exc)
            logger.exception("初始化白名单拉取异常 task_id=%s", task_id)
            _fail_init_task(db, task_id, init_task_id, code or "INTERNAL", msg)
            return "failed"

        whitelist = [str(u.get("userid")) for u in follow_users if u.get("userid")]
        if not whitelist:
            # 白名单为空：任务直接收尾（非失败，同 W4 口径）
            init_task.status = "completed"
            init_task.total_shards = 0
            init_task.progress = 100
            init_task.end_time = datetime.now()
            init_task.remark = "客户联系成员白名单为空（未配置可见范围或无成员开通权限）"
            db.add(init_task)
            task = tracker.task
            task.status = "success"
            task.end_time = datetime.now()
            task.remark = "客户联系成员白名单为空"
            db.add(task)
            tracker.commit()
            logger.info("客户初始化结束（白名单为空）task_id=%s", task_id)
            return "success"

        # ---------------- ② 分片建账（幂等） + 崩溃恢复 ----------------
        init_task.status = "running"
        init_task.start_time = datetime.now()
        db.add(init_task)
        db.flush()
        _plan_shards(db, init_task, whitelist, init_task.creator)
        _recover_stale_running_shards(db, init_task_id)
        tracker.commit()
    else:
        # resume：崩溃恢复 + 主任务拉起
        _recover_stale_running_shards(db, init_task_id)
        init_task.status = "running"
        if init_task.start_time is None:
            init_task.start_time = datetime.now()
        init_task.end_time = None
        db.add(init_task)
        tracker.commit()

    # ---------------- ③④⑤ 并发 shard 执行（独立 Session + 串行落库 + 串行回写） ----------------
    shards = db.execute(
        select(WeComCustomerInitShard)
        .where(WeComCustomerInitShard.init_task_id == init_task_id)
        .order_by(WeComCustomerInitShard.shard_index)
    ).scalars().all()

    engine = db.get_bind()
    # expire_on_commit=False（2026-11-26 初始化落库提速）：本 Session 仅 _persist_shard 独占使用，
    # 中途提交只为分段落对象日志，不与其它事务共享这些行（客户类任务互斥）。
    # SQLAlchemy 默认每次 commit 后把会话内全部对象置为过期，后续循环逐行 SELECT 重载——
    # QA 实测一个 1.6 万联系人的分片触发 1673 万次 _expire / 5 万条单行 SELECT，
    # 落库线程吃满一个核而数据库 91% 时间空闲，是初始化慢的真因（见
    # docs/perf_customer_init_persist_2026-11-26.md）。
    shard_session_factory = sessionmaker(bind=engine, autoflush=False,
                                         autocommit=False, future=True,
                                         expire_on_commit=False)

    # 先串行标记所有非 done 分片 running（落崩溃恢复快照）+ 记录 was_failed（resume 回减账）
    # spec 为纯数据快照（shard_id/members/shard_index），在 commit 前提取，避免并发协程
    # 触碰主 Session 的过期 ORM 对象。
    pending: List[Dict[str, Any]] = []
    was_failed_map: Dict[int, bool] = {}
    for shard in shards:
        if shard.status == "done":
            continue
        was_failed_map[shard.id] = shard.status == "failed"
        shard.status = "running"
        shard.attempt += 1
        shard.started_time = datetime.now()
        db.add(shard)
        pending.append({
            "shard_id": shard.id,
            "shard_index": shard.shard_index,
            "members": json.loads(shard.member_userids),
        })
    if pending:
        tracker.commit()  # 落 running 快照（崩溃后可见）

    # 并发执行：Semaphore 限流 batch 拉取（env 可调），persist_lock 串行落库
    # （规避共享客户跨 shard 并发 INSERT 撞 uk_external_userid 唯一键）
    #
    # 性能优化（P0）：as_completed 替代 gather。原实现等所有 shard 完成后才
    # 批量回写 customer_inserted/updated 等计数，导致用户看到分片 done 但计数
    # 纹丝不动。改为每完成一片立即回写主任务计数与总账，前端轮询实时可见。
    sem = asyncio.Semaphore(INIT_SHARD_CONCURRENCY)
    persist_lock = asyncio.Lock()
    shard_coros = [
        _run_shard(sem, persist_lock, client, shard_session_factory,
                   task_id, init_task_id, spec)
        for spec in pending
    ]

    skipped_failed_total = 0  # 因非离职原因被跳过的成员数（增量同步会自动补齐）
    skipped_gone_total = 0    # 因离职/不可见被跳过的成员数（良性）
    for coro in asyncio.as_completed(shard_coros):
        res = await coro
        init_task = db.get(WeComCustomerInitTask, init_task_id)  # 取最新（避免过期对象）
        shard = db.get(WeComCustomerInitShard, res["shard_id"])
        shard.finished_time = datetime.now()
        shard.attempt = max(shard.attempt, res["attempts_used"])  # 重试次数如实回填
        if res["ok"]:
            shard.status = "done"
            shard.error_code = None
            shard.error_msg = None
        else:
            shard.status = "failed"
            shard.error_code = res["code"][:32]
            shard.error_msg = sanitize_errmsg(res["msg"], limit=255)
        shard_skipped = res["skipped_members"]
        if shard_skipped:
            # 跳过成员留痕：对象级日志 + 分片备注（离职为良性 skip，其余计 fail）
            task_row = tracker.task
            for uid, code, msg, gone in shard_skipped:
                db.add(WeComSyncLog(
                    sync_task_id=task_id,
                    object_type=OBJECT_INIT_MEMBER_SKIP,
                    object_key=uid[:64],
                    action="skip",
                    status=1 if gone else 0,
                    error_code=code[:32],
                    error_msg=sanitize_errmsg(msg or MEMBER_GONE_MSG, limit=255),
                    sync_time=datetime.now(),
                ))
                if not gone:
                    task_row.fail = (task_row.fail or 0) + 1
            db.add(task_row)
            shard.error_msg = sanitize_errmsg(
                "跳过 %s 个失败成员：%s" % (
                    len(shard_skipped),
                    ",".join(u for u, *_ in shard_skipped[:5]) + ("…" if len(shard_skipped) > 5 else ""),
                ),
                limit=255,
            )
            db.add(shard)  # 与分片终态同事务提交（下方 tracker.commit）
            logger.warning("分片 #%s 完成，但跳过 %s 个失败成员：%s",
                           shard.shard_index, len(shard_skipped),
                           [(u, c, g) for u, c, _m, g in shard_skipped])
        skipped_failed_total += sum(1 for _u, _c, _m, g in shard_skipped if not g)
        skipped_gone_total += sum(1 for _u, _c, _m, g in shard_skipped if g)
        c_actions = res["customer_actions"]
        f_actions = res["follow_actions"]
        init_task.customer_inserted += sum(1 for a in c_actions.values() if a == "insert")
        init_task.customer_updated += sum(1 for a in c_actions.values() if a == "update")
        init_task.customer_skipped += sum(1 for a in c_actions.values() if a == "skip")
        init_task.follow_inserted += sum(1 for a in f_actions.values() if a == "insert")
        init_task.follow_updated += sum(1 for a in f_actions.values() if a == "update")
        init_task.finished_shards += 1
        if not res["ok"]:
            init_task.failed_shards += 1
        elif was_failed_map.get(res["shard_id"]):
            # resume 重跑成功：该分片曾计入失败账，回减（否则任务永远无法收敛 completed）
            init_task.failed_shards = max(0, init_task.failed_shards - 1)
        init_task.progress = int(init_task.finished_shards * 100 / max(1, init_task.total_shards))

        # 总账同步：每片完成也累加到 task（前端同步任务列表实时可见）
        task = tracker.task
        total, success, fail = res["counts"]
        task.total = (task.total or 0) + total
        task.success = (task.success or 0) + success
        task.fail = (task.fail or 0) + fail

        db.add_all([shard, init_task, task])
        tracker.commit()  # 每片完成即提交，前端轮询立即可见

    # 初始化走批量详情，没有规则组标签名称。收尾按额度开始补齐，其余留给增量任务。
    rule_n = await refresh_rule_tag_budget(db, client, [])

    # ---------------- ⑥ 全 shard 终态 → 收尾 ----------------
    init_task = db.get(WeComCustomerInitTask, init_task_id)
    task = tracker.task
    task.end_time = datetime.now()
    if init_task.failed_shards == 0:
        init_task.status = "completed"
        init_task.progress = 100
        skip_note = (
            (f"，跳过离职/不可见成员 {skipped_gone_total}" if skipped_gone_total else "")
            + (f"，跳过失败成员 {skipped_failed_total}（增量同步自动补齐）"
               if skipped_failed_total else "")
        )
        task.status = "partial" if skipped_failed_total else "success"
        task.remark = (
            f"初始化完成：{init_task.total_shards} 分片全部成功{skip_note}"
            f"{f'，规则组标签补齐 {rule_n}' if rule_n else ''}"
        )[:255]
    elif init_task.finished_shards > 0 and init_task.finished_shards > init_task.failed_shards:
        init_task.status = "failed"
        task.status = "partial"
        task.remark = (f"初始化部分成功：{init_task.failed_shards}/{init_task.total_shards} "
                       f"分片失败，可 resume 重跑非 done 分片")
    else:
        init_task.status = "failed"
        task.status = "failed"
        task.remark = (f"初始化失败：{init_task.failed_shards}/{init_task.total_shards} "
                       f"分片失败，可 resume 重跑非 done 分片")
    init_task.end_time = datetime.now()
    db.add_all([init_task, task])
    tracker.commit()
    logger.info(
        "客户初始化结束 task_id=%s init=%s/%s failed_shards=%s progress=%s",
        task_id, init_task.finished_shards, init_task.total_shards,
        init_task.failed_shards, init_task.progress,
    )
    return task.status
