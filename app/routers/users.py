# -*- coding: utf-8 -*-
"""用户管理 API 路由（admin 专用，前缀 /api/v1/auth/users，W3）。

| 接口 | 方法 | 说明 |
|---|---|---|
| / | GET | 用户分页列表（角色筛选 / 用户名关键字；含账号级与实际生效档位） |
| /role-options | GET | 启用中的角色选项（供角色筛选与弹窗下拉） |
| / | POST | 创建用户（用户名/密码/角色/数据范围/dept_scope/wecom_userid 关联） |
| /{user_id} | PUT | 更新（角色/数据范围/dept_scope/状态/企微绑定/备注） |
| /{user_id}/reset-password | POST | 重置密码并吊销该用户全部会话 |

安全要求：
- 权限点 system:user:read / system:user:write 仅 admin 持有（默认角色权限点，角色权限配置后以库内为准）
- 密码 PBKDF2 哈希落库，请求/响应/日志永不出现明文；422 处理器已剔除 input 回显
- 全部写操作落 system_auth_log 审计（user_create / user_update / user_reset_password）
- 末位管理员保护：不允许把唯一启用中的 admin 降权或停用（防系统失去管理入口）
- dept_scope 必须指向已存在的企微部门（wecom_department.wecom_dept_id），防脏数据
- 角色权限配置（PRD §3.9 U-05 / role_perm_design §3.4.2）：role 校验库内存在且启用
  （格式合法但不存在/已停用 → 422，文案不回显编码）；data_scope_override 为账号级数据范围，
  覆盖为 DEPT/SUB 而无部门归属时保存成功、data_scope_effective 为 SELF（运行时兜底）；
  写后调用 role_service.invalidate_rbac_cache()，目标账号下一个请求即生效
"""
import logging
from datetime import datetime
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import role_service, schemas
from app.data_scope import preview_effective_scopes
from app.db import get_db
from app.models import SystemAuthLog, SystemRole, SystemUser, WeComDepartment
from app.rbac import (
    PERM_USER_READ,
    PERM_USER_WRITE,
    LoginUser,
    require_perm,
)
from app.security import hash_password
from app.routers.auth import _revoke_user_sessions

logger = logging.getLogger("wecom.users")

router = APIRouter(prefix="/api/v1/auth/users", tags=["用户管理"])


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _effective_map(db: Session, rows: List[SystemUser]) -> Dict[int, str]:
    """批量计算实际生效档位 {user_id: 档位}（口径唯一实现在 app/data_scope.py）。"""
    return preview_effective_scopes(db, rows)


def _user_item(user: SystemUser, db: Session, effective_scope: Optional[str] = None) -> schemas.UserItem:
    """用户项：角色名称/有效档位以库内角色数据为准（role_perm_design §3.4.3）。

    effective_scope 未传时现算实际生效档位（单条写接口返回用）；列表批量算好后传入。
    """
    bundle, effective_level = role_service.resolve_login_grants(db, user)
    if effective_scope is None:
        effective_scope = _effective_map(db, [user]).get(user.id, effective_level)
    return schemas.UserItem(
        id=user.id,
        username=user.username,
        role=user.role,
        role_name=bundle.name,
        wecom_userid=user.wecom_userid,
        dept_scope=user.dept_scope,
        data_scope=effective_level,
        data_scope_override=(user.data_scope_override or "ROLE"),
        data_scope_effective=effective_scope,
        status=user.status or 0,
        remark=user.remark,
        create_time=user.create_time,
        update_time=user.update_time,
    )


def _audit(db: Session, *, operator: str, action: str, target: str,
           success: bool, remark: Optional[str] = None) -> None:
    """写用户管理审计（remark 脱敏，绝不含密码明文；commit 由调用方负责）。"""
    db.add(SystemAuthLog(
        username=operator[:64],
        action=action,
        status=1 if success else 0,
        remark=(remark or f"目标用户 {target}")[:255],
    ))


def _validate_dept_scope(db: Session, dept_scope: Optional[int]) -> Optional[int]:
    """dept_scope 必须指向已同步的部门（wecom_dept_id）；None 直接放行（清空）。"""
    if dept_scope is None:
        return None
    exists = db.execute(
        select(func.count()).select_from(WeComDepartment)
        .where(WeComDepartment.wecom_dept_id == dept_scope)
    ).scalar()
    if not exists:
        raise HTTPException(
            status_code=400,
            detail=f"部门不存在（企微部门 id {dept_scope}），请先执行通讯录同步或核对部门 id",
        )
    return dept_scope


def _guard_last_admin(db: Session, target: SystemUser, *,
                      new_role: Optional[str] = None, new_status: Optional[int] = None) -> None:
    """末位管理员保护：目标为 admin 且本次将降权/停用时，必须仍有其他启用中的 admin。"""
    if target.role != "admin":
        return
    losing = (new_role is not None and new_role != "admin") or (new_status == 0)
    if not losing:
        return
    others = db.execute(
        select(func.count()).select_from(SystemUser).where(
            SystemUser.role == "admin",
            SystemUser.status == 1,
            SystemUser.deleted == 0,
            SystemUser.id != target.id,
        )
    ).scalar()
    if not others:
        raise HTTPException(
            status_code=400,
            detail="系统至少需保留一个启用中的管理员，无法对该账号降权或停用",
        )


# ---------------------------------------------------------------------------
# GET / 用户分页列表
# ---------------------------------------------------------------------------
@router.get("", response_model=schemas.UserListResponse, summary="用户分页列表（仅 admin）")
def list_users(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    role: Optional[str] = Query(default=None, description="角色编码筛选"),
    keyword: Optional[str] = Query(default=None, max_length=64, description="用户名/备注关键字"),
    login: LoginUser = Depends(require_perm(PERM_USER_READ)),
    db: Session = Depends(get_db),
) -> schemas.UserListResponse:
    stmt = select(SystemUser).where(SystemUser.deleted == 0)
    if role:
        stmt = stmt.where(SystemUser.role == role)
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(or_(SystemUser.username.like(like), SystemUser.remark.like(like)))
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(
            stmt.order_by(SystemUser.id.desc()).offset((page - 1) * page_size).limit(page_size)
        )
        .scalars()
        .all()
    )
    effective = _effective_map(db, list(rows))
    items = [
        _user_item(user, db, effective.get(user.id, "SELF")) for user in rows
    ]
    return schemas.UserListResponse(
        total=total, page=page, page_size=page_size, items=items
    )


# ---------------------------------------------------------------------------
# GET /role-options 启用中的角色选项（必须注册在 /{user_id} 相关路由之前）
# ---------------------------------------------------------------------------
@router.get("/role-options", response_model=schemas.RoleOptionsResponse,
            summary="启用中的角色选项（供角色筛选与弹窗下拉）")
def role_options(
    login: LoginUser = Depends(require_perm(PERM_USER_READ)),
    db: Session = Depends(get_db),
) -> schemas.RoleOptionsResponse:
    """仅启用且未删除的角色；只有 system:user:read 而无 system:role:read 的账号也能分配角色。

    角色表未建立（迁移未执行）时回退代码常量的内置六角色，行为与改造前一致。
    """
    rows = None
    if role_service.role_table_ready():
        try:
            rows = db.execute(
                select(SystemRole)
                .where(SystemRole.status == 1, SystemRole.deleted == 0)
                .order_by(SystemRole.builtin.desc(), SystemRole.id.asc())
            ).scalars().all()
        except SQLAlchemyError:  # noqa: BLE001  表在运行中被删除：回退内置角色
            db.rollback()
            rows = None
    if rows is None:
        from app.rbac import DATA_SCOPES, ROLE_NAMES

        rows = [
            schemas.RoleOption(code=code, name=ROLE_NAMES[code], data_scope=DATA_SCOPES[code])
            for code in role_service.BUILTIN_ROLE_CODES
        ]
    else:
        rows = [
            schemas.RoleOption(code=r.code, name=r.name, data_scope=r.data_scope or "SELF")
            for r in rows
        ]
    return schemas.RoleOptionsResponse(items=rows)


# ---------------------------------------------------------------------------
# POST / 创建用户
# ---------------------------------------------------------------------------
@router.post("", response_model=schemas.UserItem, summary="创建用户（仅 admin）")
def create_user(
    body: schemas.UserCreateRequest,
    login: LoginUser = Depends(require_perm(PERM_USER_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.UserItem:
    username = body.username.strip()
    if not username:
        raise HTTPException(status_code=422, detail="用户名不能为空")
    exists = db.execute(
        select(func.count()).select_from(SystemUser)
        .where(SystemUser.username == username, SystemUser.deleted == 0)
    ).scalar()
    if exists:
        raise HTTPException(status_code=409, detail=f"用户名 {username} 已存在")
    # 角色：格式已由 pydantic 校验，此处校验库内存在且启用（文案不回显编码）
    role_error = role_service.role_is_assignable(db, body.role)
    if role_error:
        raise HTTPException(status_code=422, detail=role_error)
    _validate_dept_scope(db, body.dept_scope)

    user = SystemUser(
        username=username,
        password_hash=hash_password(body.password),
        role=body.role,
        data_scope_override=body.data_scope_override or "ROLE",
        wecom_userid=(body.wecom_userid or None),
        dept_scope=body.dept_scope,
        status=1,
        remark=body.remark,
        creator=login.username,
        updater=login.username,
    )
    db.add(user)
    _audit(db, operator=login.username, action="user_create", target=username,
           success=True,
           remark=f"创建用户 {username}（角色 {body.role}，数据范围 {body.data_scope_override or 'ROLE'}）")
    db.commit()
    db.refresh(user)
    # 授权相关字段写入：提交后失效角色/可见域缓存
    role_service.invalidate_rbac_cache()
    logger.info("用户已创建 username=%s role=%s operator=%s", username, body.role, login.username)
    return _user_item(user, db)


# ---------------------------------------------------------------------------
# PUT /{user_id} 更新用户
# ---------------------------------------------------------------------------
@router.put("/{user_id}", response_model=schemas.UserItem, summary="更新用户（仅 admin）")
def update_user(
    user_id: int,
    body: schemas.UserUpdateRequest,
    login: LoginUser = Depends(require_perm(PERM_USER_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.UserItem:
    user = db.get(SystemUser, user_id)
    if user is None or user.deleted == 1:
        raise HTTPException(status_code=404, detail=f"用户 #{user_id} 不存在")

    # model_fields_set：区分「未提供=不改」与「显式 null=清空」
    provided = body.model_fields_set
    changes: list = []

    # 数据范围变更前的原有效档位（角色与账号级档位都可能在本次请求中变化，先取快照）
    old_override = user.data_scope_override or "ROLE"
    old_level = role_service.resolve_login_grants(db, user)[1]

    if "role" in provided and body.role is not None and body.role != user.role:
        role_error = role_service.role_is_assignable(db, body.role)
        if role_error:
            raise HTTPException(status_code=422, detail=role_error)
        _guard_last_admin(db, user, new_role=body.role)
        user.role = body.role
        changes.append(f"角色→{body.role}")
    if "data_scope_override" in provided:
        new_override = body.data_scope_override or "ROLE"
        if new_override != old_override:
            user.data_scope_override = new_override
            changes.append(f"数据范围 {old_override}→{new_override}")
    if "status" in provided and body.status is not None and body.status != user.status:
        _guard_last_admin(db, user, new_status=body.status)
        user.status = body.status
        changes.append(f"状态→{'启用' if body.status == 1 else '停用'}")
    if "wecom_userid" in provided:
        new_uid = (body.wecom_userid or None)
        if new_uid != user.wecom_userid:
            user.wecom_userid = new_uid
            changes.append(f"企微绑定→{new_uid or '清空'}")
    if "dept_scope" in provided:
        new_scope = _validate_dept_scope(db, body.dept_scope)
        if new_scope != user.dept_scope:
            user.dept_scope = new_scope
            changes.append(f"部门根→{new_scope if new_scope is not None else '清空'}")
    if "remark" in provided and body.remark != user.remark:
        user.remark = body.remark
        changes.append("备注")

    # 数据范围变化：审计补「原有效档位→新有效档位」（role_perm_design §3.4.2 / §7.6）
    if user.data_scope_override != old_override:
        new_level = role_service.resolve_login_grants(db, user)[1]
        changes = [
            (f"数据范围 {old_override}→{user.data_scope_override}，"
             f"原有效 {old_level}→新有效 {new_level}")
            if c.startswith("数据范围 ") else c
            for c in changes
        ]
    else:
        # 账号级档位未变但角色/部门归属可能变化：有效档位随之变化时补记一笔便于追溯
        new_level = role_service.resolve_login_grants(db, user)[1]
        if new_level != old_level:
            changes.append(f"有效档位 {old_level}→{new_level}")

    if not changes:
        return _user_item(user, db)

    user.updater = login.username
    user.update_time = datetime.now()
    db.add(user)
    _audit(db, operator=login.username, action="user_update", target=user.username,
           success=True, remark=f"更新用户 {user.username}（{'; '.join(changes)}）")
    db.commit()
    db.refresh(user)
    # 授权相关字段写入：提交后失效角色/可见域缓存（目标账号下一个请求即生效）
    role_service.invalidate_rbac_cache()
    logger.info("用户已更新 username=%s changes=%s operator=%s",
                user.username, changes, login.username)
    return _user_item(user, db)


# ---------------------------------------------------------------------------
# POST /{user_id}/reset-password 重置密码
# ---------------------------------------------------------------------------
@router.post(
    "/{user_id}/reset-password",
    response_model=schemas.MessageResponse,
    summary="重置用户密码（吊销其全部会话）",
)
def reset_user_password(
    user_id: int,
    body: schemas.UserResetPasswordRequest,
    login: LoginUser = Depends(require_perm(PERM_USER_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.MessageResponse:
    user = db.get(SystemUser, user_id)
    if user is None or user.deleted == 1:
        raise HTTPException(status_code=404, detail=f"用户 #{user_id} 不存在")

    user.password_hash = hash_password(body.new_password)
    user.failed_login_count = 0
    user.locked_until = None
    user.updater = login.username
    user.update_time = datetime.now()
    db.add(user)
    revoked = _revoke_user_sessions(db, user.id)
    _audit(db, operator=login.username, action="user_reset_password", target=user.username,
           success=True, remark=f"重置用户 {user.username} 密码并吊销 {revoked} 个会话")
    db.commit()
    logger.info("用户密码已重置 username=%s revoked_sessions=%s operator=%s",
                user.username, revoked, login.username)
    return schemas.MessageResponse(
        message=f"用户 {user.username} 密码已重置，其全部会话（{revoked} 个）已吊销"
    )
