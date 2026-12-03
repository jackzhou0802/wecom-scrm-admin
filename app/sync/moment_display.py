# -*- coding: utf-8 -*-
"""朋友圈门店日报同步引擎（feat/moment-store-daily，2026-11-30）。

五阶段拉取（口径照参考任务 WorkBuddy「朋友圈日报每日刷新」moment_pipeline.py，
仅搬数据获取方式；2026-12-01 降 API 改造：②③改本地优先）::

    ① list  get_moment_list(filter_type=2 企业+个人, 当日闭区间秒窗口, cursor 分页)
            ——稳态下日报唯一保底的 list 类调用（1~2 次/日，兼对账导入兜底）
    ② pair  企业发表 = 本地 receipt publish_status==1（0 API；无 receipt 回退
            get_moment_task API）；个人发表 = creator 单成员（本地无任务行不落明细）
    ③ reach interaction 已有行的 pair → 本地明细表 COUNT 聚合（0 API）；
            无行 → get_moment_customer_list(可见) + get_moment_send_result(送达) +
            get_moment_comments(评论/点赞) 补拉，并落库 wecom_moment_visible_detail /
            wecom_moment_send_detail / wecom_moment_interaction（interaction 行 =
            「该 pair 已完整同步」标记，下次 0 API）
    ④ agg   成员→门店（部门树上溯 is_store=1，复用 moment_alerts._user_store_map）
            → 按门店×日聚合 12 指标
    ⑤ upsert 落 wecom_moment_store_daily（(stat_date, store_dept_id) 唯一，覆盖幂等）

降 API 效果（0013）：企业 pair 明细首次拉取后永久复用，日报稳态 API 从
125 次/日（list+task展开+逐对×3）降至 ~30 次/日（list 1~2 + 个人对×3 + 缺失兜底）；
明细经 poller（refresh_moment_task 阶段②-a）与日报双入口落库，幂等互不重复。

性能设计（用户要求「尽可能快」）：
- 阶段②/③并发拉取：asyncio.Semaphore 有界并发（SCRM_MOMENT_DISPLAY_CONCURRENCY，
  默认 6），复用 call_with_retry 指数退避；单对失败计 0 继续不中断（参考任务同口径）
- 门店归属解析复用批量接口（两次查询防 N+1），聚合纯内存 dict 运算
- 落库 ORM 批量 upsert（先查当日已有行，命中更新/未命中插入；日行数≈门店数，
  量级小，无需方言级 INSERT...ON DUPLICATE）

口径契约（PRD/交接定稿，2026-11-30 用户裁决）：
- corp_cnt 口径B = 成员×任务 对数（≠任务条数）；个人发表 = creator 单成员估算
- 未送达 = Σ max(0, 可见−送达)；评论/点赞对已删朋友圈返回空按 0 计
- 无门店归属成员的 reach 数据不落表，台账 remark 记 unassigned 计数
- reach 缺失任务（如全组未发表）不补条数，台账记 missing_personal/missing_corp
- 数据不回填历史（get_moment_customer_list 保留约 30 天，趋势自上线日起积累）

台账：wecom_moment_store_daily_task 每次拉取登记一行（running→success/partial/failed），
remark 记 rows/unassigned/missing_*/api_calls/errors（「任务 success ≠ 有数据」落库行数佐证）。
"""
import asyncio
import logging
import os
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    WeComMomentInteraction,
    WeComMomentReceipt,
    WeComMomentSendDetail,
    WeComMomentStoreDaily,
    WeComMomentStoreDailyTask,
    WeComMomentTask,
    WeComMomentVisibleDetail,
)
from app.sync.moment_receipt import (
    _import_remote_moment,
    _upsert_interaction,
    bulk_upsert_send_details,
    bulk_upsert_visible_details,
)
from app.sync.retry import call_with_retry
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.sync.moment_display")

OPERATOR = "system"
SOURCE_SYNC = "sync"

# 有界并发：阶段②/③成员级拉取的并发上限（env 可调；client 读接口无共享限流器，
# 靠本信号量 + call_with_retry 控频；默认 6 对齐 SCRM_INIT_RATE_CONCURRENCY 线上调优值）
DEFAULT_CONCURRENCY = 6


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


DISPLAY_CONCURRENCY = _env_int("SCRM_MOMENT_DISPLAY_CONCURRENCY", DEFAULT_CONCURRENCY)

# 阶段③单 pair 分页保险丝：可见单页 ≤1000 / 送达单页 ≤3000（官方上限），
# 50 页帽 = 单 pair 可见 ≤5 万 / 送达 ≤15 万（参考任务同量级，防御死循环）
MOMENT_REACH_MAX_PAGES = _env_int("SCRM_MOMENT_REACH_MAX_PAGES", 50)


def day_bounds_ts(d: date) -> Tuple[int, int]:
    """统计日 → [当日 00:00, 次日 00:00 − 1s] 闭区间秒（参考任务 day_bounds 同口径）。"""
    start = int(datetime.combine(d, datetime.min.time()).timestamp())
    return start, int(datetime.combine(d + timedelta(days=1), datetime.min.time()).timestamp()) - 1


# ---------------------------------------------------------------------------
# 阶段 ①：moment list（filter_type=2 企业+个人，cursor 分页）
# ---------------------------------------------------------------------------
async def fetch_moment_list(client: Any, d: date) -> Tuple[List[Dict[str, Any]], int]:
    """moment list（filter_type=2 企业+个人，当日闭区间，cursor 分页）。

    返回 (moments, api_calls)——调用次数供台账 api_calls 观测（本地聚合改造后
    这是日报稳态下仅存的 list 类调用，1~2 次/日）。
    """
    start_ts, end_ts = day_bounds_ts(d)
    moments: List[Dict[str, Any]] = []
    api_calls = 0
    cursor = ""
    for _page in range(1000):  # 保险丝：官方 limit ≤20，1000 页足够
        page = await call_with_retry(
            lambda c=cursor: client.get_moment_list(
                start_ts, end_ts, filter_type=2, cursor=c,
            )
        )
        api_calls += 1
        moments.extend(page.get("moment_list") or [])
        cursor = page.get("next_cursor") or ""
        if not cursor:
            break
    return moments, api_calls


# ---------------------------------------------------------------------------
# 阶段 ②：成员展开（企业发表 get_moment_task；个人发表 creator 单成员）
# ---------------------------------------------------------------------------
async def _fetch_task_members(client: Any, moment_id: str) -> List[str]:
    """企业发表 moment_id → 已发表成员 userid 列表（cursor 分页）。"""
    members: List[str] = []
    cursor = ""
    for _page in range(100):  # 单任务成员 ≤1000，limit 1000 一页足够
        page = await call_with_retry(
            lambda c=cursor: client.get_moment_task(moment_id, cursor=c)
        )
        for row in page.get("task_list") or []:
            if row.get("publish_status") == 1 and row.get("userid"):
                members.append(str(row["userid"]))
        cursor = page.get("next_cursor") or ""
        if not cursor:
            break
    return members


async def fetch_senders(client: Any, moments: List[Dict[str, Any]],
                        sem: asyncio.Semaphore) -> Tuple[Dict[str, List[str]], int]:
    """moment_id → 已发表成员列表（并发有界）。返回 ({mid: [uid...]}, api_calls)。

    企业发表 get_moment_task 失败 → 该任务按 0 成员继续（reach 自然缺失，
    计入 missing_corp；参考任务同口径，不中断整批）。
    """
    tasks: Dict[str, List[str]] = {}
    api_calls = 0

    async def _one(mid: str, create_type: Any, creator: str) -> None:
        nonlocal api_calls
        if create_type == 1:  # 个人发表：creator 单成员（参考任务同口径）
            tasks[mid] = [creator] if creator else []
            return
        async with sem:
            try:
                members = await _fetch_task_members(client, mid)
                api_calls += 1
            except WeComApiError as exc:
                logger.warning("朋友圈 %s 成员展开失败（errcode=%s），按缺失计", mid, exc.errcode)
                members = []
            except Exception:  # noqa: BLE001
                logger.exception("朋友圈 %s 成员展开异常，按缺失计", mid)
                members = []
        tasks[mid] = members

    await asyncio.gather(*(
        _one(str(m.get("moment_id")), m.get("create_type"), str(m.get("creator") or ""))
        for m in moments if m.get("moment_id")
    ))
    return tasks, api_calls


# ---------------------------------------------------------------------------
# 阶段 ③：reach（逐对 可见/送达/评论点赞；并发有界；失败计 0 不中断）
# ---------------------------------------------------------------------------
async def _fetch_pair(client: Any, mid: str, uid: str, sem: asyncio.Semaphore) -> Dict[str, Any]:
    """单个 (moment_id, userid) 对的三接口拉取（cursor 分页拉全量，页数有帽）。

    返回计数行 + 明细 id 列表（visible_ids/delivered_ids，供调用方落库 0013
    wecom_moment_visible_detail / wecom_moment_send_detail）；异常计 0（参考任务同口径）。
    注：原实现仅拉单页（可见单页上限 1000 / 送达 3000），对热门朋友圈会截断计数；
    本次改造顺带修正为分页拉全量。
    """
    rec: Dict[str, Any] = {
        "moment_id": mid, "userid": uid,
        "visible_cnt": 0, "delivered_cnt": 0, "comment_cnt": 0, "like_cnt": 0,
        "api_calls": 0, "error": "",
        "visible_ids": [], "delivered_ids": [],
    }
    async with sem:
        try:
            cursor = ""
            for _page in range(MOMENT_REACH_MAX_PAGES):
                vis = await call_with_retry(
                    lambda c=cursor: client.get_moment_customer_list(mid, uid, cursor=c)
                )
                rec["api_calls"] += 1
                for item in vis.get("customer_list") or []:
                    if not isinstance(item, dict):
                        continue
                    ext = str(item.get("external_userid") or "").strip()
                    if ext:
                        rec["visible_ids"].append(ext)
                cursor = vis.get("next_cursor") or ""
                if not cursor:
                    break
            rec["visible_cnt"] = len(rec["visible_ids"])

            cursor = ""
            for _page in range(MOMENT_REACH_MAX_PAGES):
                sent = await call_with_retry(
                    lambda c=cursor: client.get_moment_send_result(mid, uid, cursor=c)
                )
                rec["api_calls"] += 1
                for item in sent.get("customer_list") or []:
                    if not isinstance(item, dict):
                        continue
                    ext = str(item.get("external_userid") or "").strip()
                    if ext:
                        rec["delivered_ids"].append(ext)
                cursor = sent.get("next_cursor") or ""
                if not cursor:
                    break
            rec["delivered_cnt"] = len(rec["delivered_ids"])

            comments = await call_with_retry(
                lambda: client.get_moment_comments(mid, uid)
            )
            rec["comment_cnt"] = len(comments.get("comment_list") or [])
            rec["like_cnt"] = len(comments.get("like_list") or [])
            rec["api_calls"] += 1
        except WeComApiError as exc:
            # 修 sanitize_errmsg 传参 bug：须传 errmsg 字符串而非异常对象
            # （原实现 `sanitize_errmsg(exc)` 在 pair 级失败时 TypeError → 整批 failed）
            rec["error"] = sanitize_errmsg(exc.errmsg, limit=200) or f"errcode={exc.errcode}"
            logger.warning("reach 对 %s|%s 失败（errcode=%s），计 0 继续", mid, uid, exc.errcode)
        except Exception as exc:  # noqa: BLE001
            rec["error"] = str(exc)[:200]
            logger.exception("reach 对 %s|%s 异常，计 0 继续", mid, uid)
    return rec


async def fetch_reach(client: Any, moments: List[Dict[str, Any]],
                      senders: Dict[str, List[str]], sem: asyncio.Semaphore,
                      ) -> Tuple[List[Dict[str, Any]], int, int]:
    """全部 (moment, member) 对并发拉取。返回 (rows, api_calls, fail_count)。"""
    ctype = {str(m.get("moment_id")): m.get("create_type") for m in moments}
    pairs: List[Tuple[str, str]] = [
        (mid, uid) for mid, uids in senders.items() for uid in uids
    ]
    rows = await asyncio.gather(*(_fetch_pair(client, mid, uid, sem) for mid, uid in pairs))
    out = []
    fails = 0
    calls = 0
    for (mid, uid), rec in zip(pairs, rows):
        rec["create_type"] = ctype.get(mid)
        out.append(rec)
        calls += rec.get("api_calls") or 0
        if rec.get("error"):
            fails += 1
    return out, calls, fails


# ---------------------------------------------------------------------------
# 阶段 ②③（本地优先版，0013 降 API）：pair 集来自本地 receipt（企业发表）/
# creator（个人发表）；interaction 已有行的 pair 直接本地聚合计数（0 API），
# 无行才补拉三接口并落库 visible/send/interaction 明细
# ---------------------------------------------------------------------------
def _receipt_published_members(db: Session, task: WeComMomentTask) -> List[str]:
    """本地 receipt 中已发表成员（publish_status==1），0 API。"""
    rows = db.execute(
        select(WeComMomentReceipt.member_userid).where(
            WeComMomentReceipt.moment_task_id == task.id,
            WeComMomentReceipt.publish_status == 1,
        )
    ).scalars().all()
    return sorted({str(u or "").strip() for u in rows if str(u or "").strip()})


def _local_pair_counts(db: Session, task: WeComMomentTask, uid: str,
                       create_type: Any) -> Dict[str, Any]:
    """(task, member) 对的本地聚合计数——interaction 有行时 0 API。

    visible/delivered 从明细表 COUNT（poller 持续增量，比一次性拉取更完整）；
    comment/like 从 interaction 行；结构与 _fetch_pair 行同构（聚合函数无感切换）。
    """
    vis = db.execute(
        select(func.count()).select_from(WeComMomentVisibleDetail).where(
            WeComMomentVisibleDetail.moment_task_id == task.id,
            WeComMomentVisibleDetail.member_userid == uid,
        )
    ).scalar() or 0
    sent = db.execute(
        select(func.count()).select_from(WeComMomentSendDetail).where(
            WeComMomentSendDetail.moment_task_id == task.id,
            WeComMomentSendDetail.member_userid == uid,
        )
    ).scalar() or 0
    inter = db.execute(
        select(WeComMomentInteraction).where(
            WeComMomentInteraction.moment_task_id == task.id,
            WeComMomentInteraction.member_userid == uid,
        )
    ).scalar_one_or_none()
    return {
        "moment_id": task.moment_id, "userid": uid,
        "visible_cnt": int(vis), "delivered_cnt": int(sent),
        "comment_cnt": inter.comment_cnt if inter else 0,
        "like_cnt": inter.like_cnt if inter else 0,
        "api_calls": 0, "create_type": create_type, "error": "",
    }


def _persist_pair_details(db: Session, task: WeComMomentTask, uid: str,
                          rec: Dict[str, Any], now: datetime) -> None:
    """_fetch_pair 明细落库：visible/send 行级 + interaction pair 标记。

    仅在有本地任务行可挂时调用（个人发表无本地行，内存聚合不落库）。
    interaction 行写入即「该 pair 已完整同步」，后续日报/poller 幂等跳过。
    行级明细走批量 upsert（热路径优化，见 moment_receipt.bulk_upsert_*）。
    """
    from app.sync.moment_receipt import (
        _upsert_interaction,
        bulk_upsert_send_details,
        bulk_upsert_visible_details,
    )
    visible_ids = rec.get("visible_ids") or []
    if visible_ids:
        bulk_upsert_visible_details(db, task, uid, visible_ids, now)
    delivered_ids = rec.get("delivered_ids") or []
    if delivered_ids:
        bulk_upsert_send_details(db, task, uid, delivered_ids, now)
    _upsert_interaction(db, task, uid, rec.get("comment_cnt") or 0,
                        rec.get("like_cnt") or 0, now)


def _interaction_pairs(db: Session, task_id: int) -> Set[str]:
    """已完整同步的 pair 集合（member_userid 列表）。"""
    rows = db.execute(
        select(WeComMomentInteraction.member_userid).where(
            WeComMomentInteraction.moment_task_id == task_id,
        )
    ).scalars().all()
    return {str(u or "").strip() for u in rows if str(u or "").strip()}


async def fetch_reach_local(db: Session, client: Any, moments: List[Dict[str, Any]],
                            sem: asyncio.Semaphore,
                            ) -> Tuple[List[Dict[str, Any]], int, int, int]:
    """本地优先 reach 拉取。返回 (rows, api_calls, fail_count, total_pairs)。

    pair 来源与现状口径一致（参考 pipeline）：
    - 企业发表（create_type!=1）：本地任务 receipt 的 publish_status==1 成员；
      本地无任务行 → 导入（_import_remote_moment，幂等）后仍无 receipt →
      回退 get_moment_task API 展开（1 次调用，缺失计 missing_corp 同现状）
    - 个人发表（create_type==1）：creator 单成员（本地不落明细，内存聚合）
    计数来源：interaction 有行 → 本地聚合（0 API）；无行 → 三接口补拉并落库
    （有本地任务行的 pair），下次 0 API。
    """
    now = datetime.now()
    rows: List[Dict[str, Any]] = []
    api_calls = 0
    fails = 0
    total = 0

    # 待补拉任务：{(mid, uid): task or None}
    fetch_jobs: List[Tuple[str, str, Optional[WeComMomentTask]]] = []

    for m in moments:
        mid = str(m.get("moment_id") or "").strip()
        if not mid:
            continue
        ct = m.get("create_type")
        if ct == 1:  # 个人发表：creator 单成员（无本地任务行，永远走 API 内存聚合）
            creator = str(m.get("creator") or "").strip()
            if creator:
                total += 1
                fetch_jobs.append((mid, creator, None))
            continue
        # 企业发表：定位/导入本地任务行
        task = db.execute(
            select(WeComMomentTask).where(
                WeComMomentTask.moment_id == mid, WeComMomentTask.deleted == 0,
            )
        ).scalar_one_or_none()
        if task is None:
            task = _import_remote_moment(db, mid, m)
            if task is not None:
                try:
                    db.flush()  # 取 task.id（唯一键冲突已在导入函数内兜底返回 None）
                except Exception:  # noqa: BLE001
                    db.rollback()
                    task = db.execute(
                        select(WeComMomentTask).where(
                            WeComMomentTask.moment_id == mid, WeComMomentTask.deleted == 0,
                        )
                    ).scalar_one_or_none()
        if task is None:
            logger.warning("企业朋友圈 %s 无本地任务行且导入失败，按缺失计", mid)
            continue
        members = _receipt_published_members(db, task)
        if not members:
            # receipt 空（导入型历史/回执未拉）→ 回退 API 展开（同现状 fetch_senders 口径）
            try:
                members = await _fetch_task_members(client, mid)
                api_calls += 1
            except WeComApiError as exc:
                logger.warning("朋友圈 %s 成员展开失败（errcode=%s），按缺失计", mid, exc.errcode)
                members = []
            except Exception:  # noqa: BLE001
                logger.exception("朋友圈 %s 成员展开异常，按缺失计", mid)
                members = []
        synced = _interaction_pairs(db, task.id)
        for uid in members:
            total += 1
            if uid in synced:
                rows.append(_local_pair_counts(db, task, uid, ct))
            else:
                fetch_jobs.append((mid, uid, task))

    # 补拉并发执行（API 阶段不触 db；落库在 gather 后主协程串行做，会话非并发安全）
    if fetch_jobs:
        fetched = await asyncio.gather(*(
            _fetch_pair(client, mid, uid, sem) for mid, uid, _t in fetch_jobs
        ))
        for (mid, uid, task), rec in zip(fetch_jobs, fetched):
            rec["create_type"] = rec.get("create_type") or next(
                (m.get("create_type") for m in moments
                 if str(m.get("moment_id") or "") == mid), None)
            rows.append(rec)
            api_calls += rec.get("api_calls") or 0
            if rec.get("error"):
                fails += 1
            if task is not None and not rec.get("error"):
                _persist_pair_details(db, task, uid, rec, now)
            elif task is not None and rec.get("error"):
                # 拉取失败不写 interaction 标记（下轮自动重试）；已拉到的明细仍落库
                visible_ids = rec.get("visible_ids") or []
                if visible_ids:
                    bulk_upsert_visible_details(db, task, uid, visible_ids, now)
                delivered_ids = rec.get("delivered_ids") or []
                if delivered_ids:
                    bulk_upsert_send_details(db, task, uid, delivered_ids, now)

    return rows, api_calls, fails, total


# ---------------------------------------------------------------------------
# 阶段 ④：聚合（成员→门店，纯内存 dict 运算）
# ---------------------------------------------------------------------------
def aggregate_store_daily(db: Session, d: date, moments: List[Dict[str, Any]],
                          senders: Dict[str, List[str]],
                          reach_rows: List[Dict[str, Any]]) -> Tuple[List[dict], Dict[str, int]]:
    """reach 明细 → 门店×日聚合行 + 观测计数。

    - 门店归属：复用 moment_alerts._user_store_map（批量两次查询防 N+1）
    - 未归属成员不落表（unassigned 计数；2026-11-30 用户裁决）
    - corp_cnt 口径B：每个发表成员对每条企业任务计 1（= reach 对数）
    """
    # 延迟导入避免循环依赖（moment_alerts 不反向依赖本模块）
    from app.moment_alerts import _user_store_map

    uid_stores = _user_store_map(db, sorted({r["userid"] for r in reach_rows}))
    ctype = {str(m.get("moment_id")): m.get("create_type") for m in moments}

    agg: Dict[int, dict] = {}
    unassigned = 0
    senders_by_store: Dict[int, Set[str]] = defaultdict(set)
    for r in reach_rows:
        stores = uid_stores.get(r["userid"]) or {}
        if not stores:
            unassigned += 1
            continue
        undelivered = max(0, r["visible_cnt"] - r["delivered_cnt"])
        ct = r.get("create_type")
        for sid in stores:  # 成员多门店按门店重复计（人次口径，同列表送达列）
            a = agg.setdefault(sid, {
                "personal_cnt": 0, "corp_cnt": 0, "visible_cnt": 0,
                "corp_visible": 0, "personal_visible": 0, "delivered_cnt": 0,
                "undelivered_cnt": 0, "comment_cnt": 0, "like_cnt": 0,
                "api_calls": 0,
            })
            a["visible_cnt"] += r["visible_cnt"]
            a["delivered_cnt"] += r["delivered_cnt"]
            a["undelivered_cnt"] += undelivered
            a["comment_cnt"] += r["comment_cnt"]
            a["like_cnt"] += r["like_cnt"]
            a["api_calls"] += r["api_calls"]
            senders_by_store[sid].add(r["userid"])
            if ct == 1:
                a["personal_cnt"] += 1
                a["personal_visible"] += r["visible_cnt"]
            else:
                a["corp_cnt"] += 1
                a["corp_visible"] += r["visible_cnt"]

    records = []
    for sid in sorted(agg):
        a = agg[sid]
        records.append({
            "stat_date": d, "store_dept_id": sid,
            "personal_cnt": a["personal_cnt"], "corp_cnt": a["corp_cnt"],
            "sender_cnt": len(senders_by_store[sid]),
            "visible_cnt": a["visible_cnt"], "corp_visible": a["corp_visible"],
            "personal_visible": a["personal_visible"],
            "delivered_cnt": a["delivered_cnt"], "undelivered_cnt": a["undelivered_cnt"],
            "comment_cnt": a["comment_cnt"], "like_cnt": a["like_cnt"],
            "api_calls": a["api_calls"],
        })

    # 条数兜底观测：reach 缺失的任务不补条数只计数（参考任务 meta 同口径）
    reach_pairs = {f"{r['moment_id']}|{r['userid']}" for r in reach_rows}
    reach_mids = {r["moment_id"] for r in reach_rows}
    missing_personal = sum(
        1 for m in moments if m.get("create_type") == 1
        and f"{m.get('moment_id')}|{m.get('creator')}" not in reach_pairs
    )
    missing_corp = sum(
        1 for m in moments if m.get("create_type") == 0
        and str(m.get("moment_id")) not in reach_mids
    )
    counters = {
        "rows": len(records), "unassigned": unassigned,
        "missing_personal": missing_personal, "missing_corp": missing_corp,
    }
    return records, counters


# ---------------------------------------------------------------------------
# 阶段 ⑤：落库（ORM 批量 upsert，(stat_date, store_dept_id) 唯一，覆盖幂等）
# ---------------------------------------------------------------------------
def upsert_store_daily(db: Session, d: date, records: List[dict],
                       source: str = SOURCE_SYNC) -> int:
    """覆盖式写入当日门店日报行。返回落库行数。"""
    if not records:
        return 0
    existing = {
        row.store_dept_id: row
        for row in db.execute(
            select(WeComMomentStoreDaily).where(
                WeComMomentStoreDaily.stat_date == d,
                WeComMomentStoreDaily.store_dept_id.in_([r["store_dept_id"] for r in records]),
            )
        ).scalars().all()
    }
    fields = ("personal_cnt", "corp_cnt", "sender_cnt", "visible_cnt", "corp_visible",
              "personal_visible", "delivered_cnt", "undelivered_cnt",
              "comment_cnt", "like_cnt", "api_calls")
    now = datetime.now()
    upserted = 0
    for rec in records:
        row = existing.get(rec["store_dept_id"])
        if row is None:
            row = WeComMomentStoreDaily(stat_date=d, store_dept_id=rec["store_dept_id"],
                                        source=source, creator=OPERATOR, updater=OPERATOR)
            db.add(row)
        else:
            row.source = source
            row.updater = OPERATOR
        for f in fields:
            setattr(row, f, int(rec.get(f) or 0))
        upserted += 1
    db.flush()
    return upserted


# ---------------------------------------------------------------------------
# 主入口：五阶段串联 + 台账
# ---------------------------------------------------------------------------
async def run_moment_display_sync(db: Session, client: Any,
                                  stat_date: Optional[date] = None,
                                  source: str = SOURCE_SYNC) -> Dict[str, Any]:
    """执行一次门店日报拉取（阻塞至完成）。stat_date 缺省=昨日（T-1 口径）。

    返回 {"task_id", "stat_date", "status", "rows", "counters"}；
    台账 wecom_moment_store_daily_task 全程登记（running→success/partial/failed）。
    """
    d = stat_date or (date.today() - timedelta(days=1))
    task = WeComMomentStoreDailyTask(stat_date=d, status="running", creator=OPERATOR,
                                     updater=OPERATOR, remark="")
    db.add(task)
    db.commit()
    logger.info("朋友圈门店日报同步开始 task_id=%s stat_date=%s", task.id, d)

    sem = asyncio.Semaphore(max(1, DISPLAY_CONCURRENCY))
    status = "success"
    remark_parts: List[str] = []
    try:
        moments, list_api = await fetch_moment_list(client, d)
        # 本地优先：企业 pair 读 receipt/interaction（0 API），缺失 pair 才补拉三接口
        # 并落库 0013 明细；个人发表 pair 保持 API 内存聚合（本地无任务行不落明细）
        reach_rows, reach_api, fails, total = await fetch_reach_local(db, client, moments, sem)
        records, counters = aggregate_store_daily(db, d, moments, {}, reach_rows)
        rows = upsert_store_daily(db, d, records, source=source)
        db.commit()

        counters["api_calls"] = list_api + reach_api
        counters["fail_pairs"] = fails
        status = "partial" if (fails or counters["missing_personal"] or counters["missing_corp"]) \
            else "success"
        remark_parts = [
            f"rows={rows}", f"moments={len(moments)}", f"pairs={total}",
            f"unassigned={counters['unassigned']}",
            f"missing_personal={counters['missing_personal']}",
            f"missing_corp={counters['missing_corp']}",
            f"fail_pairs={fails}", f"api_calls={counters['api_calls']}",
        ]
        task.status = status
        task.total = total
        task.success = total - fails
        task.fail = fails
        task.end_time = datetime.now()
        task.remark = "；".join(remark_parts)
        db.add(task)
        db.commit()
        logger.info(
            "朋友圈门店日报同步完成 task_id=%s stat_date=%s status=%s %s",
            task.id, d, status, task.remark,
        )
        return {"task_id": task.id, "stat_date": d, "status": status,
                "rows": rows, "counters": counters}
    except WeComApiError as exc:
        db.rollback()
        task.status = "failed"
        task.end_time = datetime.now()
        task.remark = f"failed: errcode={exc.errcode} {sanitize_errmsg(exc)[:200]}"
        db.add(task)
        db.commit()
        logger.error("朋友圈门店日报同步失败 task_id=%s errcode=%s", task.id, exc.errcode)
        return {"task_id": task.id, "stat_date": d, "status": "failed", "rows": 0,
                "counters": {"error": exc.errcode}}
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        task.status = "failed"
        task.end_time = datetime.now()
        task.remark = f"failed: {str(exc)[:200]}"
        db.add(task)
        db.commit()
        logger.exception("朋友圈门店日报同步异常 task_id=%s", task.id)
        return {"task_id": task.id, "stat_date": d, "status": "failed", "rows": 0,
                "counters": {"error": str(exc)[:100]}}
