# -*- coding: utf-8 -*-
"""群发回执拉取（PRD M-04，W7）。

流程（refresh_msg_task，对单个任务执行一轮）：
① get_groupmsg_task（msgid，cursor 分页）→ 成员级回执 detail_list
   upsert wecom_msg_receipt（(msg_task_id, member_userid) 唯一；
   send_status 存企微原始码 0/1/2-4）
② 对「已发送」的成员逐个 get_groupmsg_send_result（msgid+userid，
   cursor 分页）→ 触达明细 send_list
   upsert wecom_msg_send_detail（(msg_task_id, member_userid, target_key) 唯一；
   target_key = external_userid(single) / chat_id(group)，非空列规避
   SQLite NULL 唯一性陷阱）
③ 状态机推进（compute_status）：
   - sent == total（全部成员已发送）            → done
   - pending == 0 且 failed > 0（无人待发）     → partial
   - 其余（有人已发/失败但未收敛）              → confirming
   - 全员 0（刚创建无人确认）                   → created（保持）
   canceled / failed 为终态，回执不推进
④ 更新 task.last_receipt_time / last_poll_time / poll_count / status

触发形态：
- 后台轮询：app/sync/msg_poller.py（FastAPI lifespan 常驻协程，
  30s 起步 → 指数拉长 → 1h 封顶，创建后 24h 窗口外停止）
- 手动刷新：POST /api/v1/wecom/msg-tasks/{id}/refresh（复用本模块同一函数）

安全：secret 解密仅内存（build_groupmsg_client）；异常消息脱敏；
回执数据无敏感明文（external_userid / chat_id / 状态码）。
"""
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import WeComMsgReceipt, WeComMsgSendDetail, WeComMsgTask
from app.sync.retry import call_with_retry
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.sync.msg_receipt")

OPERATOR = "admin"

# 分页安全上限（防异常 next_cursor 死循环；常规任务远小于该值）
GROUPMSG_PAGE_SAFE = 20

# 成员回执状态码（企微原始口径，联调固化）
SEND_STATUS_PENDING = 0
SEND_STATUS_SENT = 1

# 可推进状态机的工作态（后台轮询器跟踪范围；done/partial 已收敛不再轮询）
ACTIVE_STATUSES = ("created", "confirming")
# refresh_msg_task 的跳过条件：仅 canceled/failed 为绝对终态——
# done/partial 允许手动刷新再拉一轮（回执可能迟到，数据驱动重算状态）
TERMINAL_STATUSES = ("canceled", "failed")

# send_result 拉取上限（单任务单轮成员数兜底，防异常大任务拖垮轮询周期）
MAX_MEMBERS_PER_REFRESH = 200
# send_result 单成员分页兜底
MAX_SEND_RESULT_PAGES = 50


def _ts_to_dt(value: Any) -> Optional[datetime]:
    """企微 unix 秒时间戳 → datetime。"""
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value))
    except (TypeError, ValueError, OSError):
        return None


def _parse_senders(task: WeComMsgTask) -> List[str]:
    """解析任务的发送成员 JSON（损坏数据 → 空列表，按无回执处理）。"""
    if not task.sender_userids:
        return []
    try:
        data = json.loads(task.sender_userids)
        return [str(x) for x in data if x]
    except (TypeError, ValueError):
        return []


def compute_status(
    total: int, sent: int, failed: int, current: str
) -> str:
    """状态机推进（纯函数，便于单测）。

    - total：发送成员总数（任务圈选）
    - sent / failed：回执聚合的已发送 / 失败成员数
      （pending = total - sent - failed，含未出现在 detail_list 的成员）
    - current：任务当前状态（终态 canceled/failed 不推进）
    """
    if current in ("canceled", "failed"):
        return current
    if total <= 0:
        return current
    pending = max(total - sent - failed, 0)
    if pending == 0:
        return "done" if failed == 0 else "partial"
    if sent == 0 and failed == 0:
        return "created"
    return "confirming"


class RefreshResult:
    """一轮刷新的结果摘要（手动刷新接口回显用）。"""

    def __init__(self) -> None:
        self.receipt_count: int = 0
        self.sent_members: int = 0
        self.pending_members: int = 0
        self.failed_members: int = 0
        self.touched_customers: int = 0
        self.error: Optional[str] = None

    def message(self) -> str:
        if self.error:
            return f"回执拉取失败：{self.error}"
        return (
            f"回执已刷新：已发送成员 {self.sent_members} 人、"
            f"未发送 {self.pending_members} 人、触达客户 {self.touched_customers} 个"
        )


def _upsert_receipt(
    db: Session, task: WeComMsgTask, item: Dict[str, Any], now: datetime
) -> None:
    """upsert 成员级回执（(msg_task_id, member_userid) 唯一）。

    先查后插 + SAVEPOINT 兜底双保险：并发双路 refresh（后台轮询协程 +
    手动刷新接口）窗口重叠时，两会话同查皆 None → 同插 → 后提交方撞
    uk 抛 IntegrityError（refresh 尾部单次 commit 才暴露）。兜底在
    begin_nested 内 flush 提前暴露冲突，捕获后重查转 update 路径，
    收敛为幂等（沿用既有防重口径，不抛 500）。
    """
    member_userid = str(item.get("sender_userid") or "").strip()
    if not member_userid:
        return
    send_status = int(item.get("status") or 0)
    if send_status < 0:
        send_status = 0
    send_time = _ts_to_dt(item.get("send_time"))
    row = db.execute(
        select(WeComMsgReceipt).where(
            WeComMsgReceipt.msg_task_id == task.id,
            WeComMsgReceipt.member_userid == member_userid,
        )
    ).scalar_one_or_none()
    if row is None:
        try:
            with db.begin_nested():
                db.add(
                    WeComMsgReceipt(
                        msg_task_id=task.id,
                        msgid=task.msgid,
                        member_userid=member_userid,
                        send_status=send_status,
                        send_time=send_time,
                        sync_time=now,
                        creator=OPERATOR, updater=OPERATOR,
                    )
                )
                db.flush()
        except IntegrityError:
            # 并发窗口另一会话已提交同键行 → savepoint 已回滚，重查转更新。
            # with_for_update 当前读：MySQL REPEATABLE READ 快照读看不到
            # 并发方刚提交的行，锁定读才能读到最新版本（SQLite 忽略该子句，
            # 普通读即最新状态），两 dialect 语义一致。
            row = db.execute(
                select(WeComMsgReceipt).where(
                    WeComMsgReceipt.msg_task_id == task.id,
                    WeComMsgReceipt.member_userid == member_userid,
                ).with_for_update()
            ).scalar_one_or_none()
            if row is None:  # 理论不可达（非本 uk 冲突），防御性上抛
                raise
        else:
            return
    row.send_status = send_status
    row.msgid = task.msgid
    if send_time is not None:
        row.send_time = send_time
    row.sync_time = now
    row.updater = OPERATOR
    db.add(row)


def _upsert_send_detail(
    db: Session,
    task: WeComMsgTask,
    member_userid: str,
    item: Dict[str, Any],
    now: datetime,
) -> None:
    """upsert 触达明细（(msg_task_id, member_userid, target_key) 唯一）。

    目标键解析：single → external_userid；group → chat_id；两者皆缺则跳过
    （脏数据不落库）。target_key 非空列保证唯一约束语义稳定。
    """
    external_userid = str(item.get("external_userid") or "").strip() or None
    chat_id = str(item.get("chat_id") or "").strip() or None
    target_key = external_userid or chat_id
    if not target_key:
        return
    send_state = int(item.get("status") or 0)
    if send_state < 0:
        send_state = 0
    send_time = _ts_to_dt(item.get("send_time"))
    row = db.execute(
        select(WeComMsgSendDetail).where(
            WeComMsgSendDetail.msg_task_id == task.id,
            WeComMsgSendDetail.member_userid == member_userid,
            WeComMsgSendDetail.target_key == target_key,
        )
    ).scalar_one_or_none()
    if row is None:
        try:
            with db.begin_nested():
                db.add(
                    WeComMsgSendDetail(
                        msg_task_id=task.id,
                        msgid=task.msgid,
                        member_userid=member_userid,
                        external_userid=external_userid,
                        chat_id=chat_id,
                        target_key=target_key,
                        send_state=send_state,
                        send_time=send_time,
                        sync_time=now,
                        creator=OPERATOR, updater=OPERATOR,
                    )
                )
                db.flush()
        except IntegrityError:
            # 与 _upsert_receipt 同构的并发窗口兜底（同一事务尾 commit 暴露）
            row = db.execute(
                select(WeComMsgSendDetail).where(
                    WeComMsgSendDetail.msg_task_id == task.id,
                    WeComMsgSendDetail.member_userid == member_userid,
                    WeComMsgSendDetail.target_key == target_key,
                ).with_for_update()
            ).scalar_one_or_none()
            if row is None:  # 理论不可达（非本 uk 冲突），防御性上抛
                raise
        else:
            return
    row.send_state = send_state
    row.msgid = task.msgid
    row.external_userid = external_userid
    row.chat_id = chat_id
    if send_time is not None:
        row.send_time = send_time
    row.sync_time = now
    row.updater = OPERATOR
    db.add(row)


async def refresh_msg_task(db: Session, client: Any, task: WeComMsgTask) -> RefreshResult:
    """对单个任务执行一轮回执拉取 + 状态机推进（阻塞至完成）。

    - client：GroupMsgClient 或任意实现 get_groupmsg_task /
      get_groupmsg_send_result 的可 mock 对象
    - 任务无 msgid（failed）或终态（canceled）→ 直接返回（不发起出站）
    - 拉取异常：整体回滚本轮变更，error 记入结果（不推进状态机——
      部分回执落库会造成状态误判，口径同同步引擎失败豁免）
    """
    result = RefreshResult()
    # canceled/failed 为绝对终态（或无 msgid 的 failed 落库）→ 静默跳过；
    # done/partial 允许再拉一轮（手动刷新迟到数据；轮询器不会主动派发，见 msg_poller）
    if task.status in TERMINAL_STATUSES or not task.msgid:
        if not task.msgid and task.status not in TERMINAL_STATUSES:
            result.error = "任务无 msgid，无法拉取回执"
        return result

    now = datetime.now()
    msgid = task.msgid
    # ---------------- ① 成员级回执（cursor 分页） ----------------
    detail_list: List[Dict[str, Any]] = []
    cursor = ""
    try:
        while True:
            page = await call_with_retry(
                lambda c=cursor: client.get_groupmsg_task(msgid, cursor=c)
            )
            detail_list.extend(page.get("detail_list") or [])
            cursor = page.get("next_cursor") or ""
            if not cursor or len(detail_list) >= MAX_MEMBERS_PER_REFRESH * GROUPMSG_PAGE_SAFE:
                break
    except WeComApiError as exc:
        db.rollback()
        # 失败也推进轮询元数据（防 due 判定恒真导致忙转；状态机不推进——
        # 部分回执落库会造成状态误判，口径同同步引擎失败豁免）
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
        logger.exception("群发回执拉取异常 task_id=%s", task.id)
        result.error = f"{type(exc).__name__}"
        return result

    for item in detail_list:
        if isinstance(item, dict):
            _upsert_receipt(db, task, item, now)

    # ---------------- ② 触达明细（已发送成员，cursor 分页） ----------------
    sent_members: Set[str] = set()
    for item in detail_list:
        if isinstance(item, dict) and int(item.get("status") or 0) == SEND_STATUS_SENT:
            uid = str(item.get("sender_userid") or "").strip()
            if uid:
                sent_members.add(uid)
    for uid in sorted(sent_members)[:MAX_MEMBERS_PER_REFRESH]:
        cursor = ""
        pages = 0
        try:
            while pages < MAX_SEND_RESULT_PAGES:
                page = await call_with_retry(
                    lambda c=cursor, u=uid: client.get_groupmsg_send_result(msgid, u, cursor=c)
                )
                for s_item in page.get("send_list") or []:
                    if isinstance(s_item, dict):
                        _upsert_send_detail(db, task, uid, s_item, now)
                cursor = page.get("next_cursor") or ""
                pages += 1
                if not cursor:
                    break
        except WeComApiError as exc:
            # 单成员触达明细失败：记日志继续（成员回执已落库，状态机不受影响）
            logger.warning(
                "触达明细拉取失败 task_id=%s member=%s: %s",
                task.id, uid, sanitize_errmsg(exc.errmsg, limit=120),
            )
            continue

    # ---------------- ③ 状态机推进 ----------------
    senders = _parse_senders(task)
    total = max(len(senders), len(detail_list))
    sent = 0
    failed = 0
    for item in detail_list:
        if not isinstance(item, dict):
            continue
        status_code = int(item.get("status") or 0)
        if status_code == SEND_STATUS_SENT:
            sent += 1
        elif status_code != SEND_STATUS_PENDING:
            failed += 1
    task.status = compute_status(total, sent, failed, task.status)

    # ---------------- ④ 任务元数据更新 ----------------
    task.last_receipt_time = now
    task.last_poll_time = now
    task.poll_count = (task.poll_count or 0) + 1
    task.updater = OPERATOR
    db.add(task)
    db.commit()

    # ---------------- 结果摘要 ----------------
    result.receipt_count = len(detail_list)
    result.sent_members = sent
    result.failed_members = failed
    result.pending_members = max(total - sent - failed, 0)
    touched = db.execute(
        select(WeComMsgSendDetail.id).where(
            WeComMsgSendDetail.msg_task_id == task.id,
            WeComMsgSendDetail.send_state == SEND_STATUS_SENT,
        ).limit(100000)
    ).scalars()
    result.touched_customers = sum(1 for _ in touched)
    logger.info(
        "群发回执刷新完成 task_id=%s status=%s sent=%s failed=%s pending=%s touched=%s",
        task.id, task.status, sent, failed, result.pending_members, result.touched_customers,
    )
    return result


def build_groupmsg_client(db: Session) -> Any:
    """从启用中的接入配置解密自建应用 Secret 构建 GroupMsgClient。

    未配置 / 解密失败 → 抛 ValueError（调用方转为 400/500 响应）。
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
    from wecom_client.groupmsg import GroupMsgClient
    from wecom_client.rate_limit import get_shared_rate_limiter

    # 性能审查 P2-9：回执轮询直连点注入共享限流器（原先零防护出站）
    return GroupMsgClient(cfg.id, cfg.corp_id, secret, rate_limiter=get_shared_rate_limiter())
