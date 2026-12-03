# -*- coding: utf-8 -*-
"""数据库连接配置 API 路由（前缀 /api/v1/system/db-config，W10）。

| 接口 | 方法 | 说明 |
|---|---|---|
| / | GET | 配置列表（密码 ****；含当前生效来源标注 env=引导连接/table=库内启用配置） |
| / | POST | 新建/更新配置（保存时自动测试连接，结果落库） |
| /{id}/test-connection | POST | 连接测试（SELECT 1 + 版本查询；独立临时 engine，不动主 engine） |
| /{id}/activate | POST | 启用（原启用项自动停用；响应 effective_after_restart:true） |
| /{id}/disable | POST | 停用（停用后重启回退 SQLite 兜底） |

安全要求：
- 全端点仅 admin（system:dbconfig:*），写操作记 wecom_config_audit 审计
- 密码明文只在请求处理瞬间存在于内存；密文元组落库，响应只给 ****；日志零明文
- 热切换 v1 = 保存 + 重启生效（进程内不 dispose/rebuild 主 engine）
"""
import logging
import time
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app import schemas
from app.crypto import DecryptError, EnvelopeCipher, safe_decrypt
from app.db import DB_SOURCE, DB_SOURCE_TABLE, build_engine_from_config, get_db
from app.models import WeComConfigAudit, WeComDbConfig
from app.rbac import PERM_DBCONFIG_READ, PERM_DBCONFIG_WRITE, LoginUser, require_perm

logger = logging.getLogger("wecom.dbconfig")

router = APIRouter(prefix="/api/v1/system/db-config", tags=["数据库连接配置"])

# 进程级加解密器实例（KEK 在 app 启动期已校验）
_cipher = EnvelopeCipher()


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
    client_ip: str,
    result: str,
    operator: str,
    remark: Optional[str] = None,
    config_id: Optional[int] = None,
) -> None:
    """写审计记录（复用 wecom_config_audit 体系，secret_type 固定 db）。
    remark 由调用方保证脱敏（不含密码任何明文/密文）。
    """
    db.add(WeComConfigAudit(
        action=action,
        secret_type="db",
        operator=operator[:64],
        client_ip=client_ip,
        result=result,
        remark=remark,
        new_config_id=config_id,
    ))


def _get_config(db: Session, config_id: int) -> WeComDbConfig:
    """按 id 取配置（未删除）；不存在 → 404 常量消息（防探测口径）。"""
    cfg = db.get(WeComDbConfig, config_id)
    if cfg is None or cfg.deleted == 1:
        raise HTTPException(status_code=404, detail="配置不存在")
    return cfg


def _decrypt_password(cfg: WeComDbConfig) -> str:
    """解密密码密文；失败抛 500（不泄露密文内容）。"""
    if not cfg.password_enc:
        return ""
    try:
        return safe_decrypt(_cipher, cfg.password_enc)
    except DecryptError as exc:
        logger.error("DB 配置密码解密失败: config_id=%s err=%s", cfg.id, exc)
        raise HTTPException(status_code=500, detail="密码解密失败，请检查 SCRM_KEK 配置") from exc


def _to_item(cfg: WeComDbConfig) -> schemas.DbConfigItem:
    """ORM -> 脱敏响应（密码恒定 **** 占位，绝不回明文/密文）。"""
    return schemas.DbConfigItem(
        id=cfg.id,
        config_name=cfg.config_name,
        db_type=cfg.db_type,
        host=cfg.host,
        port=cfg.port,
        database_name=cfg.database_name,
        username=cfg.username,
        password_masked="****" if cfg.password_enc else "",
        pool_size=cfg.pool_size,
        status=cfg.status,
        last_test_ok=cfg.last_test_ok,
        last_test_time=cfg.last_test_time,
        last_test_msg=cfg.last_test_msg,
        remark=cfg.remark,
        update_time=cfg.update_time or cfg.create_time,
    )


def _run_connection_test(cfg: WeComDbConfig, password_plain: Optional[str] = None) -> schemas.DbTestConnectionResponse:
    """独立临时 engine 执行 SELECT 1 + VERSION()，用完即 dispose，不动主 engine。

    password_plain 仅在「保存时自动测试」场景传入（新密码尚未落库）；
    其余场景从库内密文解密。异常信息脱敏（不携带连接串/密码）。
    """
    started = time.monotonic()
    engine = None
    try:
        if password_plain is not None:
            # 用轻量视图传入新密码明文（build_engine_from_config 需密文，这里直接拼 URL）
            from urllib.parse import quote_plus

            # MySQL-only（2026-11-27）：仅支持 mysql 配置拼装
            url = (
                f"mysql+pymysql://{quote_plus(cfg.username or '')}:"
                f"{quote_plus(password_plain)}@{cfg.host or '127.0.0.1'}:"
                f"{int(cfg.port or 3306)}/{cfg.database_name}?charset=utf8mb4"
            )
            from app.db import _create_engine_for_url

            engine = _create_engine_for_url(url, pool_size=1)
        else:
            _decrypt_password(cfg)  # 提前校验可解密（失败抛 500）
            engine = build_engine_from_config(cfg)
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            version: Optional[str] = None
            if cfg.db_type == "mysql":
                version = conn.execute(text("SELECT VERSION()")).scalar()
        elapsed = int((time.monotonic() - started) * 1000)
        return schemas.DbTestConnectionResponse(
            success=True, elapsed_ms=elapsed, server_version=version,
            message=f"连接成功（{cfg.db_type}）",
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        elapsed = int((time.monotonic() - started) * 1000)
        # 脱敏：只回异常类型与截断消息（驱动错误消息可能含 host，不含密码；保守截断）
        msg = str(exc)
        if password_plain:
            msg = msg.replace(password_plain, "****")
        logger.warning("DB 连接测试失败: config=%s err_type=%s", cfg.config_name, type(exc).__name__)
        return schemas.DbTestConnectionResponse(
            success=False, elapsed_ms=elapsed, message=f"{type(exc).__name__}: {msg[:180]}",
        )
    finally:
        if engine is not None:
            engine.dispose()


# ---------------------------------------------------------------------------
# GET / 配置列表 + 生效来源标注
# ---------------------------------------------------------------------------
@router.get("/", response_model=schemas.DbConfigListResponse, summary="数据库连接配置列表")
def list_configs(
    login: LoginUser = Depends(require_perm(PERM_DBCONFIG_READ)),
    db: Session = Depends(get_db),
) -> schemas.DbConfigListResponse:
    rows = db.execute(
        select(WeComDbConfig).where(WeComDbConfig.deleted == 0)
        .order_by(WeComDbConfig.id.desc())
    ).scalars().all()
    active_id: Optional[int] = None
    if DB_SOURCE == DB_SOURCE_TABLE:
        for r in rows:
            if r.status == 1:
                active_id = r.id
                break
    return schemas.DbConfigListResponse(
        items=[_to_item(r) for r in rows],
        active_source=DB_SOURCE,
        active_config_id=active_id,
    )


# ---------------------------------------------------------------------------
# POST / 新建/更新配置（保存时自动测试连接，结果落库）
# ---------------------------------------------------------------------------
@router.post("/", response_model=schemas.DbConfigItem, summary="保存数据库连接配置（自动测试连接）")
def save_config(
    body: schemas.DbConfigSaveRequest,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_DBCONFIG_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.DbConfigItem:
    if body.db_type == "mysql":
        if not body.host or not body.username:
            raise HTTPException(status_code=400, detail="MySQL 配置必须提供 host 与 username")
        if body.id is None and not body.password:
            raise HTTPException(status_code=400, detail="首次保存 MySQL 配置必须提供密码")

    is_new = body.id is None
    # 配置名称唯一约束冲突预检（新建与更新统一；排除自身）
    dup_stmt = select(WeComDbConfig).where(
        WeComDbConfig.config_name == body.config_name,
        WeComDbConfig.deleted == 0,
    )
    if not is_new:
        dup_stmt = dup_stmt.where(WeComDbConfig.id != body.id)
    if db.execute(dup_stmt).scalar_one_or_none() is not None:
        raise HTTPException(status_code=400, detail="配置名称已存在")

    if is_new:
        cfg = WeComDbConfig(
            config_name=body.config_name,
            db_type=body.db_type,
            creator=login.username,
            updater=login.username,
        )
        db.add(cfg)
    else:
        cfg = _get_config(db, body.id)  # type: ignore[arg-type]
        cfg.config_name = body.config_name
        cfg.db_type = body.db_type

    cfg.host = body.host if body.db_type == "mysql" else None
    cfg.port = body.port if body.db_type == "mysql" else None
    cfg.database_name = body.database_name
    cfg.username = body.username if body.db_type == "mysql" else None
    cfg.pool_size = body.pool_size
    if body.remark is not None:
        cfg.remark = body.remark
    cfg.updater = login.username
    cfg.update_time = datetime.now()
    new_password = bool(body.password)
    if body.password:
        cfg.password_enc = _cipher.encrypt(body.password)

    db.flush()

    # 保存时自动测试连接（新密码用明文直测，未改密码用库内密文解密）
    test_result = _run_connection_test(cfg, password_plain=body.password if new_password else None)
    cfg.last_test_ok = 1 if test_result.success else 0
    cfg.last_test_time = datetime.now()
    cfg.last_test_msg = (test_result.message or "")[:255]

    _write_audit(
        db, action="dbconfig_save", client_ip=_client_ip(request),
        operator=login.username,
        result="success" if test_result.success else "failed",
        remark=f"{'新建' if is_new else '更新'}配置 {cfg.config_name}（{cfg.db_type}），"
               f"自动测连{'通过' if test_result.success else '失败'}",
        config_id=cfg.id,
    )
    db.commit()
    db.refresh(cfg)
    logger.info("保存 DB 配置 config_id=%s type=%s operator=%s（日志不含密码）",
                cfg.id, cfg.db_type, login.username)
    return _to_item(cfg)


# ---------------------------------------------------------------------------
# POST /{id}/test-connection 连接测试
# ---------------------------------------------------------------------------
@router.post("/{config_id}/test-connection", response_model=schemas.DbTestConnectionResponse,
             summary="测试数据库连接（独立临时 engine）")
def test_connection(
    config_id: int,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_DBCONFIG_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.DbTestConnectionResponse:
    cfg = _get_config(db, config_id)
    result = _run_connection_test(cfg)
    cfg.last_test_ok = 1 if result.success else 0
    cfg.last_test_time = datetime.now()
    cfg.last_test_msg = (result.message or "")[:255]
    _write_audit(
        db, action="dbconfig_test", client_ip=_client_ip(request),
        operator=login.username,
        result="success" if result.success else "failed",
        remark=f"测试连接 {cfg.config_name}：{'通过' if result.success else '失败'}",
        config_id=cfg.id,
    )
    db.commit()
    return result


# ---------------------------------------------------------------------------
# POST /{id}/activate 启用（全局唯一启用；重启生效）
# ---------------------------------------------------------------------------
@router.post("/{config_id}/activate", response_model=schemas.DbConfigActivateResponse,
             summary="启用配置（重启生效）")
def activate_config(
    config_id: int,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_DBCONFIG_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.DbConfigActivateResponse:
    cfg = _get_config(db, config_id)
    # 启用前强制测连：避免启用一个不可用配置导致重启后连不上
    test_result = _run_connection_test(cfg)
    cfg.last_test_ok = 1 if test_result.success else 0
    cfg.last_test_time = datetime.now()
    cfg.last_test_msg = (test_result.message or "")[:255]
    if not test_result.success:
        _write_audit(
            db, action="dbconfig_activate", client_ip=_client_ip(request),
            operator=login.username, result="failed",
            remark=f"启用 {cfg.config_name} 失败：连接测试未通过",
            config_id=cfg.id,
        )
        db.commit()
        raise HTTPException(status_code=400, detail=f"连接测试未通过，不能启用：{test_result.message}")

    # 原启用项自动停用（全局唯一启用）
    others = db.execute(
        select(WeComDbConfig).where(
            WeComDbConfig.status == 1, WeComDbConfig.id != cfg.id, WeComDbConfig.deleted == 0
        )
    ).scalars().all()
    for other in others:
        other.status = 0
        other.updater = login.username
        other.update_time = datetime.now()
    cfg.status = 1
    cfg.updater = login.username
    cfg.update_time = datetime.now()

    _write_audit(
        db, action="dbconfig_activate", client_ip=_client_ip(request),
        operator=login.username, result="success",
        remark=f"启用 {cfg.config_name}（{cfg.db_type}），重启后生效",
        config_id=cfg.id,
    )
    db.commit()
    logger.info("启用 DB 配置 config_id=%s operator=%s（重启生效）", cfg.id, login.username)
    return schemas.DbConfigActivateResponse(
        id=cfg.id, status=1, effective_after_restart=True,
        message="已启用，重启服务后生效（当前进程仍使用原连接）",
    )


# ---------------------------------------------------------------------------
# POST /{id}/disable 停用（重启后回退 SQLite 兜底）
# ---------------------------------------------------------------------------
@router.post("/{config_id}/disable", response_model=schemas.DbConfigActivateResponse,
             summary="停用配置（重启后回退 SQLite 兜底）")
def disable_config(
    config_id: int,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_DBCONFIG_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.DbConfigActivateResponse:
    cfg = _get_config(db, config_id)
    cfg.status = 0
    cfg.updater = login.username
    cfg.update_time = datetime.now()
    _write_audit(
        db, action="dbconfig_disable", client_ip=_client_ip(request),
        operator=login.username, result="success",
        remark=f"停用 {cfg.config_name}，重启后回退 SQLite 兜底",
        config_id=cfg.id,
    )
    db.commit()
    logger.info("停用 DB 配置 config_id=%s operator=%s", cfg.id, login.username)
    return schemas.DbConfigActivateResponse(
        id=cfg.id, status=0, effective_after_restart=True,
        message="已停用，重启服务后回退 SQLite 兜底（当前进程仍使用原连接）",
    )
