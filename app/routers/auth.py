# -*- coding: utf-8 -*-
"""登录鉴权 API 路由（前缀 /api/v1/auth）。

| 接口 | 方法 | 说明 |
|---|---|---|
| /login | POST | 用户名+密码 → 不透明 token + 用户信息 + 权限点 |
| /logout | POST | 吊销当前会话（立即失效） |
| /me | GET | 当前用户信息 + 角色 + 权限点（会话校验） |
| /password | PUT | 修改自己密码（旧密码校验，改后吊销全部会话） |

安全要求：
- 登录失败提示统一「用户名或密码错误」，不区分账号存在性（防枚举）
- 连续失败 5 次锁定 15 分钟（计数与锁定时间落 system_user，测试可经
  SCRM_LOGIN_LOCKOUT_SECONDS 加速）
- token / 密码明文绝不落日志；鉴权审计落 system_auth_log（login/logout/password_change）
- 首次启动自动创建 admin：密码取 SCRM_ADMIN_PASSWORD，未设置则随机生成并
  打印到启动日志一次（提示首次登录后修改）
- 角色权限配置（PRD §3.10）：login / me 的权限点、角色名称、有效档位经 app/role_service
  以库内角色数据为准；`user` 响应含 data_scope（有效配置档位）、data_scope_override（账号级）、
  data_scope_effective（兜底后的实际生效档位）
"""
import logging
import math
import os
import secrets
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import schemas
from app.db import SessionLocal, get_db
from app.models import SystemAuthLog, SystemSession, SystemUser
from app.rbac import (
    LoginUser,
    require_auth,
)
from app.security import (
    LOGIN_LOCKOUT_SECONDS,
    LOGIN_MAX_FAILURES,
    PASSWORD_MIN_LENGTH,
    PASSWORD_MAX_LENGTH,
    SESSION_TTL_SECONDS,
    hash_password,
    hash_token,
    new_session_token,
    validate_password_complexity,
    verify_password,
)

logger = logging.getLogger("wecom.auth")

router = APIRouter(prefix="/api/v1/auth", tags=["登录鉴权"])

# 统一的登录失败提示（防账号枚举）
GENERIC_LOGIN_ERROR = "用户名或密码错误"


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _client_ip(request: Request) -> str:
    """取客户端 IP（经 Nginx 反代时优先 X-Forwarded-For 首段）。"""
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()[:64]
    return request.client.host if request.client else "unknown"


def _user_agent(request: Request) -> str:
    return (request.headers.get("user-agent") or "")[:255]


def _auth_log(
    db: Session,
    *,
    username: str,
    action: str,
    success: bool,
    client_ip: Optional[str],
    user_agent: Optional[str],
    remark: Optional[str] = None,
) -> None:
    """写鉴权审计（remark 由调用方保证脱敏，绝不含密码/token）。"""
    db.add(
        SystemAuthLog(
            username=username[:64],
            action=action,
            status=1 if success else 0,
            client_ip=client_ip,
            user_agent=user_agent,
            remark=remark,
        )
    )


def _user_info(user: SystemUser, db: Session) -> schemas.UserInfo:
    """登录态用户信息：角色名称/权限点/档位以库内角色数据为准（role_perm_design §3.4.3）。

    - data_scope：有效配置档位（账号级 data_scope_override 非 ROLE 则取之，否则取角色档位）
    - data_scope_override：账号级数据范围 ROLE/SELF/DEPT/SUB/ALL
    - data_scope_effective：经「DEPT/SUB 无部门归属按 SELF 兜底」后的实际生效档位
      （未绑定成员时该账号可见域为 NONE，但此处仍显示 SELF 档）
    """
    from app import role_service  # 延迟导入，避免循环依赖
    from app.data_scope import preview_effective_scopes

    bundle, effective_level = role_service.resolve_login_grants(db, user)
    effective_scope = preview_effective_scopes(db, [user]).get(user.id, effective_level)
    return schemas.UserInfo(
        id=user.id,
        username=user.username,
        role=user.role,
        role_name=bundle.name,
        wecom_userid=user.wecom_userid,
        data_scope=effective_level,
        data_scope_override=(user.data_scope_override or "ROLE"),
        data_scope_effective=effective_scope,
    )


def _revoke_user_sessions(db: Session, user_id: int) -> int:
    """吊销指定用户的全部会话，返回吊销条数（logout 单会话 / 改密全会话）。"""
    result = db.execute(
        update(SystemSession)
        .where(SystemSession.user_id == user_id, SystemSession.revoked == 0)
        .values(revoked=1, update_time=datetime.now())
    )
    return result.rowcount or 0


# ---------------------------------------------------------------------------
# POST /login
# ---------------------------------------------------------------------------
@router.post("/login", response_model=schemas.LoginResponse, summary="登录（不透明 token）")
def login(body: schemas.LoginRequest, request: Request, db: Session = Depends(get_db)) -> schemas.LoginResponse:
    username = body.username.strip()
    ip = _client_ip(request)
    ua = _user_agent(request)
    now = datetime.now()

    user = db.execute(
        select(SystemUser).where(SystemUser.username == username, SystemUser.deleted == 0)
    ).scalar_one_or_none()

    # 统一失败口径：账号不存在 / 停用 / 密码错误均返回同一提示（防枚举）
    if user is None:
        _auth_log(db, username=username, action="login", success=False,
                  client_ip=ip, user_agent=ua, remark="账号不存在")
        db.commit()
        raise HTTPException(status_code=400, detail=GENERIC_LOGIN_ERROR)
    if user.status != 1:
        _auth_log(db, username=username, action="login", success=False,
                  client_ip=ip, user_agent=ua, remark="账号已停用")
        db.commit()
        raise HTTPException(status_code=400, detail=GENERIC_LOGIN_ERROR)

    # 锁定检查（连续失败达上限 → 锁 15 分钟，期间正确密码也拒绝）
    if user.locked_until is not None and user.locked_until > now:
        remaining = math.ceil((user.locked_until - now).total_seconds() / 60)
        _auth_log(db, username=username, action="login", success=False,
                  client_ip=ip, user_agent=ua, remark=f"锁定期间尝试登录（剩约 {remaining} 分钟）")
        db.commit()
        raise HTTPException(
            status_code=423,
            detail=f"失败次数过多，账号已锁定，请约 {max(remaining, 1)} 分钟后再试",
        )

    if not verify_password(body.password, user.password_hash):
        user.failed_login_count = (user.failed_login_count or 0) + 1
        remark = None
        if user.failed_login_count >= LOGIN_MAX_FAILURES:
            user.locked_until = now + timedelta(seconds=LOGIN_LOCKOUT_SECONDS)
            user.failed_login_count = 0
            remark = f"连续失败 {LOGIN_MAX_FAILURES} 次，锁定 {LOGIN_LOCKOUT_SECONDS // 60} 分钟"
        user.updater = username
        db.add(user)
        _auth_log(db, username=username, action="login", success=False,
                  client_ip=ip, user_agent=ua, remark=remark)
        db.commit()
        raise HTTPException(status_code=400, detail=GENERIC_LOGIN_ERROR)

    # 登录成功：清计数、签发不透明 token、会话落库（存 SHA-256 摘要）
    user.failed_login_count = 0
    user.locked_until = None
    user.updater = username
    db.add(user)

    token = new_session_token()
    session = SystemSession(
        token_hash=hash_token(token),
        user_id=user.id,
        expires_at=now + timedelta(seconds=SESSION_TTL_SECONDS),
        revoked=0,
        client_ip=ip,
        user_agent=ua,
    )
    db.add(session)
    _auth_log(db, username=username, action="login", success=True,
              client_ip=ip, user_agent=ua, remark=f"会话 #{session.id} 签发")
    db.commit()
    db.refresh(session)
    logger.info("登录成功 user=%s ip=%s（日志不含 token）", username, ip)
    # 权限点与有效档位以库内角色数据为准（停用但仍被引用的角色按空权限点处理）
    from app import role_service  # 延迟导入，避免循环依赖

    bundle, _effective_level = role_service.resolve_login_grants(db, user)
    return schemas.LoginResponse(
        token=token,
        user=_user_info(user, db),
        perms=sorted(bundle.perms if bundle.active else frozenset()),
    )


# ---------------------------------------------------------------------------
# POST /logout
# ---------------------------------------------------------------------------
@router.post("/logout", response_model=schemas.MessageResponse, summary="退出登录（吊销当前会话）")
def logout(
    login: LoginUser = Depends(require_auth), db: Session = Depends(get_db)
) -> schemas.MessageResponse:
    session = db.get(SystemSession, login.session_id)
    if session is not None and session.revoked == 0:
        session.revoked = 1
        session.update_time = datetime.now()
        db.add(session)
    _auth_log(db, username=login.username, action="logout", success=True,
              client_ip=None, user_agent=None, remark=f"会话 #{login.session_id} 吊销")
    db.commit()
    logger.info("登出 user=%s session=%s", login.username, login.session_id)
    return schemas.MessageResponse(message="已退出登录")


# ---------------------------------------------------------------------------
# GET /me
# ---------------------------------------------------------------------------
@router.get("/me", response_model=schemas.MeResponse, summary="当前登录态（用户/角色/权限点）")
def me(login: LoginUser = Depends(require_auth), db: Session = Depends(get_db)) -> schemas.MeResponse:
    user = db.get(SystemUser, login.user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
    return schemas.MeResponse(
        user=_user_info(user, db),
        perms=sorted(login.perms),
        session_expires_at=login.session_expires_at,
    )


# ---------------------------------------------------------------------------
# PUT /password
# ---------------------------------------------------------------------------
@router.put("/password", response_model=schemas.MessageResponse, summary="修改自己密码（吊销全部会话）")
def change_password(
    body: schemas.PasswordChangeRequest,
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
) -> schemas.MessageResponse:
    user = db.get(SystemUser, login.user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")

    if not verify_password(body.old_password, user.password_hash):
        _auth_log(db, username=login.username, action="password_change", success=False,
                  client_ip=None, user_agent=None, remark="旧密码校验失败")
        db.commit()
        raise HTTPException(status_code=400, detail="旧密码不正确")
    if body.new_password == body.old_password:
        raise HTTPException(status_code=400, detail="新密码不能与旧密码相同")
    if not (PASSWORD_MIN_LENGTH <= len(body.new_password) <= PASSWORD_MAX_LENGTH):
        raise HTTPException(status_code=400, detail=f"新密码长度需在 {PASSWORD_MIN_LENGTH}-{PASSWORD_MAX_LENGTH} 位之间")
    # 密码复杂度（V1.1 账号安全）：至少字母/数字/符号两类
    complexity_msg = validate_password_complexity(body.new_password)
    if complexity_msg:
        raise HTTPException(status_code=400, detail=complexity_msg)

    user.password_hash = hash_password(body.new_password)
    user.updater = login.username
    db.add(user)
    revoked = _revoke_user_sessions(db, user.id)
    _auth_log(db, username=login.username, action="password_change", success=True,
              client_ip=None, user_agent=None, remark=f"已吊销 {revoked} 个会话")
    db.commit()
    logger.info("密码已修改并吊销全部会话 user=%s revoked=%s", login.username, revoked)
    return schemas.MessageResponse(message="密码已修改，全部会话已吊销，请重新登录")


# ---------------------------------------------------------------------------
# 初始账号引导：首次启动创建 admin
# ---------------------------------------------------------------------------
def ensure_default_admin() -> None:
    """确保 admin 账号存在（幂等）。

    - 密码优先取环境变量 SCRM_ADMIN_PASSWORD
    - 未设置则随机生成并打印到启动日志一次（提示首次登录后立即修改）
    - 已存在时不做任何变更（避免重启覆盖已改密码）
    """
    with SessionLocal() as db:
        count = db.execute(
            select(func.count()).select_from(SystemUser).where(SystemUser.username == "admin")
        ).scalar()
        if count:
            return
        password = (os.getenv("SCRM_ADMIN_PASSWORD") or "").strip()
        generated = False
        if not password:
            password = secrets.token_urlsafe(12)
            generated = True
        admin = SystemUser(
            username="admin",
            password_hash=hash_password(password),
            role="admin",
            status=1,
            remark="初始管理员",
            creator="system",
            updater="system",
        )
        db.add(admin)
        db.commit()
        if generated:
            # 随机密码仅在创建这一次启动打印（要求用户立即登录修改）
            logger.warning(
                "=" * 64 + "\n初始管理员账号已创建：admin\n初始密码：%s\n"
                "（仅本次启动显示，请立即登录并在「修改密码」中更改！忘记将无法找回）\n" + "=" * 64,
                password,
            )
        else:
            logger.info("初始管理员 admin 已创建（密码来自环境变量 SCRM_ADMIN_PASSWORD）")
