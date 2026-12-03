# -*- coding: utf-8 -*-
"""企微事件回调接收端 + 客户变更事件查询/重放（W10 T4，w10_design.md §1.5/§四）。

双路由组：
1. `/api/v1/wecom/callback/external-contact`（企微服务器调用，**不走登录鉴权**，
   安全靠 Token 验签 + AES 解密 + receive_id 比对；幂等靠 dedup）：
   - GET：URL 验证（msg_signature 校验 → echostr 解密原样回显，标准企微协议）；
   - POST：验签解密 → **先落 wecom_event 再回 "success"**（企微 5s 超时约束，
     重逻辑全部在消费器）；验签/解密失败不落表回 "fail"；
   - **防事件循环**：API 写回操作不产生回调（企微官方口径，已核实），
     自身 upsert 不会反触发事件——注释固化；
   - 未配置回调凭据 → 503 明示未启用（引导接入配置页填写）。
2. `/api/v1/wecom/wecom-events`（admin，`system:dbconfig:*` 权限语义对齐系统运维）：
   - GET 分页查询（status/event_type 筛选）；
   - POST /{id}/replay：failed/skipped → pending（admin，审计 event_replay）+ 自动触发消费。

日志边界：回调报文无 unionid/secret 明文；error_msg 一律 sanitize。
"""
import logging
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import schemas
from app.crypto import DecryptError, EnvelopeCipher, safe_decrypt
from app.db import get_db
from app.models import WeComAccessConfig, WeComConfigAudit, WeComEvent
from app.rbac import PERM_DBCONFIG_READ, PERM_DBCONFIG_WRITE, LoginUser, require_perm
from app.sync.events import parse_event_xml, record_event
from app.sync.runner import sync_runner
from wecom_client.callback_crypto import CallbackCryptoError, WeComCallbackCrypto

logger = logging.getLogger("wecom.callback")

router = APIRouter(prefix="/api/v1/wecom/callback", tags=["企微事件回调"])
events_router = APIRouter(prefix="/api/v1/wecom/wecom-events", tags=["客户变更事件"])

# 常量应答（企微回调协议口径：success=确认接收；其余触发企微重试）
_ACK_SUCCESS = "success"
_ACK_FAIL = "fail"


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _build_crypto(db: Session) -> WeComCallbackCrypto:
    """从启用配置解密回调三元组；未配置 → 503 明示未启用（引导接入配置页）。"""
    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if cfg is None or not cfg.callback_token_enc or not cfg.callback_aes_key_enc:
        raise HTTPException(
            status_code=503,
            detail="事件回调未启用：请先在「企微接入配置」页填写回调 Token 与 EncodingAESKey 并保存",
        )
    try:
        cipher = EnvelopeCipher()
        token = safe_decrypt(cipher, cfg.callback_token_enc)
        aes_key = safe_decrypt(cipher, cfg.callback_aes_key_enc)
    except DecryptError as exc:
        logger.error("回调凭据解密失败 config_id=%s（KEK 不匹配？）", cfg.id)
        raise HTTPException(status_code=503,
                            detail="回调凭据解密失败（KEK 不匹配），请重新保存回调凭据") from exc
    try:
        return WeComCallbackCrypto(token, aes_key, cfg.corp_id)
    except CallbackCryptoError as exc:
        raise HTTPException(status_code=503, detail=f"回调凭据配置非法：{exc}") from exc


def _extract_encrypt_field(body: bytes) -> str:
    """从回调 POST 报文（XML）提取 Encrypt 密文字段。"""
    try:
        root = ET.fromstring(body)
        node = root.find("Encrypt")
        if node is not None and node.text:
            return node.text.strip()
    except ET.ParseError:
        pass
    raise CallbackCryptoError("POST 报文缺少 Encrypt 字段")


# ---------------------------------------------------------------------------
# GET /external-contact URL 验证（echostr 解密原样回显）
# ---------------------------------------------------------------------------
@router.get("/external-contact", response_class=PlainTextResponse,
            summary="回调 URL 验证（企微协议：验签 → echostr 解密回显）")
def verify_callback_url(
    request: Request,
    msg_signature: str = Query(..., description="签名（token/timestamp/nonce/echostr 四元组 sha1）"),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    echostr: str = Query(..., description="加密的验证串"),
    db: Session = Depends(get_db),
) -> PlainTextResponse:
    """标准企微回调验证协议：验签通过 → 解密 echostr 原样回显；失败不回显。"""
    try:
        crypto = _build_crypto(db)
        if not crypto.verify(msg_signature, timestamp, nonce, echostr):
            logger.warning("回调 URL 验证验签失败 ip=%s（不回显）", _client_ip(request))
            return PlainTextResponse(_ACK_FAIL, status_code=400)
        decrypted = crypto.decrypt(echostr)
        logger.info("回调 URL 验证通过 ip=%s", _client_ip(request))
        return PlainTextResponse(decrypted)
    except HTTPException:
        raise
    except CallbackCryptoError as exc:
        logger.warning("回调 URL 验证解密失败 ip=%s（不回显）：%s", _client_ip(request), exc)
        return PlainTextResponse(_ACK_FAIL, status_code=400)


# ---------------------------------------------------------------------------
# POST /external-contact 事件接收（先落表再回 success）
# ---------------------------------------------------------------------------
@router.post("/external-contact", response_class=PlainTextResponse,
             summary="事件接收（验签解密 → 落表 → success；5s 超时约束内应答）")
async def receive_callback(
    request: Request,
    msg_signature: str = Query(..., description="签名"),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    db: Session = Depends(get_db),
) -> PlainTextResponse:
    """企微 5s 超时约束：本端点只做验签/解密/落表，重逻辑在消费器。

    - 验签/解密失败 → "fail"（不落表，企微将重试）；
    - dedup 唯一冲突（重复投递）→ 静默 success（落表幂等）；
    - 事件报文无 unionid（企微回调口径），raw_body 明文落库（设计 §3.3）。
    """
    body = await request.body()
    try:
        crypto = _build_crypto(db)
        encrypt = _extract_encrypt_field(body)
        if not crypto.verify(msg_signature, timestamp, nonce, encrypt):
            logger.warning("事件回调验签失败 ip=%s（不落表）", _client_ip(request))
            return PlainTextResponse(_ACK_FAIL, status_code=400)
        plain_xml = crypto.decrypt(encrypt)
        fields = parse_event_xml(plain_xml)
        event, created = record_event(db, source="callback_url", fields=fields,
                                      raw_body=plain_xml)
        db.commit()
        if created:
            logger.info("事件已落表 id=%s type=%s ip=%s", event.id, event.event_type,
                        _client_ip(request))
        # 重复投递（dedup 冲突）：静默 success（幂等）
        return PlainTextResponse(_ACK_SUCCESS)
    except HTTPException:
        # 503（未配置凭据）等：原样透传，不落表
        raise
    except CallbackCryptoError as exc:
        logger.warning("事件回调解密失败 ip=%s（不落表）：%s", _client_ip(request), exc)
        return PlainTextResponse(_ACK_FAIL, status_code=400)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.exception("事件落表异常 ip=%s", _client_ip(request))
        return PlainTextResponse(_ACK_FAIL, status_code=500)


# ---------------------------------------------------------------------------
# GET /wecom-events 事件分页查询（admin）
# ---------------------------------------------------------------------------
@events_router.get("/", response_model=schemas.EventListResponse,
                   summary="事件分页查询（status/event_type 筛选，admin）")
def list_events(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: Optional[str] = Query(default=None, description="pending/processed/failed/skipped"),
    event_type: Optional[str] = Query(default=None, description="change_type 筛选"),
    login: LoginUser = Depends(require_perm(PERM_DBCONFIG_READ)),
    db: Session = Depends(get_db),
) -> schemas.EventListResponse:
    stmt = select(WeComEvent)
    if status:
        stmt = stmt.where(WeComEvent.status == status)
    if event_type:
        stmt = stmt.where(WeComEvent.event_type == event_type)
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(
            stmt.order_by(WeComEvent.id.desc())
            .offset((page - 1) * page_size).limit(page_size)
        ).scalars().all()
    )
    return schemas.EventListResponse(
        total=total, page=page, page_size=page_size,
        items=[schemas.EventItem.model_validate(r) for r in rows],
    )


# ---------------------------------------------------------------------------
# POST /wecom-events/{id}/replay 失败事件重放（admin + 审计 + 自动触发消费）
# ---------------------------------------------------------------------------
@events_router.post("/{event_id}/replay", response_model=schemas.EventReplayResponse,
                    summary="重放失败事件（failed/skipped → pending，admin，审计）")
async def replay_event(
    event_id: int,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_DBCONFIG_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.EventReplayResponse:
    """failed/skipped → pending（幂等由消费侧 upsert/软删口径保证，与 dedup_key 无关）；
    自动触发 event_consume 消费任务（执行中则由当前轮次拾取）。"""
    event = db.get(WeComEvent, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail=f"事件 #{event_id} 不存在")
    if event.status not in ("failed", "skipped"):
        raise HTTPException(
            status_code=409,
            detail=f"事件 #{event_id} 当前状态 {event.status} 不可重放（仅 failed/skipped）",
        )
    event.status = "pending"
    event.error_msg = None
    event.updater = login.username
    event.update_time = datetime.now()
    db.add(event)
    db.add(WeComConfigAudit(
        action="event_replay",
        secret_type="db",
        operator=login.username[:64],
        client_ip=_client_ip(request),
        result="success",
        remark=f"重放事件 #{event_id}（{event.event_type}）置回 pending",
    ))
    db.commit()

    # 自动触发消费任务（互斥/未配置 secret 时收敛为 CONFIG 任务失败，不影响重放标记）
    consume_task_id: Optional[int] = None
    message = f"事件 #{event_id} 已置回 pending"
    try:
        if sync_runner.has_running_task("event_consume"):
            message += "（消费任务执行中，将由当前消费轮次拾取）"
        else:
            consume_task_id = sync_runner.trigger("event_consume", trigger_type="manual",
                                                  operator=login.username)
            message += f"，消费任务 #{consume_task_id} 已启动"
    except Exception as exc:  # noqa: BLE001
        logger.warning("重放后自动触发消费失败 event=%s：%s", event_id, exc)
        message += "（自动触发消费失败，可手动执行事件消费任务）"
    return schemas.EventReplayResponse(
        id=event_id, status="pending", consume_task_id=consume_task_id, message=message,
    )
