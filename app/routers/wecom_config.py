# -*- coding: utf-8 -*-
"""企微接入配置 API 路由（前缀 /api/v1/wecom/config）。

| 接口 | 方法 | 说明 |
|---|---|---|
| / | GET | 当前启用配置（secret 脱敏 ****尾4位）+ 最近轮换记录 |
| / | POST | 保存/更新配置（明文 secret 服务端信封加密落库） |
| /test-connection | POST | 调企微 gettoken 分别验证两套 secret |
| /rotate | POST | 密钥轮换：新记录启用、旧记录 status=0 灰度保留、写审计 |
| /history | GET | 轮换与变更审计分页列表 |

安全要求：
- 所有写操作（save/rotate/test）记审计；操作人取当前登录用户（W2 鉴权注入）
- secret 明文只在请求处理瞬间存在于内存；日志一律脱敏（本模块不打印任何 secret）
- 响应永不返回明文 secret
- W2：全路由经 require_perm 鉴权（企微接入配置仅 admin，PRD §2.2 矩阵）
"""
import logging
from datetime import datetime
from typing import Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.crypto import DecryptError, EnvelopeCipher, safe_decrypt
from app.audit import log_access
from app.db import get_db
from app.models import WeComAccessConfig, WeComConfigAudit
from app import schemas
from app.rbac import PERM_CONFIG_READ, PERM_CONFIG_WRITE, LoginUser, require_perm
from wecom_client import token_store
from wecom_client.token import fetch_token

logger = logging.getLogger("wecom.config")

router = APIRouter(prefix="/api/v1/wecom/config", tags=["企微接入配置"])

# 进程级加解密器实例（KEK 在 app 启动期已校验）
_cipher = EnvelopeCipher()


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _client_ip(request: Request) -> str:
    """取客户端 IP（经 Nginx 反代时优先 X-Forwarded-For 首段）。"""
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _write_audit(
    db: Session,
    *,
    action: str,
    secret_type: str,
    client_ip: str,
    result: str,
    operator: str,
    remark: Optional[str] = None,
    old_config_id: Optional[int] = None,
    new_config_id: Optional[int] = None,
) -> None:
    """写审计记录。remark 由调用方保证脱敏（不含 secret 任何明文/密文）。"""
    audit = WeComConfigAudit(
        action=action,
        secret_type=secret_type,
        operator=operator[:64],
        client_ip=client_ip,
        result=result,
        remark=remark,
        old_config_id=old_config_id,
        new_config_id=new_config_id,
    )
    db.add(audit)


def _get_active_config(db: Session) -> Optional[WeComAccessConfig]:
    """取当前唯一启用中的配置（status=1）。"""
    stmt = (
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    )
    return db.execute(stmt).scalar_one_or_none()


def _decrypt_field(payload: Optional[str], field_name: str) -> Optional[str]:
    """解密 secret 密文元组；失败抛 500（不泄露密文内容）。"""
    if payload is None:
        return None
    try:
        return safe_decrypt(_cipher, payload)
    except DecryptError as exc:
        # 日志只含字段名与异常类型，绝不含密文
        logger.error("secret 解密失败: field=%s err=%s", field_name, exc)
        raise HTTPException(status_code=500, detail=f"{field_name} 解密失败，请检查 SCRM_KEK 配置") from exc


def _to_config_response(cfg: WeComAccessConfig) -> schemas.ConfigResponse:
    """ORM -> 脱敏响应模型（解密仅用于取尾4位，不回传明文）。

    contact_secret_masked：通讯录同步 Secret（列名历史遗留）
    app_secret_masked：自建应用 Secret
    """
    app_plain = _decrypt_field(cfg.app_secret_enc, "app_secret") if cfg.app_secret_enc else None
    directory_plain = (
        _decrypt_field(cfg.contact_secret_enc, "directory_secret") if cfg.contact_secret_enc else None
    )
    # 若两列密文相同（早期镜像写入），通讯录 masked 仍回显，前端提示「可与自建应用相同」
    callback_token_plain = None
    callback_aes_plain = None
    try:
        callback_token_plain = (_decrypt_field(cfg.callback_token_enc, "callback_token")
                                if cfg.callback_token_enc else None)
        callback_aes_plain = (_decrypt_field(cfg.callback_aes_key_enc, "callback_aes_key")
                              if cfg.callback_aes_key_enc else None)
    except HTTPException:
        logger.warning("回调凭据解密失败 config_id=%s（masked 置 None）", cfg.id)
    return schemas.ConfigResponse(
        id=cfg.id,
        config_name=cfg.config_name,
        corp_id=cfg.corp_id,
        contact_secret_masked=schemas.mask_secret(directory_plain),
        app_secret_masked=schemas.mask_secret(app_plain),
        callback_token_masked=schemas.mask_secret(callback_token_plain),
        callback_aes_key_masked=schemas.mask_secret(callback_aes_plain),
        agent_id=cfg.agent_id,
        status=cfg.status,
        remark=cfg.remark,
        update_time=cfg.update_time or cfg.create_time,
    )


def _resolve_secrets(
    db: Session, req: schemas.TestConnectionRequest
) -> Tuple[str, Optional[str], Optional[str]]:
    """解析测试用凭证：请求体优先，留空回退到当前启用配置。

    返回 (corp_id, app_secret, directory_secret)。
    - app_secret：自建应用（客户 API）必测
    - directory_secret：通讯录同步 Secret；未单独配置时与 app 相同则测一次即可
    """
    from app.wecom_creds import decrypt_api_secret, decrypt_directory_secret, has_api_secret

    corp_id = (req.corp_id or "").strip() or None
    app = req.app_secret or None
    directory = req.contact_secret or None  # 请求体字段名仍为 contact_secret（兼容）

    cfg = _get_active_config(db)
    if cfg is not None:
        if corp_id is None:
            corp_id = cfg.corp_id
        if app is None and cfg.app_secret_enc:
            app = _decrypt_field(cfg.app_secret_enc, "app_secret")
        if directory is None and cfg.contact_secret_enc:
            directory = _decrypt_field(cfg.contact_secret_enc, "directory_secret")
        # 仅配了通讯录列、未配 app：用通讯录列兜底测连
        if app is None and has_api_secret(cfg):
            app = decrypt_api_secret(cfg)

    if not corp_id:
        raise HTTPException(status_code=400, detail="缺少企业 CorpID：请先保存配置或在请求体中传入 corp_id")
    if not app and not directory:
        raise HTTPException(
            status_code=400,
            detail="缺少 Secret：请填写自建应用 Secret，或通讯录同步 Secret",
        )
    # 测连至少要有一套；directory 未单独配时用 app 兼测通讯录
    if not app:
        app = directory
    if not directory:
        directory = app
    return corp_id, app, directory


# ---------------------------------------------------------------------------
# GET / 当前启用配置（脱敏）+ 最近轮换记录
# ---------------------------------------------------------------------------
@router.get("/", response_model=schemas.ConfigDetailResponse, summary="当前启用配置（secret 脱敏）")
def get_config(
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_CONFIG_READ)),
    db: Session = Depends(get_db),
) -> schemas.ConfigDetailResponse:
    cfg = _get_active_config(db)
    config_resp = _to_config_response(cfg) if cfg else None

    rotations = db.execute(
        select(WeComConfigAudit)
        .where(WeComConfigAudit.action == "rotate")
        .order_by(WeComConfigAudit.id.desc())
        .limit(10)
    ).scalars().all()
    rotation_items = [
        schemas.RotationItem(
            id=r.id, action=r.action, secret_type=r.secret_type,
            operator=r.operator, result=r.result, remark=r.remark, create_time=r.create_time,
        )
        for r in rotations
    ]
    # V1.0 M3：接入配置查看审计（secret 已脱敏，但配置页本身属敏感页）
    log_access(request, login, "view", "wecom_config")
    return schemas.ConfigDetailResponse(config=config_resp, recent_rotations=rotation_items)


# ---------------------------------------------------------------------------
# POST / 保存/更新配置
# ---------------------------------------------------------------------------
@router.post("/", response_model=schemas.ConfigResponse, summary="保存/更新配置（服务端加密落库）")
def save_config(
    body: schemas.ConfigSaveRequest,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_CONFIG_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.ConfigResponse:
    cfg = _get_active_config(db)

    # 自建应用授权模式：首次必须 corpid + 自建应用 Secret（兼容旧客户端只传 contact_secret）
    primary_secret = body.app_secret or body.contact_secret
    if cfg is None and not primary_secret:
        raise HTTPException(status_code=400, detail="首次配置必须提供自建应用 Secret")
    if cfg is None and not body.corp_id:
        raise HTTPException(status_code=400, detail="缺少企业 CorpID")

    if cfg is None:
        # 新建：app=自建应用；contact 列=通讯录同步 Secret（未填则与 app 相同，满足 NOT NULL）
        app_plain = body.app_secret or body.contact_secret
        directory_plain = body.contact_secret or body.app_secret
        cfg = WeComAccessConfig(
            config_name=body.config_name or "主环境",
            corp_id=body.corp_id,
            contact_secret_enc=_cipher.encrypt(directory_plain),  # type: ignore[arg-type]
            app_secret_enc=_cipher.encrypt(app_plain) if app_plain else None,
            callback_token_enc=_cipher.encrypt(body.callback_token) if body.callback_token else None,
            callback_aes_key_enc=_cipher.encrypt(body.callback_aes_key) if body.callback_aes_key else None,
            agent_id=body.agent_id,
            status=1,
            remark=body.remark,
            creator=login.username,
            updater=login.username,
        )
        db.add(cfg)
        db.flush()
        _write_audit(
            db, action="save", secret_type="app", client_ip=_client_ip(request),
            operator=login.username, result="success", remark=body.remark, new_config_id=cfg.id,
        )
        db.commit()
        db.refresh(cfg)
        # 新配置 id 变化，无需失效旧缓存；保险起见清空
        token_store.invalidate_all()
        logger.info("新增企微接入配置 config_id=%s corp_id=%s operator=%s", cfg.id, cfg.corp_id, login.username)
        return _to_config_response(cfg)

    # 更新已有配置：留空的 secret 保留原密文，传入的 secret 重新加密（两列独立，不再互相覆盖）
    cfg.corp_id = body.corp_id
    if body.app_secret:
        cfg.app_secret_enc = _cipher.encrypt(body.app_secret)
    if body.contact_secret:
        # UI「通讯录同步 Secret」→ contact_secret_enc 列
        cfg.contact_secret_enc = _cipher.encrypt(body.contact_secret)
    # 回调凭据（T4 事件接收）：可选，同样「留空保留」语义
    if body.callback_token:
        cfg.callback_token_enc = _cipher.encrypt(body.callback_token)
    if body.callback_aes_key:
        cfg.callback_aes_key_enc = _cipher.encrypt(body.callback_aes_key)
    # agent_id 与 secret 同样采用「留空保留」语义：仅传入非空值时更新
    if body.agent_id:
        cfg.agent_id = body.agent_id
    if body.remark is not None:
        cfg.remark = body.remark
    cfg.updater = login.username
    cfg.update_time = datetime.now()

    _write_audit(
        db, action="save", secret_type="all", client_ip=_client_ip(request),
        operator=login.username, result="success", remark=body.remark, new_config_id=cfg.id,
    )
    db.commit()
    db.refresh(cfg)
    # secret 可能变更：主动失效 token 缓存（报告 §3.1）
    token_store.invalidate_all()
    logger.info("更新企微接入配置 config_id=%s corp_id=%s operator=%s", cfg.id, cfg.corp_id, login.username)
    return _to_config_response(cfg)


# ---------------------------------------------------------------------------
# POST /test-connection 测试连通（真实调企微 gettoken）
# ---------------------------------------------------------------------------
@router.post("/test-connection", response_model=schemas.TestConnectionResponse, summary="测试企微连通性（gettoken 实测）")
async def test_connection(
    body: schemas.TestConnectionRequest,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_CONFIG_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.TestConnectionResponse:
    corp_id, app_secret, directory_secret = _resolve_secrets(db, body)
    items: list[schemas.ConnectionItem] = []

    r1 = await fetch_token(corp_id, app_secret)
    items.append(schemas.ConnectionItem(
        name="自建应用 Secret", secret_type="app", success=r1.success,
        errcode=r1.errcode, errmsg=r1.errmsg, error_type=r1.error_type,
        elapsed_ms=r1.elapsed_ms, skipped=False,
    ))

    # 通讯录同步 Secret 与自建应用不同时再测一次（相同则跳过，避免重复 gettoken）
    if directory_secret and directory_secret != app_secret:
        r2 = await fetch_token(corp_id, directory_secret)
        items.append(schemas.ConnectionItem(
            name="通讯录同步 Secret", secret_type="contact", success=r2.success,
            errcode=r2.errcode, errmsg=r2.errmsg, error_type=r2.error_type,
            elapsed_ms=r2.elapsed_ms, skipped=False,
        ))
    else:
        items.append(schemas.ConnectionItem(
            name="通讯录同步 Secret", secret_type="contact", success=r1.success,
            errcode=r1.errcode, errmsg="与自建应用 Secret 相同，复用测连结果",
            error_type=r1.error_type, elapsed_ms=0, skipped=True,
        ))

    total_ms = sum(i.elapsed_ms for i in items)
    all_ok = all(i.success for i in items if not i.skipped)
    _write_audit(
        db, action="test", secret_type="all", client_ip=_client_ip(request),
        operator=login.username,
        result="success" if all_ok else "failed",
        remark=f"app={'通过' if r1.success else '失败(errcode=' + str(r1.errcode) + ')'}",
    )
    db.commit()
    return schemas.TestConnectionResponse(corp_id=corp_id, items=items, total_elapsed_ms=total_ms)


# ---------------------------------------------------------------------------
# POST /rotate 密钥轮换
# ---------------------------------------------------------------------------
@router.post("/rotate", response_model=schemas.RotateResponse, summary="密钥轮换（新记录启用，旧记录灰度保留）")
def rotate_secret(
    body: schemas.RotateRequest,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_CONFIG_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.RotateResponse:
    cfg = _get_active_config(db)
    if cfg is None:
        raise HTTPException(status_code=400, detail="当前无启用中的配置，请先保存配置再执行轮换")

    old_id = cfg.id
    base_name = cfg.config_name

    # 1) 旧记录灰度停用（config_name 加时间戳避免与唯一索引冲突，记录保留可回溯）
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    cfg.status = 0
    cfg.config_name = f"{base_name}#r{old_id}@{ts}"
    cfg.updater = login.username

    # 2) 新建启用记录：
    #    - 轮换项用新 secret 全新加密（独立随机 DEK）
    #    - 未轮换项沿用原密文元组（旧记录灰度期同时保留，回滚时可用）
    #    密文元组含随机 nonce/DEK，两行并存互不影响（同一 KEK 均可解）。
    # app=自建应用；contact=通讯录同步 Secret（两列独立轮换）
    if body.secret_type == "app":
        new_app_enc = _cipher.encrypt(body.new_secret)
        new_contact_enc = cfg.contact_secret_enc
    else:
        new_contact_enc = _cipher.encrypt(body.new_secret)
        new_app_enc = cfg.app_secret_enc

    new_cfg = WeComAccessConfig(
        config_name=base_name,
        corp_id=cfg.corp_id,
        contact_secret_enc=new_contact_enc,
        app_secret_enc=new_app_enc,
        agent_id=cfg.agent_id,
        status=1,
        remark=body.remark if body.remark is not None else cfg.remark,
        creator=login.username,
        updater=login.username,
    )
    db.add(new_cfg)
    db.flush()

    # 3) 审计：轮换动作 + 旧记录停用，两条
    _write_audit(
        db, action="rotate", secret_type=body.secret_type, client_ip=_client_ip(request),
        operator=login.username, result="success", remark=body.remark,
        old_config_id=old_id, new_config_id=new_cfg.id,
    )
    _write_audit(
        db, action="disable", secret_type=body.secret_type, client_ip=_client_ip(request),
        operator=login.username, result="success", remark=f"旧配置 #{old_id} 灰度停用（保留可回溯）",
        old_config_id=old_id, new_config_id=new_cfg.id,
    )
    db.commit()
    db.refresh(new_cfg)

    # 4) secret 变更：主动失效对应 scope 的 token 缓存
    token_store.invalidate_all()
    logger.info(
        "密钥轮换完成 type=%s old_config_id=%s new_config_id=%s（日志不含任何 secret）",
        body.secret_type, old_id, new_cfg.id,
    )
    return schemas.RotateResponse(config=_to_config_response(new_cfg), old_config_id=old_id)


# ---------------------------------------------------------------------------
# GET /history 审计分页列表
# ---------------------------------------------------------------------------
@router.get("/history", response_model=schemas.HistoryResponse, summary="轮换与变更审计记录分页列表")
def get_history(
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=10, ge=1, le=100, description="每页条数"),
    action: Optional[str] = Query(default=None, description="动作类型过滤: save/rotate/disable/test"),
    login: LoginUser = Depends(require_perm(PERM_CONFIG_READ)),
    db: Session = Depends(get_db),
) -> schemas.HistoryResponse:
    stmt = select(WeComConfigAudit)
    if action:
        stmt = stmt.where(WeComConfigAudit.action == action)
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(
            stmt.order_by(WeComConfigAudit.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        .scalars()
        .all()
    )
    items = [schemas.AuditItem.model_validate(r) for r in rows]
    return schemas.HistoryResponse(total=total, page=page, page_size=page_size, items=items)
