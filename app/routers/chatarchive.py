# -*- coding: utf-8 -*-
"""会话内容存档 API 路由（W11，方案 §6 / chatarchive_backend_tasks.md §2.4）。

| 前缀 | 权限点 | 端点 |
|---|---|---|
| /api/v1/wecom/chatarchive/members | wecom:chatarchive:config | 存档员工列表/添加/批量/软删 |
| /api/v1/wecom/chatarchive/config | wecom:chatarchive:config | 配置查看/保存/测试连接/生成密钥对 |
| /api/v1/wecom/chatarchive/sync | wecom:chatarchive:config | 触发同步/任务列表/任务详情 |
| /api/v1/wecom/chatarchive | wecom:chatarchive:read | 会话列表/消息/客户子 Tab/统计（reveal/media 留 T3） |

安全要求：
- 全路由经 require_perm 鉴权；行级统一 apply_chat_archive_scope 注入
  （唯一注入点纪律，方案 §5.3：禁止业务路由自行拼行级条件）
- 不可见消息/会话统一 404 防探测（与不存在逐字节一致，口径同 W6/W7）
- 正文默认脱敏 content_masked 占位；secret/私钥响应 mask_secret（****尾4位）
- reveal 与 media 回显留 T3（本轮不实现，但留接口注释）
"""
import logging
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional

from cryptography.hazmat.primitives import serialization
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import schemas
from app.crypto import DecryptError, EnvelopeCipher, safe_decrypt
from app.crypto_archive import generate_rsa_keypair, load_private_key
from app.data_scope import apply_chat_archive_scope, get_visible_scope
from app.db import get_db
from app.models import (
    WeComChatArchiveConfig,
    WeComChatArchiveMember,
    WeComChatArchiveMsg,
    WeComMember,
    WeComSyncTask,
)
from app.rbac import (
    PERM_CHATARCHIVE_CONFIG,
    PERM_CHATARCHIVE_READ,
    PERM_CUSTOMER_READ,
    LoginUser,
    require_perm,
)
from app.schemas import mask_secret
from app.sync.chatarchive import _resolve_credentials, chatarchive_runner
from wecom_client.contacts import WeComApiError
from wecom_client.msgaudit import MsgAuditClient
from wecom_client.rate_limit import RateLimiter, get_shared_api_pacer

logger = logging.getLogger("wecom.chatarchive")

# 4 组前缀分别建 router，全部路由定义后在文件末尾合并到对外 router
# （include_router 是快照拷贝，必须在装饰器注册完之后调用，
#   否则子路由后注册的端点不会进入对外 router —— 2026-11-25 修复的注册顺序 bug）
members_router = APIRouter(prefix="/api/v1/wecom/chatarchive/members", tags=["会话存档·员工"])
config_router = APIRouter(prefix="/api/v1/wecom/chatarchive/config", tags=["会话存档·配置"])
sync_router = APIRouter(prefix="/api/v1/wecom/chatarchive/sync", tags=["会话存档·同步"])
read_router = APIRouter(prefix="/api/v1/wecom/chatarchive", tags=["会话存档·查看统计"])

router = APIRouter()


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _archive_member_subq():
    """存档员工（status=1）子查询，供 apply_chat_archive_scope 注入。"""
    return select(WeComChatArchiveMember.member_id).where(
        WeComChatArchiveMember.status == 1, WeComChatArchiveMember.deleted == 0
    )


def _scoped_msg_stmt(scope):
    """会话消息基础查询（含行级注入 + 逻辑删除过滤）。"""
    stmt = select(WeComChatArchiveMsg).where(WeComChatArchiveMsg.deleted == 0)
    return apply_chat_archive_scope(
        stmt, scope,
        WeComChatArchiveMsg.sender_member_id,
        WeComChatArchiveMsg.receiver_member_id,
        _archive_member_subq(),
    )


def _conversation_key_of(receiver_type: str, room_id: Optional[str],
                         sender_userid: str, receiver_id: str) -> str:
    """会话聚合 key：单聊 min:max，群聊 room_id（chatarchive_backend_tasks.md §8 #7 建议）。"""
    if receiver_type == "group":
        return f"g:{room_id or ''}"
    a, b = sender_userid, receiver_id or ""
    return f"s:{min(a, b)}:{max(a, b)}"


def _masked_decrypt(cipher: EnvelopeCipher, enc_value: Optional[str]) -> Optional[str]:
    """解密并脱敏为 ****尾4位；解密失败返回 ****（不泄露明文/密文）。"""
    if not enc_value:
        return None
    try:
        return mask_secret(safe_decrypt(cipher, enc_value))
    except DecryptError:
        return "****"


def _public_from_private(private_pem: str) -> str:
    """由私钥 PEM 派生公钥 PEM（用户只传私钥时补全公钥）。"""
    key = load_private_key(private_pem)
    return key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")


def _config_item(row: WeComChatArchiveConfig) -> schemas.ChatArchiveConfigItem:
    """ORM -> 脱敏配置条目（secret/私钥 ****尾4位，公钥明文）。"""
    cipher = EnvelopeCipher()
    return schemas.ChatArchiveConfigItem(
        id=row.id,
        config_name=row.config_name,
        publickey_ver=row.publickey_ver,
        archive_secret_masked=_masked_decrypt(cipher, row.archive_secret_enc),
        rsa_public_key=row.rsa_public_key or "",
        rsa_private_key_masked=_masked_decrypt(cipher, row.rsa_private_key_enc),
        status=row.status,
        remark=row.remark,
        create_time=row.create_time,
        update_time=row.update_time or row.create_time,
    )


def _save_config(
    db: Session,
    *,
    config_name: str,
    archive_secret: Optional[str],
    rsa_public_key: Optional[str],
    rsa_private_key: Optional[str],
    remark: Optional[str],
    operator: str,
) -> WeComChatArchiveConfig:
    """保存会话存档配置：新公钥 → 新 publickey_ver 行 status=1，旧行 status=0。

    - archive_secret 留空：复用当前启用行密文（首次必填）
    - rsa_private_key 留空：服务端生成密钥对；提供私钥则派生/沿用公钥
    - secret / 私钥均 EnvelopeCipher 加密落库，公钥明文落库
    """
    cipher = EnvelopeCipher()
    if archive_secret:
        secret_enc = cipher.encrypt(archive_secret)
    else:
        existing = db.execute(
            select(WeComChatArchiveConfig)
            .where(WeComChatArchiveConfig.status == 1, WeComChatArchiveConfig.deleted == 0)
            .order_by(WeComChatArchiveConfig.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        secret_enc = existing.archive_secret_enc if existing is not None else None
        if not secret_enc:
            raise HTTPException(status_code=400, detail="首次配置需提供 archive_secret")

    if rsa_private_key:
        private_pem = rsa_private_key
        public_pem = rsa_public_key or _public_from_private(private_pem)
    else:
        public_pem, private_pem = generate_rsa_keypair()

    private_enc = cipher.encrypt(private_pem)
    max_ver = db.scalar(select(func.max(WeComChatArchiveConfig.publickey_ver))) or 0
    new_ver = int(max_ver) + 1

    # 旧启用行灰度保留（status=0），新行 status=1
    for old in db.execute(
        select(WeComChatArchiveConfig).where(
            WeComChatArchiveConfig.status == 1, WeComChatArchiveConfig.deleted == 0
        )
    ).scalars().all():
        old.status = 0
        old.updater = operator[:64]
        db.add(old)

    row = WeComChatArchiveConfig(
        config_name=config_name[:64],
        publickey_ver=new_ver,
        archive_secret_enc=secret_enc,
        rsa_public_key=public_pem,
        rsa_private_key_enc=private_enc,
        status=1,
        remark=remark,
        creator=operator[:64],
        updater=operator[:64],
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    logger.info("会话存档配置已保存 config_id=%s publickey_ver=%s operator=%s",
                row.id, row.publickey_ver, operator)
    return row


def _member_name_map(db: Session, member_ids: List[int]) -> Dict[int, str]:
    """成员 id → 姓名 映射（联查展示）。"""
    if not member_ids:
        return {}
    return {
        mid: name
        for mid, name in db.execute(
            select(WeComMember.id, WeComMember.name).where(WeComMember.id.in_(member_ids))
        ).all()
    }


# ---------------------------------------------------------------------------
# 存档员工（wecom:chatarchive:config）
# ---------------------------------------------------------------------------
@members_router.get("", response_model=schemas.ChatArchiveMemberListResponse)
def list_archive_members(
    keyword: str = Query(default="", description="按 wecom_userid 过滤"),
    status: Optional[int] = Query(default=None, description="1 启用 / 0 停用"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_CONFIG)),
    db: Session = Depends(get_db),
):
    """存档员工分页列表（联查成员姓名）。"""
    stmt = select(WeComChatArchiveMember).where(WeComChatArchiveMember.deleted == 0)
    if keyword:
        stmt = stmt.where(WeComChatArchiveMember.wecom_userid.contains(keyword.strip()))
    if status is not None:
        stmt = stmt.where(WeComChatArchiveMember.status == status)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.execute(
        stmt.order_by(WeComChatArchiveMember.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ).scalars().all()
    names = _member_name_map(db, [r.member_id for r in rows])
    items = [
        schemas.ChatArchiveMemberItem(
            id=r.id, member_id=r.member_id, wecom_userid=r.wecom_userid,
            name=names.get(r.member_id), scope=r.scope, status=r.status,
            remark=r.remark, create_time=r.create_time,
        )
        for r in rows
    ]
    return schemas.ChatArchiveMemberListResponse(
        total=total, page=page, page_size=page_size, items=items
    )


@members_router.post("", response_model=schemas.ChatArchiveMemberItem)
def add_archive_member(
    req: schemas.ChatArchiveMemberAddRequest,
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_CONFIG)),
    db: Session = Depends(get_db),
):
    """添加单个存档员工（校验 wecom_member 存在）。"""
    member = db.execute(
        select(WeComMember).where(WeComMember.wecom_userid == req.wecom_userid)
    ).scalar_one_or_none()
    if member is None:
        raise HTTPException(status_code=400, detail="成员不存在（wecom_userid 未同步，请先同步通讯录）")
    existing = db.execute(
        select(WeComChatArchiveMember).where(
            WeComChatArchiveMember.wecom_userid == req.wecom_userid,
            WeComChatArchiveMember.deleted == 0,
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="该成员已在存档员工中")
    row = WeComChatArchiveMember(
        member_id=member.id,
        wecom_userid=member.wecom_userid,
        scope=req.scope,
        status=1,
        remark=req.remark,
        creator=login.username[:64],
        updater=login.username[:64],
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return schemas.ChatArchiveMemberItem(
        id=row.id, member_id=row.member_id, wecom_userid=row.wecom_userid,
        name=member.name, scope=row.scope, status=row.status, remark=row.remark,
        create_time=row.create_time,
    )


@members_router.put("", response_model=schemas.MessageResponse)
def batch_archive_members(
    req: schemas.ChatArchiveMemberBatchRequest,
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_CONFIG)),
    db: Session = Depends(get_db),
):
    """批量添加/启停存档员工（按 wecom_userid upsert）。"""
    for item in req.items:
        member = db.execute(
            select(WeComMember).where(WeComMember.wecom_userid == item.wecom_userid)
        ).scalar_one_or_none()
        if member is None:
            raise HTTPException(status_code=400, detail=f"成员不存在：{item.wecom_userid}")
        row = db.execute(
            select(WeComChatArchiveMember).where(
                WeComChatArchiveMember.wecom_userid == item.wecom_userid,
                WeComChatArchiveMember.deleted == 0,
            )
        ).scalar_one_or_none()
        if row is None:
            db.add(WeComChatArchiveMember(
                member_id=member.id,
                wecom_userid=member.wecom_userid,
                scope=item.scope or "all",
                status=item.status if item.status is not None else 1,
                remark=None,
                creator=login.username[:64],
                updater=login.username[:64],
            ))
        else:
            if item.scope is not None:
                row.scope = item.scope
            if item.status is not None:
                row.status = item.status
            row.updater = login.username[:64]
            db.add(row)
    db.commit()
    return schemas.MessageResponse(message=f"已处理 {len(req.items)} 个存档员工")


@members_router.delete("/{member_id}", response_model=schemas.MessageResponse)
def delete_archive_member(
    member_id: int,
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_CONFIG)),
    db: Session = Depends(get_db),
):
    """软删存档员工（deleted=1，保留历史）。"""
    row = db.get(WeComChatArchiveMember, member_id)
    if row is None or row.deleted == 1:
        raise HTTPException(status_code=404, detail="存档员工不存在")
    row.deleted = 1
    row.updater = login.username[:64]
    db.add(row)
    db.commit()
    return schemas.MessageResponse(message="已移除存档员工")


# ---------------------------------------------------------------------------
# 配置（wecom:chatarchive:config）
# ---------------------------------------------------------------------------
@config_router.get("", response_model=schemas.ChatArchiveConfigResponse)
def get_archive_config(
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_CONFIG)),
    db: Session = Depends(get_db),
):
    """当前会话存档配置（多版本私钥列表，secret/私钥脱敏）。"""
    rows = db.execute(
        select(WeComChatArchiveConfig)
        .where(WeComChatArchiveConfig.deleted == 0)
        .order_by(WeComChatArchiveConfig.publickey_ver.desc())
    ).scalars().all()
    return schemas.ChatArchiveConfigResponse(items=[_config_item(r) for r in rows])


@config_router.post("", response_model=schemas.ChatArchiveConfigItem)
def save_archive_config(
    req: schemas.ChatArchiveConfigSaveRequest,
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_CONFIG)),
    db: Session = Depends(get_db),
):
    """保存会话存档配置（新公钥 → 新 publickey_ver 行 status=1，旧行 status=0）。"""
    row = _save_config(
        db,
        config_name=req.config_name,
        archive_secret=req.archive_secret,
        rsa_public_key=req.rsa_public_key,
        rsa_private_key=req.rsa_private_key,
        remark=req.remark,
        operator=login.username,
    )
    return _config_item(row)


@config_router.post("/generate-keypair", response_model=schemas.ChatArchiveKeypairResponse)
def generate_archive_keypair(
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_CONFIG)),
    db: Session = Depends(get_db),
):
    """服务端生成 RSA-2048 密钥对：私钥加密落库，仅返回公钥（不返回私钥明文）。"""
    public_pem, private_pem = generate_rsa_keypair()
    row = _save_config(
        db,
        config_name="主环境",
        archive_secret=None,  # 复用当前启用 secret（首次需先保存 secret）
        rsa_public_key=public_pem,
        rsa_private_key=private_pem,
        remark="服务端生成密钥对",
        operator=login.username,
    )
    return schemas.ChatArchiveKeypairResponse(rsa_public_key=row.rsa_public_key)


@config_router.post("/test-connection", response_model=schemas.ChatArchiveTestConnectionResponse)
async def test_archive_connection(
    req: schemas.ChatArchiveConfigSaveRequest,
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_CONFIG)),
    db: Session = Depends(get_db),
):
    """连通性测试：getchatdata seq=0 limit=1 试拉（不落库、不保存）。"""
    config, corp_id, secret, _ = _resolve_credentials(db)
    test_secret = req.archive_secret or secret
    test_corpid = req.corp_id or corp_id
    if not test_secret or not test_corpid:
        raise HTTPException(status_code=400, detail="缺少 corpid 或 archive_secret（请先保存配置）")
    config_id = config.id if config is not None else 0
    # 测试连接走共享节奏器（性能审查 P2-9：直连点统一注入；并发 1 保测试语义）
    rate_limiter = RateLimiter(max_concurrency=1, pacer=get_shared_api_pacer())
    client = MsgAuditClient(config_id, test_corpid, test_secret, rate_limiter=rate_limiter)
    try:
        data = await client.getchatdata(0, 1)
        return schemas.ChatArchiveTestConnectionResponse(
            success=data.get("errcode") == 0,
            errcode=data.get("errcode"),
            errmsg="",
            message="连接成功" if data.get("errcode") == 0 else "接口返回错误",
        )
    except WeComApiError as exc:
        return schemas.ChatArchiveTestConnectionResponse(
            success=False, errcode=exc.errcode, errmsg=exc.errmsg or "", message="连接失败"
        )


# ---------------------------------------------------------------------------
# 同步触发（wecom:chatarchive:config）
# ---------------------------------------------------------------------------
@sync_router.post("", response_model=schemas.ChatArchiveSyncTriggerResponse)
def trigger_archive_sync(
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_CONFIG)),
    db: Session = Depends(get_db),
):
    """触发会话存档同步（后台执行；running 409）。"""
    if chatarchive_runner.has_running():
        raise HTTPException(status_code=409, detail="存在运行中的会话存档同步任务")
    task_id = chatarchive_runner.trigger(operator=login.username, trigger_type="manual")
    return schemas.ChatArchiveSyncTriggerResponse(task_id=task_id)


def _sync_task_item(task: WeComSyncTask) -> schemas.SyncTaskItem:
    """wecom_sync_task → 列表项（复用 W1 口径）。"""
    elapsed = None
    if task.start_time is not None:
        end = task.end_time or datetime.now()
        elapsed = max(0, int((end - task.start_time).total_seconds()))
    done = (task.success or 0) + (task.fail or 0)
    progress = min(100, int(done * 100 / task.total)) if (task.total or 0) > 0 else None
    return schemas.SyncTaskItem(
        id=task.id, task_type=task.task_type, trigger_type=task.trigger_type,
        status=task.status, total=task.total or 0, success=task.success or 0,
        fail=task.fail or 0, start_time=task.start_time, end_time=task.end_time,
        elapsed_seconds=elapsed, progress=progress if task.status == "running" else None,
        remark=task.remark, create_time=task.create_time,
    )


@sync_router.get("/tasks", response_model=schemas.SyncTaskListResponse)
def list_archive_tasks(
    status: Optional[str] = Query(default=None, description="running/success/partial/failed"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_CONFIG)),
    db: Session = Depends(get_db),
):
    """会话存档同步任务分页列表（task_type=chatarchive）。"""
    stmt = select(WeComSyncTask).where(WeComSyncTask.task_type == "chatarchive")
    if status:
        stmt = stmt.where(WeComSyncTask.status == status)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.execute(
        stmt.order_by(WeComSyncTask.id.desc()).offset((page - 1) * page_size).limit(page_size)
    ).scalars().all()
    return schemas.SyncTaskListResponse(
        total=total, page=page, page_size=page_size,
        items=[_sync_task_item(t) for t in rows],
    )


@sync_router.get("/tasks/{task_id}", response_model=schemas.SyncTaskDetail)
def get_archive_task(
    task_id: int,
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_CONFIG)),
    db: Session = Depends(get_db),
):
    """会话存档同步任务详情。"""
    task = db.get(WeComSyncTask, task_id)
    if task is None or task.task_type != "chatarchive":
        raise HTTPException(status_code=404, detail="任务不存在")
    return schemas.SyncTaskDetail(**_sync_task_item(task).model_dump(), logs_total=0)


# ---------------------------------------------------------------------------
# 会话查看统计（wecom:chatarchive:read）
# ---------------------------------------------------------------------------
@read_router.get("/conversations", response_model=schemas.ChatArchiveConversationListResponse)
def list_conversations(
    receiver_type: Optional[str] = Query(default=None, description="single / group"),
    start_date: Optional[date] = Query(default=None, description="起始日期（含）"),
    end_date: Optional[date] = Query(default=None, description="结束日期（含）"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_READ)),
    db: Session = Depends(get_db),
):
    """会话聚合列表（结构化筛选，无正文关键词搜索）。"""
    scope = get_visible_scope(login, db)
    stmt = _scoped_msg_stmt(scope)
    if receiver_type:
        stmt = stmt.where(WeComChatArchiveMsg.receiver_type == receiver_type)
    if start_date:
        stmt = stmt.where(WeComChatArchiveMsg.msg_time >= datetime.combine(start_date, time.min))
    if end_date:
        stmt = stmt.where(WeComChatArchiveMsg.msg_time < datetime.combine(end_date, time.min) + timedelta(days=1))

    rows = db.execute(
        stmt.order_by(WeComChatArchiveMsg.msg_time.desc())
    ).scalars().all()

    agg: Dict[str, dict] = {}
    for r in rows:
        key = _conversation_key_of(r.receiver_type, r.room_id, r.sender_userid, r.receiver_id)
        entry = agg.get(key)
        if entry is None:
            agg[key] = {
                "key": key,
                "conversation_type": r.receiver_type,
                "peer_userid": None if r.receiver_type == "group" else (
                    r.receiver_id if r.sender_type == 1 else r.sender_userid
                ),
                "room_id": r.room_id if r.receiver_type == "group" else None,
                "last_msg_time": r.msg_time,
                "msg_count": 1,
            }
        else:
            entry["msg_count"] += 1
            if r.msg_time > entry["last_msg_time"]:
                entry["last_msg_time"] = r.msg_time
                entry["peer_userid"] = None if r.receiver_type == "group" else (
                    r.receiver_id if r.sender_type == 1 else r.sender_userid
                )

    items = sorted(agg.values(), key=lambda x: x["last_msg_time"] or datetime.min, reverse=True)
    total = len(items)
    page_items = items[(page - 1) * page_size: page * page_size]
    return schemas.ChatArchiveConversationListResponse(
        total=total, page=page, page_size=page_size,
        items=[schemas.ChatArchiveConversationItem(**it) for it in page_items],
    )


@read_router.get("/conversations/{key}/messages", response_model=schemas.ChatArchiveMessageListResponse)
def list_conversation_messages(
    key: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_READ)),
    db: Session = Depends(get_db),
):
    """会话消息分页（正文默认脱敏）。key 解析：单聊 s:min:max，群聊 g:room_id。"""
    scope = get_visible_scope(login, db)
    stmt = _scoped_msg_stmt(scope)
    if key.startswith("g:"):
        room_id = key[2:]
        stmt = stmt.where(
            WeComChatArchiveMsg.receiver_type == "group",
            WeComChatArchiveMsg.room_id == room_id,
        )
    elif key.startswith("s:"):
        _, a, b = key.split(":")
        stmt = stmt.where(
            WeComChatArchiveMsg.receiver_type == "single",
            or_(
                (WeComChatArchiveMsg.sender_userid == a) & (WeComChatArchiveMsg.receiver_id == b),
                (WeComChatArchiveMsg.sender_userid == b) & (WeComChatArchiveMsg.receiver_id == a),
            ),
        )
    else:
        raise HTTPException(status_code=404, detail="会话不存在")

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    if total == 0:
        raise HTTPException(status_code=404, detail="会话不存在")
    rows = db.execute(
        stmt.order_by(WeComChatArchiveMsg.msg_time.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ).scalars().all()
    items = [
        schemas.ChatArchiveMessageItem(
            id=r.id, msgid=r.msgid, action=r.action, msg_type=r.msg_type,
            msg_time=r.msg_time, sender_userid=r.sender_userid, sender_type=r.sender_type,
            receiver_type=r.receiver_type, receiver_id=r.receiver_id, room_id=r.room_id,
            content_masked="****", content_hash=r.content_hash,
            sdkfileid=r.sdkfileid, media_url=r.media_url,
        )
        for r in rows
    ]
    return schemas.ChatArchiveMessageListResponse(
        total=total, page=page, page_size=page_size, items=items
    )


@read_router.get("/customers/{customer_id}/messages", response_model=schemas.ChatArchiveMessageListResponse)
def list_customer_messages(
    customer_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    login: LoginUser = Depends(require_perm(PERM_CUSTOMER_READ)),
    db: Session = Depends(get_db),
):
    """客户详情子 Tab：客户相关会话消息（复用 customer:read 进入 + 内部校验 chatarchive:read）。"""
    if not login.has_perm(PERM_CHATARCHIVE_READ):
        raise HTTPException(status_code=403, detail="无会话存档查看权限")
    scope = get_visible_scope(login, db)
    stmt = _scoped_msg_stmt(scope)
    stmt = stmt.where(
        or_(
            WeComChatArchiveMsg.sender_customer_id == customer_id,
            WeComChatArchiveMsg.receiver_customer_id == customer_id,
        )
    )
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.execute(
        stmt.order_by(WeComChatArchiveMsg.msg_time.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ).scalars().all()
    items = [
        schemas.ChatArchiveMessageItem(
            id=r.id, msgid=r.msgid, action=r.action, msg_type=r.msg_type,
            msg_time=r.msg_time, sender_userid=r.sender_userid, sender_type=r.sender_type,
            receiver_type=r.receiver_type, receiver_id=r.receiver_id, room_id=r.room_id,
            content_masked="****", content_hash=r.content_hash,
            sdkfileid=r.sdkfileid, media_url=r.media_url,
        )
        for r in rows
    ]
    return schemas.ChatArchiveMessageListResponse(
        total=total, page=page, page_size=page_size, items=items
    )


@read_router.post("/messages/{msgid}/reveal")
def reveal_message(msgid: str, login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_READ))):
    """正文明文查看（仅 admin + 写 system_auth_log 审计 action=sensitive_view）。

    ⚠️ T3 实现（本轮留接口注释，不实现）：需
    1. 校验 PERM_CHATARCHIVE_VIEW_SENSITIVE（仅 admin）
    2. 行级校验该消息可见（不可见 404）
    3. decrypt_sensitive(content_enc) 返回明文
    4. 写 system_auth_log(action=sensitive_view, remark=msgid)
    """
    raise HTTPException(status_code=501, detail="正文明文查看留待 T3 实现")


@read_router.get("/media/{sdkfileid}")
def get_media(sdkfileid: str, login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_READ))):
    """媒体回显（鉴权接口，不落静态目录明文）。

    ⚠️ T3 实现（本轮留接口注释，不实现）：需
    1. 按 sdkfileid 的 blind_index 定位加密媒体文件
    2. decrypt_sensitive + base64 decode 还原媒体字节
    3. 行级校验该媒体对应消息可见（不可见 404）
    """
    raise HTTPException(status_code=501, detail="媒体回显留待 T3 实现")


@read_router.get("/stats/overview", response_model=schemas.ChatArchiveStatOverviewResponse)
def stats_overview(
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_READ)),
    db: Session = Depends(get_db),
):
    """会话存档统计概览（当前可见域聚合）。"""
    scope = get_visible_scope(login, db)
    rows = db.execute(_scoped_msg_stmt(scope)).scalars().all()
    type_counter = Counter(r.msg_type for r in rows)
    chat_keys = {
        _conversation_key_of(r.receiver_type, r.room_id, r.sender_userid, r.receiver_id)
        for r in rows
    }
    # 存档员工数（ALL 档 = 全部启用员工；否则与可见成员交集）
    member_stmt = select(func.count()).select_from(WeComChatArchiveMember).where(
        WeComChatArchiveMember.status == 1, WeComChatArchiveMember.deleted == 0
    )
    if scope.member_ids is not None:
        member_stmt = member_stmt.where(WeComChatArchiveMember.member_id.in_(scope.member_ids or {-1}))
    member_total = db.scalar(member_stmt) or 0
    return schemas.ChatArchiveStatOverviewResponse(
        msg_total=len(rows),
        chat_total=len(chat_keys),
        member_total=member_total,
        text_cnt=type_counter.get("text", 0),
        image_cnt=type_counter.get("image", 0),
        voice_cnt=type_counter.get("voice", 0),
        video_cnt=type_counter.get("video", 0),
        file_cnt=type_counter.get("file", 0),
        link_cnt=type_counter.get("link", 0),
    )


@read_router.get("/stats/trend", response_model=schemas.ChatArchiveStatTrendResponse)
def stats_trend(
    days: int = Query(default=30, ge=1, le=180, description="最近 N 天"),
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_READ)),
    db: Session = Depends(get_db),
):
    """会话存档趋势（按日聚合，最近 N 天）。"""
    scope = get_visible_scope(login, db)
    start = datetime.combine(date.today() - timedelta(days=days - 1), time.min)
    stmt = _scoped_msg_stmt(scope).where(WeComChatArchiveMsg.msg_time >= start)
    rows = db.execute(stmt).scalars().all()
    by_day: Dict[date, dict] = defaultdict(lambda: {"msg_total": 0, "chats": set()})
    for r in rows:
        d = r.msg_time.date()
        by_day[d]["msg_total"] += 1
        by_day[d]["chats"].add(
            _conversation_key_of(r.receiver_type, r.room_id, r.sender_userid, r.receiver_id)
        )
    items = [
        schemas.ChatArchiveStatTrendItem(
            stat_date=d, msg_total=v["msg_total"], chat_total=len(v["chats"])
        )
        for d, v in sorted(by_day.items())
    ]
    return schemas.ChatArchiveStatTrendResponse(items=items)


@read_router.get("/stats/member-rank", response_model=schemas.ChatArchiveMemberRankResponse)
def stats_member_rank(
    days: int = Query(default=30, ge=1, le=180, description="最近 N 天"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    login: LoginUser = Depends(require_perm(PERM_CHATARCHIVE_READ)),
    db: Session = Depends(get_db),
):
    """会话存档成员排行（按消息数降序，最近 N 天）。"""
    scope = get_visible_scope(login, db)
    start = datetime.combine(date.today() - timedelta(days=days - 1), time.min)
    stmt = _scoped_msg_stmt(scope).where(WeComChatArchiveMsg.msg_time >= start)
    rows = db.execute(stmt).scalars().all()

    member_id_set = set()
    agg: Dict[int, dict] = defaultdict(lambda: {"msg_total": 0, "chats": set()})
    for r in rows:
        mid = r.sender_member_id if r.sender_type == 1 else r.receiver_member_id
        if not mid:
            continue
        member_id_set.add(mid)
        agg[mid]["msg_total"] += 1
        agg[mid]["chats"].add(
            _conversation_key_of(r.receiver_type, r.room_id, r.sender_userid, r.receiver_id)
        )
    member_map = db.execute(
        select(WeComMember.id, WeComMember.wecom_userid, WeComMember.name)
        .where(WeComMember.id.in_(member_id_set))
    ).all() if member_id_set else []
    info = {mid: (uid, name) for mid, uid, name in member_map}

    ranked = sorted(agg.items(), key=lambda kv: kv[1]["msg_total"], reverse=True)
    total = len(ranked)
    page_items = ranked[(page - 1) * page_size: page * page_size]
    items = [
        schemas.ChatArchiveMemberRankItem(
            member_userid=info.get(mid, ("", ""))[0],
            member_name=info.get(mid, ("", ""))[1],
            msg_total=v["msg_total"],
            chat_total=len(v["chats"]),
        )
        for mid, v in page_items
    ]
    return schemas.ChatArchiveMemberRankResponse(
        total=total, page=page, page_size=page_size, items=items
    )


# ---------------------------------------------------------------------------
# 对外 router 合并（必须在全部 @ 子路由装饰器注册完之后：include_router 快照拷贝）
# ---------------------------------------------------------------------------
router.include_router(members_router)
router.include_router(config_router)
router.include_router(sync_router)
router.include_router(read_router)
