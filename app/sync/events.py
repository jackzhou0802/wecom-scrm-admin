# -*- coding: utf-8 -*-
"""事件消费器（W10 T4，w10_design.md §1.5 change_type 分派 + 幂等处理）。

职责：wecom_event 表 pending 事件按 change_type 串行分派消费：

| change_type | 处理（全部复用 customer_common，落库口径三路一致） |
|---|---|
| add_external_contact / add_half_external_contact | batch_get_by_user([owner]) 拉详情 → 共享 upsert；detail 拉取失败事件回 pending 等重试（超 SCRM_EVENT_MAX_RETRY → failed 可 replay） |
| edit_external_contact | 同上 upsert（变更检测天然幂等，无变化 skip） |
| del_external_contact / del_follow_user | release_stale_follows 显式模式软删对应关系（无需拉详情，幂等）+ 全解除客户主表软失效 |
| transfer_fail / transfer_success | v1 仅记录 + 更新 wecom_transfer_record 可关联 pending 项状态（W9 域已有转移链路，事件侧不重复处理） |
| 未知 change_type | status=skipped（留痕不报错） |

消费纪律（设计 §1.5）：
- **串行消费**：一次一个事件（每事件独立事务 commit），SCRM_EVENT_BATCH 控制单轮
  拉取上限，避免与 delta 并发写放大；
- **防事件循环**：API 写回操作不产生回调（企微官方口径，已核实），自身 upsert
  不会反触发事件——注释固化；
- **先落表再消费**：接收端 5s 超时约束，重逻辑全部在消费器（接收端只落表回 success）。
"""
import hashlib
import logging
import os
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import WeComEvent, WeComSyncTask, WeComTransferRecord
from app.sync.contacts import _TaskTracker, _error_of
from app.sync.rule_tags import refresh_rule_tag_budget
from app.sync.task_status import final_task_status
from app.sync.customer_common import (
    entries_to_maps,
    refresh_customer_tags,
    release_stale_follows,
    upsert_contact_details,
)
from app.sync.retry import MEMBER_GONE_MSG, call_with_retry
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.sync.events")

# 事件分派类型集合（w10_design.md §1.5 分派表）
EVENT_DETAIL_TYPES = {"add_external_contact", "add_half_external_contact", "edit_external_contact"}
EVENT_DELETE_TYPES = {"del_external_contact", "del_follow_user"}
EVENT_TRANSFER_TYPES = {"transfer_fail", "transfer_success"}

# 消费参数（env 可调）
EVENT_BATCH = int(os.getenv("SCRM_EVENT_BATCH", "100"))
EVENT_MAX_RETRY = int(os.getenv("SCRM_EVENT_MAX_RETRY", "3"))


# ---------------------------------------------------------------------------
# 事件解析（回调解密后 xml → 结构化字段；长连接形态复用同解析）
# ---------------------------------------------------------------------------
def parse_event_xml(xml_text: str) -> Dict[str, Any]:
    """解析 change_external_contact 事件报文（解密后 xml）。

    字段口径（官方文档；联调固化前防御式解析）：
    - ChangeType：变更类型；FromUserName：企业成员 userid（member 维度统一）；
      ExternalUserID：客户 external_userid；
    - del_follow_user：FollowUser 节点列出被解除跟进关系的成员（多个）；
    - MsgId / CreateTime：dedup 成分。
    """
    fields: Dict[str, Any] = {"change_type": "", "from_user": None, "external_userid": None,
                              "create_time": None, "msg_id": None, "follow_users": []}
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return fields
    def _text(tag: str) -> Optional[str]:
        node = root.find(tag)
        if node is not None and node.text:
            return node.text.strip()
        return None
    fields["change_type"] = (_text("ChangeType") or "").strip()
    fields["from_user"] = _text("FromUserName")
    fields["external_userid"] = _text("ExternalUserID")
    msg_id = _text("MsgId")
    fields["msg_id"] = str(msg_id) if msg_id else None
    ct = _text("CreateTime")
    try:
        fields["create_time"] = int(ct) if ct else None
    except ValueError:
        fields["create_time"] = None
    # del_follow_user：被解除跟进关系的成员列表（多节点）
    follow_users = []
    for node in root.findall("FollowUser"):
        if node is not None and node.text:
            follow_users.append(node.text.strip())
    fields["follow_users"] = follow_users
    return fields


def derive_dedup_key(fields: Dict[str, Any]) -> str:
    """dedup_key：有 MsgId 用 MsgId，否则 change_type:external_userid:wecom_userid:
    create_time 复合派生键 SHA1（w10_design.md §3.3 防重放口径）。"""
    msg_id = fields.get("msg_id")
    if msg_id:
        return f"msgid:{msg_id}"[:128]
    raw = ":".join([
        fields.get("change_type") or "",
        fields.get("external_userid") or "",
        fields.get("from_user") or "",
        str(fields.get("create_time") or ""),
    ])
    return "sha1:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


def record_event(
    db: Session,
    *,
    source: str,
    fields: Dict[str, Any],
    raw_body: str,
    dedup_key: Optional[str] = None,
) -> Tuple[Optional[WeComEvent], bool]:
    """事件落表（先落表再回 success 的唯一写入入口；唯一约束防重放）。

    - 先查后插双保险：dedup_key 已存在 → 返回 (既有行, False)（静默 skip 幂等）；
    - 并发窗口 IntegrityError 兜底 → 同口径返回既有行；
    - 解析不出 change_type 的报文仍落表（status=pending，消费器归 skipped 留痕）。
    返回 (event_row, created)；created=False 表示重复投递。
    """
    key = (dedup_key or derive_dedup_key(fields))[:128]
    existing = db.execute(
        select(WeComEvent).where(WeComEvent.dedup_key == key)
    ).scalar_one_or_none()
    if existing is not None:
        return existing, False
    event = WeComEvent(
        source=source,
        event_type=(fields.get("change_type") or "unknown")[:64],
        dedup_key=key,
        external_userid=fields.get("external_userid"),
        wecom_userid=fields.get("from_user"),
        raw_body=raw_body,
        status="pending",
    )
    db.add(event)
    try:
        db.flush()
        return event, True
    except IntegrityError:
        # 并发窗口：唯一约束兜底（先查后插的第二道保险）
        db.rollback()
        existing = db.execute(
            select(WeComEvent).where(WeComEvent.dedup_key == key)
        ).scalar_one_or_none()
        return existing, False


# ---------------------------------------------------------------------------
# 消费器（runner 分发 task_type="event_consume"）
# ---------------------------------------------------------------------------
def _mark_event(db: Session, event: WeComEvent, status: str, error_msg: Optional[str] = None) -> None:
    event.status = status
    event.process_time = datetime.now()
    event.error_msg = (sanitize_errmsg(error_msg, limit=255) if error_msg else None)
    event.updater = "consumer"
    db.add(event)


async def _consume_detail_event(db: Session, client: Any, tracker: _TaskTracker,
                                event: WeComEvent, now: datetime) -> str:
    """add/add_half/edit：拉详情 → 共享 upsert。返回终态（processed/pending/failed）。

    - entries 过滤到事件对应 (owner, external) 对——事件为点状更新，不触碰该成员
      名下其它客户（与 delta「只处理差异」同口径）；
    - detail 拉取失败 → pending 等重试（retry_count 累加，超限 → failed 可 replay）。
    """
    owner = event.wecom_userid
    euid = event.external_userid
    if not owner or not euid:
        _mark_event(db, event, "failed", "事件缺少 external_userid/wecom_userid 字段，无法拉取详情")
        return "failed"
    try:
        page = await call_with_retry(lambda: client.batch_get_by_user([owner]))
    # 注意：必须在同一个 except 子句内判定 member_gone。若拆成 `except WeComApiError`
    # 再 raise，同一 try 的后续 `except Exception` 不会接住，非离职类错误会被外层
    # 循环直接判 failed，丢失「回 pending 重试」语义。
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, WeComApiError) and exc.member_gone:
            # 成员已离职/不在可见范围：详情永远拉不到，不再空耗 3 次重试，
            # 直接终态 skipped 留痕（不计失败），继续消费后续事件
            _mark_event(db, event, "skipped",
                        f"成员已离职或不在应用可见范围（errcode={exc.errcode}），跳过")
            tracker.log("event", f"{event.id}", "skip", ok=True,
                        error_code=str(exc.errcode), error_msg=MEMBER_GONE_MSG)
            return "skipped"
        code, msg = _error_of(exc)
        event.retry_count = (event.retry_count or 0) + 1
        if event.retry_count >= EVENT_MAX_RETRY:
            _mark_event(db, event, "failed", f"detail 拉取失败超重试上限：[{code}] {msg}")
            tracker.log("event", f"{event.id}", "skip", ok=False,
                        error_code=str(code or "WECOM"), error_msg=msg)
            return "failed"
        # 回 pending 等下轮重试（终态不变）
        event.process_time = datetime.now()
        event.error_msg = sanitize_errmsg(f"[{code}] {msg}", limit=255)
        event.updater = "consumer"
        db.add(event)
        tracker.log("event", f"{event.id}", "skip", ok=False,
                    error_code=str(code or "WECOM"), error_msg=msg)
        return "pending"
    entries = [
        e for e in (page.get("external_contact_list") or [])
        if (e.get("external_contact") or {}).get("external_userid") == euid
        and (e.get("follow_info") or {}).get("userid") == owner
    ]
    contact_map, follow_info_map, relations = entries_to_maps(entries)
    result = upsert_contact_details(db, tracker, contact_map, follow_info_map, relations, now)
    refresh_customer_tags(db, result["customer_ids"], now)
    # 批量详情没有规则组标签名称。只补这一个客户，并入本事件事务。
    await refresh_rule_tag_budget(db, client, [euid], budget=1, commit=False, scan=False)
    _mark_event(db, event, "processed")
    tracker.log("event", f"{event.id}", "update", ok=True)
    return "processed"


def _consume_delete_event(db: Session, tracker: _TaskTracker, event: WeComEvent,
                          now: datetime) -> str:
    """del_external_contact / del_follow_user：显式模式软删（幂等：已 status=0 则 skip）。"""
    euid = event.external_userid
    pairs: Set[Tuple[str, str]] = set()
    if event.event_type == "del_follow_user":
        # FollowUser 列表口径（可能多个成员同客户解除）；from_user 兜底单成员。
        # 成员列表从 raw_body 解析（wecom_event 无冗余列，落表即原始报文）
        fields = parse_event_xml(event.raw_body)
        members = set(fields.get("follow_users") or [])
        members.add(event.wecom_userid or "")
        pairs = {(m, euid) for m in members if m and euid}
    else:
        if euid and event.wecom_userid:
            pairs = {(event.wecom_userid, euid)}
    if not pairs:
        _mark_event(db, event, "failed", "解除事件缺少成员/客户字段，无法定位关系")
        return "failed"
    release_stale_follows(db, tracker, pairs, now)
    _mark_event(db, event, "processed")
    tracker.log("event", f"{event.id}", "delete", ok=True)
    return "processed"


def _consume_transfer_event(db: Session, event: WeComEvent) -> str:
    """客户接替成败事件：v1 仅留痕 + 可关联 pending 转移记录更新状态（不重复处理）。"""
    done = event.event_type == "transfer_success"
    if event.external_userid:
        records = db.execute(
            select(WeComTransferRecord).where(
                WeComTransferRecord.external_userid == event.external_userid,
                WeComTransferRecord.status == "pending",
            )
        ).scalars().all()
        for rec in records:
            rec.status = "done" if done else "failed"
            rec.err_code = 0 if done else rec.err_code
            rec.updater = "event_consumer"
            db.add(rec)
    _mark_event(db, event, "processed")
    return "processed"


async def run_event_consume(db: Session, client: Any, task_id: int) -> str:
    """执行事件消费（阻塞至 pending 清空）。返回总账任务最终状态。

    - client：ExternalContactClient 或任意实现 batch_get_by_user 的可 mock 对象
    - 串行：一次一个事件，每事件独立事务；单轮拉取 ≤ SCRM_EVENT_BATCH 条，
      循环直到无「本轮未尝试过」的 pending 事件（防 detail 失败事件死循环重拉）
    """
    tracker = _TaskTracker(db, task_id)
    logger.info("事件消费开始 task_id=%s", task_id)
    attempted: Set[int] = set()
    n_processed = n_failed = n_retry = n_skipped = 0

    while True:
        stmt = (
            select(WeComEvent)
            .where(WeComEvent.status == "pending")
            .order_by(WeComEvent.id)
            .limit(EVENT_BATCH)
        )
        if attempted:
            stmt = stmt.where(WeComEvent.id.not_in(attempted))
        pending = db.execute(stmt).scalars().all()
        if not pending:
            break
        for event in pending:
            attempted.add(event.id)
            now = datetime.now()
            etype = event.event_type
            try:
                if etype in EVENT_DETAIL_TYPES:
                    outcome = await _consume_detail_event(db, client, tracker, event, now)
                elif etype in EVENT_DELETE_TYPES:
                    outcome = _consume_delete_event(db, tracker, event, now)
                elif etype in EVENT_TRANSFER_TYPES:
                    outcome = _consume_transfer_event(db, event)
                else:
                    # 未知 change_type：skipped 留痕不报错
                    _mark_event(db, event, "skipped", f"未识别的 change_type={etype}")
                    tracker.log("event", f"{event.id}", "skip", ok=True,
                                error_msg=f"unknown change_type={etype}")
                    outcome = "skipped"
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                event = db.get(WeComEvent, event.id)
                logger.exception("事件 #%s 消费异常 event_type=%s", event.id, etype)
                _mark_event(db, event, "failed", f"{type(exc).__name__}")
                tracker.log("event", f"{event.id}", "skip", ok=False,
                            error_code="INTERNAL", error_msg=type(exc).__name__)
                outcome = "failed"
            # 每事件独立事务（串行消费纪律：进度可见、失败不扩散）
            tracker.commit()
            if outcome == "processed":
                n_processed += 1
            elif outcome == "failed":
                n_failed += 1
            elif outcome == "pending":
                n_retry += 1
            else:
                n_skipped += 1

    task = tracker.task
    task.end_time = datetime.now()
    total = n_processed + n_failed + n_retry + n_skipped
    # V1.05 FR-OPS-002：统一阈值分档（fail 计数 = 消费失败 + 重试失败）
    task.status = final_task_status(total, n_processed, n_failed + n_retry)
    task.remark = (
        f"事件消费：processed={n_processed} failed={n_failed}"
        f" 等待重试={n_retry} skipped={n_skipped} 共={total}"
    )[:255]
    db.add(task)
    tracker.commit()
    logger.info("事件消费结束 task_id=%s status=%s processed=%s failed=%s retry=%s skipped=%s",
                task_id, task.status, n_processed, n_failed, n_retry, n_skipped)
    return task.status
