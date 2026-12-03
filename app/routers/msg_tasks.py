# -*- coding: utf-8 -*-
"""批量群发任务 API 路由（前缀 /api/v1/wecom/msg-tasks，W7）。

| 接口 | 方法 | 说明 |
|---|---|---|
| / | POST | 创建群发任务（圈选互斥/内容上限服务端双保险 + 行级圈选过滤 + 频控预检 + 企微创建；失败也落库 status=failed） |
| / | GET | 任务列表分页（status/chat_type/keyword/时间范围筛选；行级=创建者可见域） |
| /{id} | GET | 任务详情（配置 + 三要素统计 + 成员状态表；404 防探测） |
| /{id}/send-result | GET | 触达明细分页（可追溯客户/群 + 企微原始状态码） |
| /{id}/refresh | POST | 手动刷新回执（后台轮询兜底；复用 app/sync/msg_receipt.refresh_msg_task） |
| /{id}/cancel | POST | 确认前取消（本地语义 + 审计；企微无撤回接口，如实说明） |

权限（PRD §2.2）：
- 创建/取消：wecom:msg:create（admin/ops_manager/store_leader/ops_specialist）
- 查看（列表/详情/触达明细/手动刷新）：wecom:msg:read（五角色含 viewer，不含 wecom_member）

行级数据权限（PRD §2.3）：
- 任务可见 ⟺ 创建者=本人 或 创建者绑定的后台账号 ∈ 可见域成员（复用
  visible_task_creators，admin 全量）；详情 404 防探测（不存在与不可见
  响应逐字节一致，口径同 W6）
- 创建时圈选越权防护：
  * senders ∈ 可见域（否则 403，防把消息派给域外成员）
  * single+specify：external_userids 过滤「可见成员跟进的客户」（有效空 → 400）
  * group+specify：chat_ids 过滤「群主 ∈ 可见域」的群（有效空 → 400）
  * tag/all 圈选由企微侧执行，本地不可预过滤（联调口径，注释固化）

频控预检（接口清单 §五：每月每客户/群接收数 = 当月天数）：
- 本地按当月已创建（未取消/未失败）任务的目标 JSON 估算每目标当月接收数；
  超限 → 409 风险提示（前端弹窗确认）→ force=true 重试创建，risk_noted=1 落库
- 企微侧另有硬频控，errcode 原样透传（失败落库可查）

⚠️ add_msg_template 成功 ≠ 发送完成：仅创建任务（返回 msgid），成员确认与
发送进度由后台轮询器（app/sync/msg_poller.py）经回执接口推进状态机。
"""
import calendar
import json
import logging
from collections import Counter
from datetime import date, datetime, time
from typing import Dict, List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import schemas
from app.audit import log_access
from app.data_scope import VisibleScope, get_visible_scope, visible_task_creators
from app.db import get_db
from app.models import (
    SystemAuthLog,
    WeComCustomer,
    WeComCustomerFollow,
    WeComGroupChat,
    WeComMember,
    WeComMsgReceipt,
    WeComMsgSendDetail,
    WeComMsgTask,
)
from app.rbac import (
    PERM_MSG_CREATE,
    PERM_MSG_READ,
    LoginUser,
    require_perm,
)
from app.sync.msg_receipt import (
    SEND_STATUS_SENT,
    build_groupmsg_client,
    refresh_msg_task,
)
from app.sync.retry import call_with_retry
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.msg_tasks")

router = APIRouter(prefix="/api/v1/wecom/msg-tasks", tags=["触达运营·群发任务"])

# 404 防探测：不存在与不可见共用常量消息（不回显任务 id，响应逐字节一致）
MSG_TASK_NOT_FOUND_MSG = "群发任务不存在"

# 频控风险 409 响应中回显的超限目标样例数上限
RISK_SAMPLE_LIMIT = 10

# 状态徽标语义（与前端 STMAP 对齐；路由仅透传原始状态码）
MSG_STATUS_LABEL = {
    "created": "待成员确认",
    "confirming": "成员确认中",
    "done": "已完成",
    "partial": "部分完成",
    "canceled": "已取消",
    "failed": "创建失败",
}


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _parse_json_list(raw: Optional[str]) -> List[str]:
    """解析任务 JSON 列表字段（损坏数据 → 空列表）。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if not isinstance(data, list):
            return []
        return [str(x) for x in data if x]
    except (TypeError, ValueError):
        return []


def _member_names(db: Session, userids: List[str]) -> Dict[str, str]:
    """成员 userid → 姓名映射（批量一次查询，防 N+1）。"""
    if not userids:
        return {}
    rows = db.execute(
        select(WeComMember.wecom_userid, WeComMember.name).where(
            WeComMember.wecom_userid.in_(userids)
        )
    ).all()
    return {uid: (name or "") for uid, name in rows}


def _task_item(db: Session, task: WeComMsgTask) -> schemas.MsgTaskItem:
    """任务 ORM → 列表项（sender_count 按存储 JSON 计数）。"""
    return schemas.MsgTaskItem(
        id=task.id,
        task_name=task.task_name,
        msgid=task.msgid,
        chat_type=task.chat_type,
        target_type=task.target_type,
        status=task.status or "created",
        fail_errcode=task.fail_errcode,
        fail_errmsg=task.fail_errmsg,
        target_count=task.target_count or 0,
        sender_count=len(_parse_json_list(task.sender_userids)),
        risk_noted=bool(task.risk_noted),
        creator_name=task.creator or "",
        cancel_time=task.cancel_time,
        last_receipt_time=task.last_receipt_time,
        create_time=task.create_time,
    )


def _visible_creator_names(db: Session, login: LoginUser, scope: VisibleScope) -> Optional[Set[str]]:
    """行级：任务创建者可见集合（None=ALL 不限）。"""
    return visible_task_creators(db, scope, login.username)


def _load_task_or_404(
    db: Session, task_id: int, login: LoginUser, scope: VisibleScope
) -> WeComMsgTask:
    """取任务 + 行级 404 防探测（不存在与不可见逐字节一致）。"""
    task = db.get(WeComMsgTask, task_id)
    if task is None or (task.deleted or 0) == 1:
        raise HTTPException(status_code=404, detail=MSG_TASK_NOT_FOUND_MSG)
    if scope.wecom_userids is not None:
        names = _visible_creator_names(db, login, scope) or {login.username}
        if (task.creator or "") not in names:
            raise HTTPException(status_code=404, detail=MSG_TASK_NOT_FOUND_MSG)
    return task


def _stats(db: Session, task: WeComMsgTask) -> schemas.MsgTaskStats:
    """三要素统计（PRD M-04：已发送成员数 / 触达客户数 / 未发送成员）。"""
    senders = _parse_json_list(task.sender_userids)
    receipts = db.execute(
        select(WeComMsgReceipt).where(WeComMsgReceipt.msg_task_id == task.id)
    ).scalars().all()
    total = max(len(senders), len(receipts))
    sent = sum(1 for r in receipts if (r.send_status or 0) == SEND_STATUS_SENT)
    failed = sum(1 for r in receipts if (r.send_status or 0) > SEND_STATUS_SENT)
    pending = max(total - sent - failed, 0)
    touched = db.execute(
        select(func.count()).select_from(WeComMsgSendDetail).where(
            WeComMsgSendDetail.msg_task_id == task.id,
            WeComMsgSendDetail.send_state == SEND_STATUS_SENT,
        )
    ).scalar() or 0
    return schemas.MsgTaskStats(
        total_members=total,
        sent_members=sent,
        failed_members=failed,
        pending_members=pending,
        touched_customers=touched,
    )


# ---------------------------------------------------------------------------
# POST / 创建群发任务
# ---------------------------------------------------------------------------
@router.post(
    "",
    response_model=schemas.MsgTaskCreateResponse,
    status_code=201,
    summary="创建群发任务（圈选校验 + 频控预检 + 企微创建；失败也落库可查）",
)
async def create_msg_task(
    body: schemas.MsgTaskCreateRequest,
    login: LoginUser = Depends(require_perm(PERM_MSG_CREATE)),
    db: Session = Depends(get_db),
) -> schemas.MsgTaskCreateResponse:
    scope = get_visible_scope(login, db)
    now = datetime.now()

    # ---------------- ① 发送成员校验：在职 + 可见域 ----------------
    sender_userids = [u for u in body.sender_userids if u]
    if not sender_userids:
        raise HTTPException(status_code=400, detail="发送成员不可为空")
    member_rows = db.execute(
        select(WeComMember.wecom_userid, WeComMember.status).where(
            WeComMember.wecom_userid.in_(sender_userids)
        )
    ).all()
    member_map = {uid: (status if status is not None else 0) for uid, status in member_rows}
    not_in_service = [u for u in sender_userids if member_map.get(u, 0) != 1]
    if not_in_service:
        raise HTTPException(
            status_code=400,
            detail=f"发送成员不存在或已离职：{', '.join(not_in_service[:5])}"
            f"（共 {len(not_in_service)} 人），请先同步通讯录或调整名单",
        )
    if scope.wecom_userids is not None:
        out_of_scope = [u for u in sender_userids if u not in (scope.wecom_userids or set())]
        if out_of_scope:
            # 越权圈选发送成员：403（不泄露可见域细节）
            raise HTTPException(
                status_code=403,
                detail=f"存在不可见的发送成员（{len(out_of_scope)} 人），请调整发送名单",
            )

    # ---------------- ② 圈选目标行级过滤（specify 模式） ----------------
    external_userids: List[str] = []
    chat_ids: List[str] = []
    if body.chat_type == "single" and body.target_type == "specify":
        requested = [e for e in body.external_userids if e]
        if requested:
            stmt = (
                select(WeComCustomerFollow.external_userid)
                .where(WeComCustomerFollow.external_userid.in_(requested))
                .distinct()
            )
            if scope.member_ids is not None:
                # 可见客户 ⟺ 被可见成员跟进（W4 行级口径）
                stmt = stmt.where(WeComCustomerFollow.member_id.in_(scope.member_ids or set()))
            visible_set = set(db.execute(stmt).scalars())
            external_userids = [e for e in requested if e in visible_set]
        if not external_userids:
            raise HTTPException(
                status_code=400,
                detail="圈选客户经行级过滤后为空（客户不存在或不在可见范围内）",
            )
        # sender 跟进关系校验（PRD M-02：sender 必须有跟进关系）：
        # 每个圈选客户至少被一名发送成员跟进，否则该客户无法收到消息
        sender_ids = [
            mid for mid, _ in db.execute(
                select(WeComMember.id, WeComMember.wecom_userid).where(
                    WeComMember.wecom_userid.in_(sender_userids)
                )
            ).all()
        ]
        sender_followed = set(
            db.execute(
                select(WeComCustomerFollow.external_userid).where(
                    WeComCustomerFollow.member_id.in_(sender_ids or {-1}),
                    WeComCustomerFollow.external_userid.in_(external_userids),
                ).distinct()
            ).scalars()
        ) if sender_ids else set()
        not_followed = [e for e in external_userids if e not in sender_followed]
        if not_followed:
            raise HTTPException(
                status_code=400,
                detail=f"存在无跟进关系的目标客户 {len(not_followed)} 个"
                f"（样例：{', '.join(not_followed[:3])}），发送成员必须跟进目标客户",
            )
    elif body.chat_type == "group" and body.target_type == "specify":
        requested = [c for c in body.chat_ids if c]
        if requested:
            stmt = select(WeComGroupChat.chat_id).where(
                WeComGroupChat.chat_id.in_(requested),
                WeComGroupChat.status == 1,
            )
            if scope.member_ids is not None:
                # 可见群 ⟺ 群主 ∈ 可见成员（W6 行级口径）
                stmt = stmt.where(WeComGroupChat.owner_member_id.in_(scope.member_ids or set()))
            visible_set = set(db.execute(stmt).scalars())
            chat_ids = [c for c in requested if c in visible_set]
        if not chat_ids:
            raise HTTPException(
                status_code=400,
                detail="圈选客户群经行级过滤后为空（群不存在/已解散或不在可见范围内）",
            )
    # tag / all 圈选：目标集合由企微侧按标签/全部客户计算，本地不可预过滤
    # （行级由 senders ∈ 可见域 + 企微侧派发范围双重约束；联调固化口径）

    # ---------------- ③ 频控预检（每月每客户/群 = 当月天数） ----------------
    risk_over: List[str] = []
    month_days = calendar.monthrange(now.year, now.month)[1]
    month_targets: Counter = Counter()
    if body.target_type == "specify":
        month_start = datetime(now.year, now.month, 1)
        history = db.execute(
            select(WeComMsgTask).where(
                WeComMsgTask.create_time >= month_start,
                WeComMsgTask.status.notin_(("canceled", "failed")),
                WeComMsgTask.deleted == 0,
            )
        ).scalars().all()
        for h in history:
            month_targets.update(_parse_json_list(h.external_userids))
            month_targets.update(_parse_json_list(h.chat_ids))
        new_targets = external_userids or chat_ids
        for key in new_targets:
            if month_targets[key] + 1 > month_days:
                risk_over.append(key)
    if risk_over and not body.force:
        # 409 风险提示：前端弹窗确认后携 force=true 重试创建
        raise HTTPException(
            status_code=409,
            detail=schemas.MsgRiskDetail(
                limit=month_days,
                over_limit_count=len(risk_over),
                over_limit_samples=risk_over[:RISK_SAMPLE_LIMIT],
                message=(
                    f"频控风险：{len(risk_over)} 个目标本月接收数将超过上限"
                    f"（当月天数 {month_days}），超出部分企微将拒绝发送；"
                    "确认继续请重试并携带 force=true"
                ),
            ).model_dump(),
        )

    # ---------------- ④ 调企微 add_msg_template ----------------
    try:
        client = build_groupmsg_client(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    attachments = [a.model_dump() for a in body.attachments]
    sender_arg: Optional[str] = None
    if body.chat_type == "group":
        # group：sender 必填且为单一成员（schema 已强校验恰好 1 人）
        sender_arg = sender_userids[0]
    # single：不传 sender——企微按各客户跟进成员派发（联调口径），
    # 本地 sender_userids 用于行级校验与回执成员预期

    msgid = ""
    fail_errcode: Optional[int] = None
    fail_errmsg: Optional[str] = None
    try:
        resp = await call_with_retry(
            lambda: client.add_msg_template(
                chat_type=body.chat_type,
                text=body.text,
                attachments=attachments,
                external_userid=external_userids,
                chat_id_list=chat_ids,
                sender=sender_arg,
                allow_select=body.allow_select,
                tag_filter=body.tag_filter,
            )
        )
        msgid = resp.get("msgid") or ""
        if not msgid:
            raise WeComApiError(None, "add_msg_template 未返回 msgid", "unknown")
    except WeComApiError as exc:
        fail_errcode = exc.errcode
        fail_errmsg = (sanitize_errmsg(exc.errmsg, limit=255) or "") or "企微群发创建失败"

    # ---------------- ⑤ 落库（成功/失败都创建记录，失败可查因） ----------------
    target_count = len(external_userids) if body.chat_type == "single" else len(chat_ids)
    if body.target_type != "specify":
        target_count = 0  # tag/all 由企微侧圈选，本地创建期未知
    task = WeComMsgTask(
        task_name=body.task_name,
        msgid=msgid or None,
        chat_type=body.chat_type,
        target_type=body.target_type,
        tag_filter=json.dumps(body.tag_filter, ensure_ascii=False) if body.tag_filter else None,
        external_userids=json.dumps(external_userids, ensure_ascii=False) if external_userids else None,
        chat_ids=json.dumps(chat_ids, ensure_ascii=False) if chat_ids else None,
        sender_userids=json.dumps(sender_userids, ensure_ascii=False),
        allow_select=bool(body.allow_select),
        text_content=body.text,
        attachments=json.dumps(attachments, ensure_ascii=False) if attachments else None,
        status="created" if msgid else "failed",
        fail_errcode=fail_errcode,
        fail_errmsg=fail_errmsg,
        target_count=target_count,
        risk_noted=bool(body.force) and bool(risk_over),
        creator_userid=login.wecom_userid,
        creator=login.username[:64],
        updater=login.username[:64],
    )
    db.add(task)
    db.add(
        SystemAuthLog(
            username=login.username[:64],
            action="msg_task_create",
            status=1 if msgid else 0,
            remark=(
                f"创建群发任务 {body.task_name[:32]} chat_type={body.chat_type} "
                f"target_type={body.target_type} msgid={msgid or '无'}"
            )[:255],
        )
    )
    db.commit()
    db.refresh(task)

    item = _task_item(db, task)
    return schemas.MsgTaskCreateResponse(
        **item.model_dump(),
        risk_confirmed=bool(body.force) and bool(risk_over),
        message=(
            "群发任务已创建，等待发送成员在企微客户端确认（回执将自动轮询）"
            if msgid
            else f"企微群发创建失败（errcode={fail_errcode}），任务已记录，可查看失败原因"
        ),
    )


# ---------------------------------------------------------------------------
# GET / 任务列表
# ---------------------------------------------------------------------------
@router.get("", response_model=schemas.MsgTaskListResponse, summary="群发任务列表分页（行级过滤）")
def list_msg_tasks(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    keyword: Optional[str] = Query(default=None, max_length=64, description="任务名关键字"),
    status: Optional[str] = Query(default=None, max_length=16, description="状态筛选"),
    chat_type: Optional[str] = Query(default=None, max_length=16, description="single/group"),
    create_time_start: Optional[date] = Query(default=None, description="创建时间起（含）"),
    create_time_end: Optional[date] = Query(default=None, description="创建时间止（含）"),
    login: LoginUser = Depends(require_perm(PERM_MSG_READ)),
    db: Session = Depends(get_db),
) -> schemas.MsgTaskListResponse:
    scope = get_visible_scope(login, db)
    stmt = select(WeComMsgTask).where(WeComMsgTask.deleted == 0)
    # 行级：创建者 = 本人或可见域内成员（visible_task_creators 唯一注入点）
    if scope.wecom_userids is not None:
        names = _visible_creator_names(db, login, scope)
        stmt = stmt.where(WeComMsgTask.creator.in_(names or {login.username}))
    if status:
        stmt = stmt.where(WeComMsgTask.status == status)
    if chat_type:
        stmt = stmt.where(WeComMsgTask.chat_type == chat_type)
    if keyword:
        stmt = stmt.where(WeComMsgTask.task_name.like(f"%{keyword}%"))
    if create_time_start is not None:
        stmt = stmt.where(WeComMsgTask.create_time >= datetime.combine(create_time_start, time.min))
    if create_time_end is not None:
        stmt = stmt.where(WeComMsgTask.create_time <= datetime.combine(create_time_end, time.max))

    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    stmt = stmt.order_by(WeComMsgTask.create_time.desc(), WeComMsgTask.id.desc())
    rows = (
        db.execute(stmt.offset((page - 1) * page_size).limit(page_size))
        .scalars()
        .all()
    )
    items = [_task_item(db, r) for r in rows]
    return schemas.MsgTaskListResponse(total=total, page=page, page_size=page_size, items=items)


# ---------------------------------------------------------------------------
# GET /{id} 任务详情（三要素统计 + 成员状态表）
# ---------------------------------------------------------------------------
@router.get("/{task_id}", response_model=schemas.MsgTaskDetail, summary="群发任务详情（404 防探测）")
def get_msg_task(
    task_id: int,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_MSG_READ)),
    db: Session = Depends(get_db),
) -> schemas.MsgTaskDetail:
    scope = get_visible_scope(login, db)
    task = _load_task_or_404(db, task_id, login, scope)

    receipts = db.execute(
        select(WeComMsgReceipt).where(WeComMsgReceipt.msg_task_id == task.id)
        .order_by(WeComMsgReceipt.send_status.desc(), WeComMsgReceipt.member_userid.asc())
    ).scalars().all()

    # 每成员触达数（send_state=1 的明细行数，一次聚合查询防 N+1）
    touch_rows = db.execute(
        select(WeComMsgSendDetail.member_userid, func.count())
        .where(
            WeComMsgSendDetail.msg_task_id == task.id,
            WeComMsgSendDetail.send_state == SEND_STATUS_SENT,
        )
        .group_by(WeComMsgSendDetail.member_userid)
    ).all()
    touch_map: Dict[str, int] = {uid: int(cnt or 0) for uid, cnt in touch_rows}

    name_map = _member_names(db, [r.member_userid for r in receipts])
    members = [
        schemas.MsgMemberStatusItem(
            member_userid=r.member_userid,
            member_name=name_map.get(r.member_userid, ""),
            send_status=r.send_status or 0,
            send_time=r.send_time,
            touch_count=touch_map.get(r.member_userid, 0),
        )
        for r in receipts
    ]

    # V1.0 M3：敏感详情页加载审计（仅成功路径记 view；404 探测不记）
    log_access(request, login, "view", "msg_task_detail", scope=f"task_id={task_id}")
    return schemas.MsgTaskDetail(
        id=task.id,
        task_name=task.task_name,
        msgid=task.msgid,
        chat_type=task.chat_type,
        target_type=task.target_type,
        tag_filter=json.loads(task.tag_filter) if task.tag_filter else None,
        external_userids=_parse_json_list(task.external_userids),
        chat_ids=_parse_json_list(task.chat_ids),
        sender_userids=_parse_json_list(task.sender_userids),
        allow_select=bool(task.allow_select),
        text=task.text_content,
        attachments=json.loads(task.attachments) if task.attachments else [],
        status=task.status or "created",
        fail_errcode=task.fail_errcode,
        fail_errmsg=task.fail_errmsg,
        target_count=task.target_count or 0,
        risk_noted=bool(task.risk_noted),
        creator_name=task.creator or "",
        cancel_time=task.cancel_time,
        create_time=task.create_time,
        stats=_stats(db, task),
        members=members,
    )


# ---------------------------------------------------------------------------
# GET /{id}/send-result 触达明细分页
# ---------------------------------------------------------------------------
@router.get(
    "/{task_id}/send-result",
    response_model=schemas.MsgSendResultListResponse,
    summary="触达明细分页（客户/群可追溯 + 企微原始状态码）",
)
def list_send_result(
    task_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    member_userid: Optional[str] = Query(default=None, max_length=64, description="按发送成员筛选"),
    send_state: Optional[int] = Query(default=None, ge=0, le=4, description="按触达状态筛选"),
    login: LoginUser = Depends(require_perm(PERM_MSG_READ)),
    db: Session = Depends(get_db),
) -> schemas.MsgSendResultListResponse:
    scope = get_visible_scope(login, db)
    task = _load_task_or_404(db, task_id, login, scope)

    stmt = select(WeComMsgSendDetail).where(WeComMsgSendDetail.msg_task_id == task.id)
    if member_userid:
        stmt = stmt.where(WeComMsgSendDetail.member_userid == member_userid)
    if send_state is not None:
        stmt = stmt.where(WeComMsgSendDetail.send_state == send_state)
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    stmt = stmt.order_by(
        WeComMsgSendDetail.send_state.desc(),
        WeComMsgSendDetail.member_userid.asc(),
        WeComMsgSendDetail.target_key.asc(),
    )
    rows = (
        db.execute(stmt.offset((page - 1) * page_size).limit(page_size))
        .scalars()
        .all()
    )

    # 名称批量解析（防 N+1）：成员 / 客户 / 群
    member_map = _member_names(db, list({r.member_userid for r in rows}))
    ext_ids = [r.external_userid for r in rows if r.external_userid]
    chat_ids = [r.chat_id for r in rows if r.chat_id]
    customer_map: Dict[str, str] = {}
    if ext_ids:
        customer_map = {
            uid: (name or "")
            for uid, name in db.execute(
                select(WeComCustomer.external_userid, WeComCustomer.name).where(
                    WeComCustomer.external_userid.in_(ext_ids)
                )
            ).all()
        }
    group_map: Dict[str, str] = {}
    if chat_ids:
        group_map = {
            cid: (name or "")
            for cid, name in db.execute(
                select(WeComGroupChat.chat_id, WeComGroupChat.name).where(
                    WeComGroupChat.chat_id.in_(chat_ids)
                )
            ).all()
        }

    items = [
        schemas.MsgSendResultItem(
            member_userid=r.member_userid,
            member_name=member_map.get(r.member_userid, ""),
            external_userid=r.external_userid,
            customer_name=customer_map.get(r.external_userid or "", "") or None,
            chat_id=r.chat_id,
            group_name=group_map.get(r.chat_id or "", "") or None,
            send_state=r.send_state or 0,
            send_time=r.send_time,
        )
        for r in rows
    ]
    return schemas.MsgSendResultListResponse(
        total=total, page=page, page_size=page_size, items=items
    )


# ---------------------------------------------------------------------------
# POST /{id}/refresh 手动刷新回执
# ---------------------------------------------------------------------------
@router.post(
    "/{task_id}/refresh",
    response_model=schemas.MsgRefreshResponse,
    summary="手动刷新回执（后台轮询兜底，立即拉取一轮）",
)
async def refresh_msg_task_api(
    task_id: int,
    login: LoginUser = Depends(require_perm(PERM_MSG_READ)),
    db: Session = Depends(get_db),
) -> schemas.MsgRefreshResponse:
    scope = get_visible_scope(login, db)
    task = _load_task_or_404(db, task_id, login, scope)
    try:
        client = build_groupmsg_client(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result = await refresh_msg_task(db, client, task)
    return schemas.MsgRefreshResponse(
        id=task.id,
        status=task.status or "created",
        message=result.message(),
    )


# ---------------------------------------------------------------------------
# POST /{id}/cancel 确认前取消
# ---------------------------------------------------------------------------
@router.post(
    "/{task_id}/cancel",
    response_model=schemas.MsgTaskCreateResponse,
    summary="确认前取消（本地语义 + 审计；企微无撤回接口）",
)
def cancel_msg_task(
    task_id: int,
    login: LoginUser = Depends(require_perm(PERM_MSG_CREATE)),
    db: Session = Depends(get_db),
) -> schemas.MsgTaskCreateResponse:
    scope = get_visible_scope(login, db)
    task = _load_task_or_404(db, task_id, login, scope)

    # own-or-privileged：创建者本人或 ALL 档（admin），否则 403
    if scope.wecom_userids is not None and (task.creator or "") != login.username:
        raise HTTPException(status_code=403, detail="仅任务创建者或管理员可取消任务")

    status = task.status or "created"
    if status == "canceled":
        raise HTTPException(status_code=400, detail="任务已取消（无需重复操作）")
    if status != "created":
        # confirming/done/partial：已有成员确认或发送
        raise HTTPException(
            status_code=400,
            detail=f"任务状态为「{MSG_STATUS_LABEL.get(status, status)}」，已有成员确认/发送，无法取消",
        )

    task.status = "canceled"
    task.cancel_time = datetime.now()
    task.updater = login.username[:64]
    db.add(task)
    db.add(
        SystemAuthLog(
            username=login.username[:64],
            action="msg_task_cancel",
            status=1,
            remark=(
                f"取消群发任务 {task.task_name[:32]} task_id={task.id} msgid={task.msgid or '无'}"
                "（本地取消：企业微信无群发撤回接口，若成员已确认则以企微侧为准）"
            )[:255],
        )
    )
    db.commit()
    db.refresh(task)

    item = _task_item(db, task)
    return schemas.MsgTaskCreateResponse(
        **item.model_dump(),
        risk_confirmed=False,
        message=(
            "任务已在本地取消。注意：企业微信不提供群发撤回接口，"
            "若发送成员已收到任务提醒，请另行通知其忽略"
        ),
    )
