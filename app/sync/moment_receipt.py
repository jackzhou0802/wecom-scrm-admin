# -*- coding: utf-8 -*-
"""朋友圈回执拉取与对账（PRD §3.4 P-03/P-01，moment_design §1.4/§5）。

两阶段（对齐 msg_receipt.py，但字段名/状态码全部取自 app.moment_contracts）：

阶段 A（resolve_moment_job，status=submitting 且有 jobid）：
① get_moment_task_result(jobid)：status 1/2 → 仅更新轮询元数据；
② status=3 → 守卫 result.moment_id 非空 → 写 moment_id / job_status=3 /
   invalid_sender_list / invalid_external_contact_list 快照，置 created；
③ result.errcode≠0 或 jobid 超 24h 未完成 → 置 failed（脱敏 errmsg 可查）。

阶段 B（refresh_moment_task，status=created/confirming/partial/done 且有 moment_id）：
① get_moment_task（moment_id，cursor 分页）→ task_list[]{userid, publish_status}
   upsert wecom_moment_receipt（(moment_task_id, member_userid) 唯一；
   publish_status 存官方两态 0/1，**不复用**群发 0-4 五态解析）
② 对 publish_status==1 的成员逐个 get_moment_send_result（cursor 分页）→
   customer_list[]{external_userid}（元素无 userid，成员维度由请求参数补）
   upsert wecom_moment_send_detail（(moment_task_id, member_userid, target_key) 唯一；
   external_userid 落库前 .strip()；每 500 行 flush 防单事务过大）
③ compute_status(total, published, current) 推进状态机（moment_contracts 纯函数）：
   全员已发表 → done；部分 → confirming；24h 窗口到期仍有未发表 → partial。

对账（sync_moment_list）：
get_moment_list（filter_type=0、近 30 天窗口、limit=20 分页）按 moment_id 匹配本地任务，
回填企微侧 create_time / create_type / visible_type；本地 created/confirming 任务查不到 →
suspicious_empty 告警（WARNING + 持久化 reconcile_flag 列，§10.7 #2；对账命中匹配置
NULL），**绝不自动置 done**（D3「0 条不是成功」）；结构认不出抛 MomentContractError(SHAPE)
由调用方显式失败（502 / 对账 failed），绝不静默按空结果处理。

触发形态：
- 后台轮询：app/sync/moment_poller.py（两阶段 + 定时对账）
- 手动刷新/对账：POST /api/v1/wecom/moments/{id}/refresh、/sync-list（复用本模块同一函数）

安全：secret 解密仅内存（build_moment_client）；异常消息脱敏；
回执数据无敏感明文（external_userid / 状态码）。
"""
import json
import logging
import time as time_mod
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select, text
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    SystemUser,
    WeComMember,
    WeComMomentInteraction,
    WeComMomentReceipt,
    WeComMomentSendDetail,
    WeComMomentTask,
    WeComMomentVisibleDetail,
)
from app.moment_contracts import (
    JOB_STATUS_FINISHED,
    KEY_CREATE_TIME,
    KEY_CREATE_TYPE,
    KEY_CREATOR,
    KEY_CUSTOMER_LIST,
    KEY_ERRCODE,
    KEY_ERRMSG,
    KEY_EXTERNAL_USERID,
    KEY_IMAGE,
    KEY_INVALID_EXTERNAL_CONTACT_LIST,
    KEY_INVALID_SENDER_LIST,
    KEY_LINK,
    KEY_MEDIA_ID,
    KEY_MOMENT_ID,
    KEY_MOMENT_LIST,
    KEY_NEXT_CURSOR,
    KEY_PUBLISH_STATUS,
    KEY_RESULT,
    KEY_STATUS,
    KEY_TASK_LIST,
    KEY_TEXT,
    KEY_CONTENT,
    KEY_USERID,
    KEY_VISIBLE_TYPE,
    KEY_VIDEO,
    MAX_MEMBERS_PER_REFRESH,
    MAX_SEND_RESULT_PAGES,
    MOMENT_JOB_TTL_HOURS,
    MOMENT_LIST_PAGE_SAFE,
    MOMENT_LIST_PAGE_LIMIT,
    MOMENT_STATUS_CONFIRMING,
    MOMENT_STATUS_CREATED,
    MOMENT_STATUS_DONE,
    MOMENT_STATUS_FAILED,
    MOMENT_STATUS_PARTIAL,
    MOMENT_STATUS_SUBMITTING,
    MOMENT_SYNC_WINDOW_DAYS,
    PUBLISH_STATUS_PUBLISHED,
    RECONCILE_FLAG_SUSPICIOUS_EMPTY,
    compute_status,
)
from app.sync.retry import call_with_retry
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.sync.moment_receipt")

OPERATOR = "admin"

# 对账只跟踪「可能仍在企微侧存在」的工作态（done/partial 视为已收敛，
# failed 为绝对终态；对账窗口内查不到工作态任务才告警）
SUSPICIOUS_STATUSES = (MOMENT_STATUS_CREATED, MOMENT_STATUS_CONFIRMING)


def _ts_to_dt(value: Any) -> Optional[datetime]:
    """企微 unix 秒时间戳 → datetime。"""
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value))
    except (TypeError, ValueError, OSError):
        return None


def _parse_json_list(raw: Optional[str]) -> List[str]:
    """解析任务 JSON 列表字段（损坏数据 → 空列表，按无数据口径处理）。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if not isinstance(data, list):
            return []
        return [str(x) for x in data if x]
    except (TypeError, ValueError):
        return []


def is_suspicious_empty(task: WeComMomentTask) -> bool:
    """任务是否被对账标记为「企微侧未查到」（reconcile_flag 持久化载体）。"""
    return (task.reconcile_flag or "") == RECONCILE_FLAG_SUSPICIOUS_EMPTY


class RefreshResult:
    """一轮刷新的结果摘要（手动刷新接口回显用）。"""

    def __init__(self, stage: str = "B") -> None:
        self.stage: str = stage
        self.receipt_count: int = 0
        self.published_members: int = 0
        self.unpublished_members: int = 0
        self.touched_customers: int = 0
        self.error: Optional[str] = None

    def message(self) -> str:
        if self.error:
            if self.stage == "A":
                return f"创建结果查询失败：{self.error}"
            return f"回执拉取失败：{self.error}"
        if self.stage == "A":
            return "企微创建结果已更新"
        return (
            f"回执已刷新：已发表成员 {self.published_members} 人、"
            f"未发表 {self.unpublished_members} 人、送达客户 {self.touched_customers} 个"
        )


def _is_expired(task: WeComMomentTask, now: Optional[datetime] = None) -> bool:
    """任务是否超出 24h 跟进窗口（创建时间起算；jobid 与成员确认窗口一致）。"""
    now = now or datetime.now()
    return (now - task.create_time) >= timedelta(hours=MOMENT_JOB_TTL_HOURS)


# ---------------------------------------------------------------------------
# 阶段 A：异步创建结果轮询（jobid → moment_id）
# ---------------------------------------------------------------------------
async def resolve_moment_job(db: Session, client: Any, task: WeComMomentTask) -> RefreshResult:
    """对 submitting 任务查询企微异步创建结果（get_moment_task_result）。

    - status 1/2（开始/创建中）→ 仅更新轮询元数据，不误推进（P-03-A1）
    - status 3 且 result.errcode==0 → 写 moment_id / job_status / invalid_* 快照，置 created
    - status 3 但 result.errcode≠0 → 置 failed（errcode/脱敏 errmsg 落库可查）
    - jobid 超 24h 仍未完成 → 置 failed（不再出站，jobid 已过期）
    - WeComApiError → 回滚本轮、记轮询元数据、error 入结果（状态机不推进）
    """
    result = RefreshResult(stage="A")
    if task.status != MOMENT_STATUS_SUBMITTING or not task.jobid:
        return result
    now = datetime.now()

    # jobid 24h 有效：超窗未完成直接失败，不再浪费出站（P-03-A2）
    if _is_expired(task, now):
        task.status = MOMENT_STATUS_FAILED
        task.fail_errcode = None
        task.fail_errmsg = "jobid 超 24 小时未返回创建结果（企微异步任务已过期）"
        task.last_poll_time = now
        task.poll_count = (task.poll_count or 0) + 1
        task.updater = OPERATOR
        db.add(task)
        db.commit()
        result.error = task.fail_errmsg
        logger.warning("朋友圈任务 jobid 过期置 failed task_id=%s jobid=%s", task.id, task.jobid)
        return result

    try:
        data = await call_with_retry(
            lambda: client.get_moment_task_result(task.jobid)
        )
    except WeComApiError as exc:
        db.rollback()
        task.last_poll_time = now
        task.poll_count = (task.poll_count or 0) + 1
        task.updater = OPERATOR
        db.add(task)
        db.commit()
        result.error = sanitize_errmsg(exc.errmsg, limit=200) or f"errcode={exc.errcode}"
        return result
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        task.last_poll_time = now
        task.poll_count = (task.poll_count or 0) + 1
        task.updater = OPERATOR
        db.add(task)
        db.commit()
        logger.exception("朋友圈创建结果查询异常 task_id=%s", task.id)
        result.error = f"{type(exc).__name__}"
        return result

    job_status = data.get(KEY_STATUS)
    if job_status != JOB_STATUS_FINISHED:
        # 1 开始 / 2 创建中：仅更新轮询元数据，等待下一轮（P-03-A1 不误推进）
        task.job_status = int(job_status) if job_status is not None else None
        task.last_poll_time = now
        task.poll_count = (task.poll_count or 0) + 1
        task.updater = OPERATOR
        db.add(task)
        db.commit()
        return result

    # status=3：result 必为 dict 且 moment_id 非空（客户端已守卫；此处双保险解析）
    payload = data.get(KEY_RESULT) or {}
    inner_errcode = payload.get(KEY_ERRCODE)
    if inner_errcode not in (None, 0):
        # 企微创建失败：result.errcode≠0 → failed（P-03-A2）
        task.status = MOMENT_STATUS_FAILED
        task.job_status = JOB_STATUS_FINISHED
        task.fail_errcode = inner_errcode if isinstance(inner_errcode, int) else None
        task.fail_errmsg = (sanitize_errmsg(payload.get(KEY_ERRMSG), limit=255) or "") or "企微创建朋友圈任务失败"
        task.last_poll_time = now
        task.poll_count = (task.poll_count or 0) + 1
        task.updater = OPERATOR
        db.add(task)
        db.commit()
        result.error = task.fail_errmsg
        logger.warning(
            "朋友圈任务创建失败 task_id=%s errcode=%s", task.id, task.fail_errcode
        )
        return result

    moment_id = str(payload.get(KEY_MOMENT_ID) or "").strip()
    if not moment_id:
        # D4：status=3 却拿不到 moment_id 绝不是成功（客户端层已抛 SHAPE，
        # 此处为直调/桩场景的最终防线——按 SHAPE 口径显式失败）
        db.rollback()
        task.last_poll_time = now
        task.poll_count = (task.poll_count or 0) + 1
        task.updater = OPERATOR
        db.add(task)
        db.commit()
        result.error = "企微返回创建完成但未提供 moment_id，已拒绝按成功处理"
        logger.error("朋友圈任务 status=3 无 moment_id task_id=%s", task.id)
        return result

    task.moment_id = moment_id
    task.job_status = JOB_STATUS_FINISHED
    task.status = MOMENT_STATUS_CREATED
    invalid_sender = payload.get(KEY_INVALID_SENDER_LIST)
    invalid_contact = payload.get(KEY_INVALID_EXTERNAL_CONTACT_LIST)
    task.invalid_sender_list = (
        json.dumps(invalid_sender, ensure_ascii=False) if invalid_sender else None
    )
    task.invalid_external_contact_list = (
        json.dumps(invalid_contact, ensure_ascii=False) if invalid_contact else None
    )
    task.last_receipt_time = now
    task.last_poll_time = now
    task.poll_count = (task.poll_count or 0) + 1
    task.updater = OPERATOR
    db.add(task)
    db.commit()
    logger.info("朋友圈任务创建完成 task_id=%s moment_id=%s", task.id, moment_id)
    return result


# ---------------------------------------------------------------------------
# upsert（begin_nested + IntegrityError 兜底，同 msg_receipt.py 口径）
# ---------------------------------------------------------------------------
def _upsert_receipt(
    db: Session, task: WeComMomentTask, item: Dict[str, Any], now: datetime
) -> None:
    """upsert 成员级回执（(moment_task_id, member_userid) 唯一）。

    先查后插 + SAVEPOINT 兜底：后台轮询与手动刷新并发窗口重叠时，
    后提交方撞 uk 抛 IntegrityError → savepoint 内提前暴露，捕获后重查转
    update，收敛为幂等（不抛 500）。
    """
    member_userid = str(item.get(KEY_USERID) or "").strip()
    if not member_userid:
        return
    publish_status = int(item.get(KEY_PUBLISH_STATUS) or 0)
    if publish_status not in (0, 1):
        publish_status = 1 if publish_status else 0
    row = db.execute(
        select(WeComMomentReceipt).where(
            WeComMomentReceipt.moment_task_id == task.id,
            WeComMomentReceipt.member_userid == member_userid,
        )
    ).scalar_one_or_none()
    if row is None:
        try:
            with db.begin_nested():
                db.add(
                    WeComMomentReceipt(
                        moment_task_id=task.id,
                        moment_id=task.moment_id,
                        member_userid=member_userid,
                        publish_status=publish_status,
                        sync_time=now,
                        creator=OPERATOR, updater=OPERATOR,
                    )
                )
                db.flush()
        except IntegrityError:
            row = db.execute(
                select(WeComMomentReceipt).where(
                    WeComMomentReceipt.moment_task_id == task.id,
                    WeComMomentReceipt.member_userid == member_userid,
                ).with_for_update()
            ).scalar_one_or_none()
            if row is None:  # 理论不可达（非本 uk 冲突），防御性上抛
                raise
        else:
            return
    row.publish_status = publish_status
    row.moment_id = task.moment_id
    row.sync_time = now
    row.updater = OPERATOR
    db.add(row)


def _upsert_send_detail(
    db: Session,
    task: WeComMomentTask,
    member_userid: str,
    external_userid: str,
    now: datetime,
) -> None:
    """upsert 送达明细（(moment_task_id, member_userid, target_key) 唯一）。

    external_userid 官方示例有尾随空格 → 调用方已 strip；空值跳过（脏数据不落库）。
    target_key 非空列 = external_userid（规避 SQLite NULL 唯一性陷阱）。
    """
    target_key = external_userid
    row = db.execute(
        select(WeComMomentSendDetail).where(
            WeComMomentSendDetail.moment_task_id == task.id,
            WeComMomentSendDetail.member_userid == member_userid,
            WeComMomentSendDetail.target_key == target_key,
        )
    ).scalar_one_or_none()
    if row is None:
        try:
            with db.begin_nested():
                db.add(
                    WeComMomentSendDetail(
                        moment_task_id=task.id,
                        moment_id=task.moment_id,
                        member_userid=member_userid,
                        external_userid=external_userid,
                        target_key=target_key,
                        sync_time=now,
                        creator=OPERATOR, updater=OPERATOR,
                    )
                )
                db.flush()
        except IntegrityError:
            row = db.execute(
                select(WeComMomentSendDetail).where(
                    WeComMomentSendDetail.moment_task_id == task.id,
                    WeComMomentSendDetail.member_userid == member_userid,
                    WeComMomentSendDetail.target_key == target_key,
                ).with_for_update()
            ).scalar_one_or_none()
            if row is None:  # 理论不可达（非本 uk 冲突），防御性上抛
                raise
        else:
            return
    row.external_userid = external_userid
    row.moment_id = task.moment_id
    row.sync_time = now
    row.updater = OPERATOR
    db.add(row)


def _upsert_visible_detail(
    db: Session,
    task: WeComMomentTask,
    member_userid: str,
    external_userid: str,
    now: datetime,
) -> None:
    """upsert 可见明细（(moment_task_id, member_userid, target_key) 唯一）。

    与 _upsert_send_detail 同构：external_userid 调用方已 strip；空值跳过（脏数据不落库）。
    """
    target_key = external_userid
    row = db.execute(
        select(WeComMomentVisibleDetail).where(
            WeComMomentVisibleDetail.moment_task_id == task.id,
            WeComMomentVisibleDetail.member_userid == member_userid,
            WeComMomentVisibleDetail.target_key == target_key,
        )
    ).scalar_one_or_none()
    if row is None:
        try:
            with db.begin_nested():
                db.add(
                    WeComMomentVisibleDetail(
                        moment_task_id=task.id,
                        moment_id=task.moment_id,
                        member_userid=member_userid,
                        external_userid=external_userid,
                        target_key=target_key,
                        sync_time=now,
                        creator=OPERATOR, updater=OPERATOR,
                    )
                )
                db.flush()
        except IntegrityError:
            row = db.execute(
                select(WeComMomentVisibleDetail).where(
                    WeComMomentVisibleDetail.moment_task_id == task.id,
                    WeComMomentVisibleDetail.member_userid == member_userid,
                    WeComMomentVisibleDetail.target_key == target_key,
                ).with_for_update()
            ).scalar_one_or_none()
            if row is None:  # 理论不可达（非本 uk 冲突），防御性上抛
                raise
        else:
            return
    row.external_userid = external_userid
    row.moment_id = task.moment_id
    row.sync_time = now
    row.updater = OPERATOR
    db.add(row)


# 批量 upsert 分块大小（单语句 500 行，防 max_allowed_packet 与超大事务）
BULK_UPSERT_CHUNK = 500


def _bulk_upsert_details(
    db: Session,
    model: Any,
    rows: List[Dict[str, Any]],
    update_cols: List[str],
) -> int:
    """明细行批量 upsert 通用实现：MySQL INSERT ... ON DUPLICATE KEY UPDATE。

    - 按 uk 幂等：冲突行走 UPDATE 分支（与单行版「重查转 update」收敛语义一致）
    - 分块 500 行执行，防单语句过大；返回实际写入行数
    - 与单行版的差异：无 begin_nested 修复路径——uk 冲突由 ON DUPLICATE 原子处理，
      并发窗口下不再依赖 SELECT-then-INSERT（重试由调用方事务层兜底）
    """
    if not rows:
        return 0
    written = 0
    for i in range(0, len(rows), BULK_UPSERT_CHUNK):
        chunk = rows[i:i + BULK_UPSERT_CHUNK]
        stmt = mysql_insert(model).values(chunk)
        stmt = stmt.on_duplicate_key_update(**{
            col: getattr(stmt.inserted, col) for col in update_cols
        })
        db.execute(stmt)
        written += len(chunk)
    return written


def _dedup_detail_rows(
    external_userids: List[str],
    task: WeComMomentTask,
    member_userid: str,
    now: datetime,
) -> List[Dict[str, Any]]:
    """明细行去重与规范化：strip、去空、同批重复保留末次（与逐行 update 语义一致）。"""
    rows_map: Dict[str, Dict[str, Any]] = {}
    for ext in external_userids:
        ext = str(ext or "").strip()
        if not ext:
            continue  # 脏数据不落库（target_key 非空约束）
        rows_map[ext] = {
            "moment_task_id": task.id,
            "moment_id": task.moment_id,
            "member_userid": member_userid,
            "external_userid": ext,
            "target_key": ext,
            "sync_time": now,
            "creator": OPERATOR,
            "updater": OPERATOR,
        }
    return list(rows_map.values())


_DETAIL_UPDATE_COLS = ("external_userid", "moment_id", "sync_time", "updater")


def bulk_upsert_visible_details(
    db: Session,
    task: WeComMomentTask,
    member_userid: str,
    external_userids: List[str],
    now: datetime,
) -> int:
    """批量 upsert 可见明细（(moment_task_id, member_userid, target_key) 唯一）。

    热路径优化（0013 落库瓶颈）：ORM 逐行 SELECT+INSERT ~400 行/s →
    Core 批量 ON DUPLICATE KEY UPDATE 万行级/s。external_userid 调用方无需预 strip。
    """
    rows = _dedup_detail_rows(external_userids, task, member_userid, now)
    return _bulk_upsert_details(db, WeComMomentVisibleDetail, rows,
                                list(_DETAIL_UPDATE_COLS))


def bulk_upsert_send_details(
    db: Session,
    task: WeComMomentTask,
    member_userid: str,
    external_userids: List[str],
    now: datetime,
) -> int:
    """批量 upsert 送达明细（(moment_task_id, member_userid, target_key) 唯一）。"""
    rows = _dedup_detail_rows(external_userids, task, member_userid, now)
    return _bulk_upsert_details(db, WeComMomentSendDetail, rows,
                                list(_DETAIL_UPDATE_COLS))


def _upsert_interaction(
    db: Session,
    task: WeComMomentTask,
    member_userid: str,
    comment_cnt: int,
    like_cnt: int,
    now: datetime,
) -> None:
    """upsert 互动 pair 级汇总（(moment_task_id, member_userid) 唯一）。

    行存在即「该 pair 已完整同步」标记（visible/send/comments 均已拉取落库）——
    日报补拉与 poller 落库据此幂等跳过，防重复调 API（0013 迁移注释）。
    """
    row = db.execute(
        select(WeComMomentInteraction).where(
            WeComMomentInteraction.moment_task_id == task.id,
            WeComMomentInteraction.member_userid == member_userid,
        )
    ).scalar_one_or_none()
    if row is None:
        try:
            with db.begin_nested():
                db.add(
                    WeComMomentInteraction(
                        moment_task_id=task.id,
                        moment_id=task.moment_id,
                        member_userid=member_userid,
                        comment_cnt=int(comment_cnt or 0),
                        like_cnt=int(like_cnt or 0),
                        sync_time=now,
                        creator=OPERATOR, updater=OPERATOR,
                    )
                )
                db.flush()
        except IntegrityError:
            row = db.execute(
                select(WeComMomentInteraction).where(
                    WeComMomentInteraction.moment_task_id == task.id,
                    WeComMomentInteraction.member_userid == member_userid,
                ).with_for_update()
            ).scalar_one_or_none()
            if row is None:  # 理论不可达（非本 uk 冲突），防御性上抛
                raise
        else:
            return
    row.comment_cnt = int(comment_cnt or 0)
    row.like_cnt = int(like_cnt or 0)
    row.moment_id = task.moment_id
    row.sync_time = now
    row.updater = OPERATOR
    db.add(row)


# ---------------------------------------------------------------------------
# 阶段 B：回执与触达统计（moment_id → 成员发表 + 送达明细）
# ---------------------------------------------------------------------------
async def refresh_moment_task(db: Session, client: Any, task: WeComMomentTask) -> RefreshResult:
    """对单个任务执行一轮回执拉取 + 状态机推进（阻塞至完成）。

    - client：MomentClient 或任意实现 get_moment_task / get_moment_send_result
      的可 mock 对象
    - 无 moment_id 或 failed 终态 → 直接返回（不发起出站）
    - task_list 为空 → 不推进 done（D3-③「0 条不是成功」），保持当前状态待下轮
    - 拉取异常：整体回滚本轮变更，error 记入结果（状态机不推进）
    """
    result = RefreshResult(stage="B")
    if task.status == MOMENT_STATUS_FAILED or not task.moment_id:
        if not task.moment_id and task.status != MOMENT_STATUS_FAILED:
            result.error = "任务无 moment_id，无法拉取回执"
        return result

    now = datetime.now()
    moment_id = task.moment_id
    # ---------------- ① 成员级回执（cursor 分页） ----------------
    # 注：导入型历史发表（无 jobid）与企业任务同走本流程——41059 根因是客户端
    # 把 moment_id 发在 query（已修复为 body 传参，官方 93443 请求示例），
    # 修复后 get_moment_task 对企业发表的历史朋友圈同样返回成员执行情况
    task_list: List[Dict[str, Any]] = []
    cursor = ""
    try:
        while True:
            page = await call_with_retry(
                lambda c=cursor: client.get_moment_task(moment_id, cursor=c)
            )
            task_list.extend(page.get(KEY_TASK_LIST) or [])
            cursor = page.get(KEY_NEXT_CURSOR) or ""
            if not cursor or len(task_list) >= MAX_MEMBERS_PER_REFRESH * MOMENT_LIST_PAGE_SAFE:
                break
    except WeComApiError as exc:
        db.rollback()
        task.last_poll_time = now
        task.poll_count = (task.poll_count or 0) + 1
        task.updater = OPERATOR
        db.add(task)
        db.commit()
        result.error = sanitize_errmsg(exc.errmsg, limit=200) or f"errcode={exc.errcode}"
        return result
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        task.last_poll_time = now
        task.poll_count = (task.poll_count or 0) + 1
        task.updater = OPERATOR
        db.add(task)
        db.commit()
        logger.exception("朋友圈回执拉取异常 task_id=%s", task.id)
        result.error = f"{type(exc).__name__}"
        return result

    for item in task_list:
        if isinstance(item, dict):
            _upsert_receipt(db, task, item, now)

    # ---------------- ② 送达明细（已发表成员，cursor 分页） ----------------
    published_now: List[str] = []
    for item in task_list:
        if isinstance(item, dict) and int(item.get(KEY_PUBLISH_STATUS) or 0) == PUBLISH_STATUS_PUBLISHED:
            uid = str(item.get(KEY_USERID) or "").strip()
            if uid:
                published_now.append(uid)
    detail_rows = 0
    for uid in sorted(set(published_now))[:MAX_MEMBERS_PER_REFRESH]:
        # ---------------- ②-a 可见明细 + 互动（pair 幂等，0013 降 API） ----------------
        # interaction 已有行 = 该对已完整同步过（visible/send/comments 均落库）→ 跳过，
        # 不再重复调 customer_list/comments（send 明细仍每轮拉取，送达列表窗口内可能增长）
        try:
            has_interaction = db.execute(
                select(WeComMomentInteraction.id).where(
                    WeComMomentInteraction.moment_task_id == task.id,
                    WeComMomentInteraction.member_userid == uid,
                )
            ).scalar_one_or_none()
        except Exception:  # noqa: BLE001
            has_interaction = None  # 查询异常按未同步处理（宁可多拉不可漏拉）
        if has_interaction is None:
            visible_acc: List[str] = []
            pull_failed = False
            comment_cnt = 0
            like_cnt = 0
            try:
                vcursor = ""
                vpages = 0
                while vpages < MAX_SEND_RESULT_PAGES:
                    vpage = await call_with_retry(
                        lambda c=vcursor, u=uid: client.get_moment_customer_list(moment_id, u, cursor=c)
                    )
                    for c_item in vpage.get(KEY_CUSTOMER_LIST) or []:
                        if not isinstance(c_item, dict):
                            continue
                        ext = str(c_item.get(KEY_EXTERNAL_USERID) or "").strip()
                        if ext:
                            visible_acc.append(ext)
                    vcursor = vpage.get(KEY_NEXT_CURSOR) or ""
                    vpages += 1
                    if not vcursor:
                        break
                comments = await call_with_retry(
                    lambda u=uid: client.get_moment_comments(moment_id, u)
                )
                comment_cnt = len(comments.get("comment_list") or [])
                like_cnt = len(comments.get("like_list") or [])
            except WeComApiError as exc:
                # 单成员可见/互动失败：interaction 未写 → 下轮自动重试；不影响送达与状态机
                pull_failed = True
                logger.warning(
                    "可见/互动明细拉取失败 task_id=%s member=%s: %s",
                    task.id, uid, sanitize_errmsg(exc.errmsg, limit=120),
                )
            except Exception:  # noqa: BLE001
                pull_failed = True
                logger.exception("可见/互动明细拉取异常 task_id=%s member=%s", task.id, uid)
            # 已拉到的可见明细批量落库（成败同口径，同原逐行语义；落库后视成败写标记）
            if visible_acc:
                detail_rows += bulk_upsert_visible_details(
                    db, task, uid, visible_acc, now
                )
            if not pull_failed:
                _upsert_interaction(db, task, uid, comment_cnt, like_cnt, now)

        # ---------------- ②-b 送达明细（已发表成员，cursor 分页） ----------------
        delivered_acc: List[str] = []
        try:
            cursor = ""
            pages = 0
            while pages < MAX_SEND_RESULT_PAGES:
                page = await call_with_retry(
                    lambda c=cursor, u=uid: client.get_moment_send_result(moment_id, u, cursor=c)
                )
                for c_item in page.get(KEY_CUSTOMER_LIST) or []:
                    if not isinstance(c_item, dict):
                        continue
                    ext = str(c_item.get(KEY_EXTERNAL_USERID) or "").strip()
                    if ext:
                        delivered_acc.append(ext)
                cursor = page.get(KEY_NEXT_CURSOR) or ""
                pages += 1
                if not cursor:
                    break
        except WeComApiError as exc:
            # 单成员送达明细失败：记日志继续（成员回执已落库，状态机不受影响；
            # 手动刷新接口经 RefreshResult 聚合提示）
            logger.warning(
                "送达明细拉取失败 task_id=%s member=%s: %s",
                task.id, uid, sanitize_errmsg(exc.errmsg, limit=120),
            )
        # 已拉到的送达明细批量落库（失败成员的已拉部分同原口径保留）
        if delivered_acc:
            detail_rows += bulk_upsert_send_details(db, task, uid, delivered_acc, now)

    # ---------------- ③ 状态机推进 ----------------
    senders = _parse_json_list(task.sender_userids)
    receipts = db.execute(
        select(WeComMomentReceipt).where(WeComMomentReceipt.moment_task_id == task.id)
    ).scalars().all()
    total = max(len(senders), len(receipts))
    published = sum(1 for r in receipts if (r.publish_status or 0) == PUBLISH_STATUS_PUBLISHED)
    # D3-③：task_list 为空（receipts 为空）→ published=0 → compute_status 保持
    # created（不推进 done，「0 条不是成功」）；已发表但未收敛 → confirming
    new_status = compute_status(total, published, task.status)
    if new_status in (MOMENT_STATUS_CREATED, MOMENT_STATUS_CONFIRMING) and _is_expired(task, now):
        # 24h 窗口到期仍有未发表 → partial（自动轮询停止，允许手动刷新，P-03-A6）
        new_status = MOMENT_STATUS_PARTIAL
    task.status = new_status

    # ---------------- ④ 任务元数据更新 ----------------
    task.last_receipt_time = now
    task.last_poll_time = now
    task.poll_count = (task.poll_count or 0) + 1
    task.updater = OPERATOR
    db.add(task)
    db.commit()

    # ---------------- 结果摘要 ----------------
    result.receipt_count = len(task_list)
    result.published_members = published
    result.unpublished_members = max(total - published, 0)
    # 送达计数：COUNT 点查（~1ms，0014 起同时刷新任务冗余列；替代原 limit 100000 截断计数）
    touched_cnt = int(db.execute(
        select(func.count()).select_from(WeComMomentSendDetail)
        .where(WeComMomentSendDetail.moment_task_id == task.id)
    ).scalar() or 0)
    result.touched_customers = touched_cnt
    task.delivered_cnt_total = touched_cnt
    db.add(task)
    db.commit()
    logger.info(
        "朋友圈回执刷新完成 task_id=%s status=%s published=%s unpublished=%s touched=%s",
        task.id, task.status, published, result.unpublished_members, result.touched_customers,
    )
    return result


# ---------------------------------------------------------------------------
# 任务级送达计数维护（0014：总览聚合读 wecom_moment_task.delivered_cnt_total）
# ---------------------------------------------------------------------------
def recalc_task_delivered_count(db: Session, task_id: int) -> int:
    """单任务重算送达计数（send_detail 点查 COUNT ~1ms；活跃任务准实时）。"""
    cnt = int(db.execute(
        select(func.count()).select_from(WeComMomentSendDetail)
        .where(WeComMomentSendDetail.moment_task_id == task_id)
    ).scalar() or 0)
    task = db.get(WeComMomentTask, task_id)
    if task is not None and task.delivered_cnt_total != cnt:
        task.delivered_cnt_total = cnt
        db.add(task)
        db.commit()
    return cnt


def recalc_all_delivered_counts(db: Session) -> int:
    """全量重算送达计数（UPDATE JOIN GROUP BY ~5s；后台低频幂等自愈）。

    挂载点：poller 30 分钟对账轮次末尾 + 08:50 日报 job 后。不做实时增量
    （bulk upsert 冲突行无法精确知道新增数，实时累加必漂移），重算即收敛。
    返回 UPDATE 影响的任务行数。
    """
    result = db.execute(text(
        "UPDATE wecom_moment_task t "
        "LEFT JOIN (SELECT moment_task_id, COUNT(*) AS cnt "
        "           FROM wecom_moment_send_detail GROUP BY moment_task_id) s "
        "  ON s.moment_task_id = t.id "
        "SET t.delivered_cnt_total = COALESCE(s.cnt, 0)"
    ))
    db.commit()
    return result.rowcount or 0


# ---------------------------------------------------------------------------
# 列表对账（get_moment_list 按 moment_id 匹配回填 + suspicious_empty 告警）
# ---------------------------------------------------------------------------
class MomentSyncSummary:
    """一轮对账的结果摘要（E7 响应与审计 remark 共用）。"""

    def __init__(self) -> None:
        self.fetched: int = 0
        self.matched: int = 0
        self.missing: int = 0
        self.imported: int = 0
        self.suspicious: int = 0
        self.suspicious_ids: List[int] = []
        self.message: str = ""

    def build_message(self) -> str:
        parts = [f"对账完成：企微 {self.fetched} 条、匹配回填 {self.matched} 条"]
        if self.imported:
            parts.append(f"新导入 {self.imported} 条企微历史朋友圈")
        if self.missing and not self.imported:
            parts.append(f"企微侧 {self.missing} 条无本地任务（非本系统创建或已超出窗口）")
        if self.suspicious:
            parts.append(f"{self.suspicious} 个本地任务企微侧未查到（已标记告警，未改状态）")
        return "；".join(parts)


async def sync_moment_list(
    db: Session,
    client: Any,
    start_time: Optional[int] = None,
    end_time: Optional[int] = None,
    import_missing: bool = False,
) -> MomentSyncSummary:
    """get_moment_list 对账：按 moment_id 匹配本地任务并回填企微侧字段。

    - 窗口缺省近 30 天；跨度 >30 天 由调用方（路由 400）先行拦截
    - filter_type=0（只看企业发表）；limit=20 分页（官方上限；Apifox 镜像的 100 是错的）
    - 回填字段：wecom_create_time / create_type / visible_type（只增补，不删除本地数据）
    - 本地 created/confirming 任务在窗口内但企微查不到 → suspicious_empty
      （WARNING + 注册表标记，绝不自动置 done，D3-②）
    - import_missing=True：企微侧有而本地无的历史发表 → 插入本地任务行
      （status=created + moment_id，回执由 poller 阶段 B 自动跟进收敛；
      幂等：按 uk_moment_id 唯一键兜底，重跑走 matched 分支不重复插入）
    - 结构认不出（MomentContractError/SHAPE）→ 直接上抛，由调用方显式失败
    """
    summary = MomentSyncSummary()
    now_ts = int(time_mod.time())
    end_ts = int(end_time) if end_time else now_ts
    start_ts = int(start_time) if start_time else end_ts - MOMENT_SYNC_WINDOW_DAYS * 86400

    moments: List[Dict[str, Any]] = []
    cursor = ""
    pages = 0
    while pages < MOMENT_LIST_PAGE_SAFE:
        page = await call_with_retry(
            lambda c=cursor: client.get_moment_list(
                start_ts, end_ts, filter_type=0, cursor=c, limit=MOMENT_LIST_PAGE_LIMIT
            )
        )
        moments.extend(page.get(KEY_MOMENT_LIST) or [])
        cursor = page.get(KEY_NEXT_CURSOR) or ""
        pages += 1
        if not cursor:
            break
    summary.fetched = len(moments)

    remote_map: Dict[str, Dict[str, Any]] = {}
    for m in moments:
        mid = str(m.get(KEY_MOMENT_ID) or "").strip()
        if mid:
            remote_map[mid] = m

    since_dt = _ts_to_dt(start_ts)
    until_dt = _ts_to_dt(end_ts)
    stmt = select(WeComMomentTask).where(
        WeComMomentTask.deleted == 0,
        WeComMomentTask.moment_id.isnot(None),
    )
    if since_dt is not None:
        stmt = stmt.where(WeComMomentTask.create_time >= since_dt)
    if until_dt is not None:
        stmt = stmt.where(WeComMomentTask.create_time <= until_dt)
    local_tasks = db.execute(stmt).scalars().all()
    local_ids = {t.moment_id for t in local_tasks}

    for t in local_tasks:
        record = remote_map.get(t.moment_id or "")
        if record is not None:
            summary.matched += 1
            wecom_time = _ts_to_dt(record.get(KEY_CREATE_TIME))
            if wecom_time is not None:
                t.wecom_create_time = wecom_time
            if record.get(KEY_CREATE_TYPE) is not None:
                t.create_type = int(record.get(KEY_CREATE_TYPE))
            if record.get(KEY_VISIBLE_TYPE) is not None:
                t.visible_type = int(record.get(KEY_VISIBLE_TYPE))
            # 对账命中 → 清除告警标记（§10.7 #2：匹配置 NULL）
            if t.reconcile_flag:
                t.reconcile_flag = None
            t.updater = OPERATOR
            db.add(t)
        elif t.status in SUSPICIOUS_STATUSES:
            # D3-②：本地有、企微查不到 → 持久化告警标记，绝不静默置 done
            t.reconcile_flag = RECONCILE_FLAG_SUSPICIOUS_EMPTY
            summary.suspicious_ids.append(t.id)
            db.add(t)
            logger.warning(
                "朋友圈对账：本地任务企微侧未查到 task_id=%s moment_id=%s status=%s"
                "（可能仍在创建中或已在企微侧删除，不自动改状态）",
                t.id, t.moment_id, t.status,
            )
    summary.suspicious = len(summary.suspicious_ids)

    # 企微侧有而本地无：按需导入历史发表（用户点「同步」/ 后台定时同步）
    imported_ids: List[str] = []
    for mid in remote_map:
        if mid in local_ids:
            continue
        summary.missing += 1
        if not import_missing:
            continue
        task = _import_remote_moment(db, mid, remote_map[mid])
        if task is not None:
            summary.imported += 1
            imported_ids.append(mid)
    if imported_ids:
        db.flush()  # 触发唯一键校验后统一 commit（与上方回填共用一个事务）

    db.commit()
    summary.message = summary.build_message()
    logger.info(
        "朋友圈列表对账完成 fetched=%s matched=%s missing=%s imported=%s suspicious=%s",
        summary.fetched, summary.matched, summary.missing, summary.imported, summary.suspicious,
    )
    return summary


def _snapshot_remote_attachments(record: Dict[str, Any]) -> tuple:
    """get_moment_list 附件三形态 → 本地快照格式（与创建链路 MomentAttachment 同构）。

    返回 (attachments 列表, attachment_type)；无附件 → ([], None)。
    """
    atts: List[Dict[str, Any]] = []
    atype: Optional[str] = None
    images = record.get(KEY_IMAGE)
    if isinstance(images, list):
        for img in images:
            if isinstance(img, dict) and img.get(KEY_MEDIA_ID):
                atts.append({"msgtype": "image", "media_id": str(img[KEY_MEDIA_ID])})
                atype = "image"
    video = record.get(KEY_VIDEO)
    if isinstance(video, dict) and video.get(KEY_MEDIA_ID):
        atts.append({"msgtype": "video", "media_id": str(video[KEY_MEDIA_ID])})
        atype = "video"
    link = record.get(KEY_LINK)
    if isinstance(link, dict) and link.get("url"):
        atts.append({
            "msgtype": "link",
            "title": str(link.get("title") or ""),
            "url": str(link.get("url") or ""),
        })
        atype = "link"
    return atts, atype


def _import_remote_moment(
    db: Session, moment_id: str, record: Dict[str, Any]
) -> Optional[WeComMomentTask]:
    """把企微侧历史发表导入本地任务表（status=created，poller 阶段 B 自动跟回执）。

    - creator：优先映射后台账号 username（行级可见域依据）；查不到用成员姓名；
      再查不到用企微 userid（均截断 64）——admin 全量可见不受影响
    - create_time 取企微 create_time（排序正确；>24h 历史首刷即按超窗口径收敛 partial）
    - sender_userids 兜底 [creator userid]（非空约束；回执落库后 total 以 receipts 为准）
    - 已存在同 moment_id（唯一键兜底）→ 跳过返回 None（幂等）
    """
    exists = db.execute(
        select(WeComMomentTask.id).where(WeComMomentTask.moment_id == moment_id)
    ).scalar()
    if exists:
        return None

    creator_uid = str(record.get(KEY_CREATOR) or "").strip()
    creator_name: Optional[str] = None
    if creator_uid:
        creator_name = db.execute(
            select(SystemUser.username).where(SystemUser.wecom_userid == creator_uid)
        ).scalar()
        if not creator_name:
            member_name = db.execute(
                select(WeComMember.name).where(WeComMember.wecom_userid == creator_uid)
            ).scalar()
            creator_name = member_name or creator_uid

    content: Optional[str] = None
    text_obj = record.get(KEY_TEXT)
    if isinstance(text_obj, dict):
        content = str(text_obj.get(KEY_CONTENT) or "") or None

    # 任务名兜底口径与创建链路一致：文案前 20 字；无文案用成员名 + 日期
    wecom_time = _ts_to_dt(record.get(KEY_CREATE_TIME)) or datetime.now()
    if content:
        task_name = content[:20]
    else:
        task_name = f"企微历史朋友圈·{(creator_name or '')[:10]}·{wecom_time:%m-%d}"

    atts, atype = _snapshot_remote_attachments(record)
    task = WeComMomentTask(
        task_name=task_name[:128],
        moment_id=moment_id,
        # 导入为 created 非终态：poller 阶段 B 自动拉成员执行（get_moment_task
        # 对企业发表的历史朋友圈有效——41059 系客户端 query 传参 bug，已修复）
        status=MOMENT_STATUS_CREATED,
        text_content=content,
        attachments=json.dumps(atts, ensure_ascii=False) if atts else None,
        attachment_type=atype,
        sender_userids=json.dumps([creator_uid] if creator_uid else [], ensure_ascii=False),
        sender_count=1 if creator_uid else 0,
        visible_type=int(record[KEY_VISIBLE_TYPE]) if record.get(KEY_VISIBLE_TYPE) is not None else None,
        create_type=int(record[KEY_CREATE_TYPE]) if record.get(KEY_CREATE_TYPE) is not None else None,
        wecom_create_time=wecom_time,
        creator_userid=creator_uid or None,
        creator=(creator_name or OPERATOR)[:64],
        create_time=wecom_time,
        updater=OPERATOR,
    )
    db.add(task)
    return task


def build_moment_client(db: Session) -> Any:
    """从启用中的接入配置解密自建应用 Secret 构建 MomentClient。

    未配置 / 解密失败 → 抛 ValueError（调用方转为 400 响应）。
    secret 仅内存使用，绝不落日志。
    """
    from app.crypto import DecryptError
    from app.models import WeComAccessConfig
    from app.wecom_creds import decrypt_api_secret, has_api_secret

    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if not has_api_secret(cfg):
        raise ValueError("尚未配置自建应用 Secret，请先在「企微接入配置」完成配置")
    try:
        secret = decrypt_api_secret(cfg)
    except DecryptError as exc:
        raise ValueError("配置密文解密失败（KEK 不匹配？）") from exc
    from wecom_client.moment import MomentClient

    return MomentClient(cfg.id, cfg.corp_id, secret)
