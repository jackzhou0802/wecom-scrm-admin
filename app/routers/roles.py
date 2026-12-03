# -*- coding: utf-8 -*-
"""角色权限配置 API 路由（admin 专用，前缀 /api/v1/auth/roles；PRD §3.10）。

| 接口 | 方法 | 权限点 | 说明 |
|---|---|---|---|
| / | GET | system:role:read | 角色列表（内置在前按 seeding 顺序，自定义按 id 升序；不分页） |
| /perms | GET | system:role:read | 权限点目录（rbac.PERM_GROUPS，前端矩阵唯一来源） |
| /{code} | GET | system:role:read | 角色详情（含权限点列表） |
| / | POST | system:role:write | 创建自定义角色 |
| /{code} | PUT | system:role:write | 更新（名称/档位/权限点整表替换/状态/备注；字段未出现=不改） |
| /{code} | DELETE | system:role:write | 删除自定义角色（软删 + 物理删除其权限行） |

规范来源：role_perm_design_2026-11-25.md §3.4.1 / §3.4.3 防呆规则 / §7.5 错误文案 / §7.6 审计。

防呆规则（状态码与文案）：
- 删除内置角色 → 400 `内置角色不可删除`
- 删除被引用的自定义角色 → 409 `该角色仍有 N 个账号引用，无法删除，请先调整这些账号的角色`
- 停用 admin → 400 `admin 角色不可停用`
- 停用被引用的角色 → 409 `该角色仍有 N 个账号引用，无法停用，请先调整这些账号的角色`
- 保存 admin 权限时缺少管理入口权限点 → 400（ADMIN_LOCK_PERMS 四项必须保留）
- 创建时编码重复（含已软删角色的编码） → 409 `角色编码 xxx 已存在`
- 权限点编码不在 ALL_PERMS → 422 `未知权限点：xxx`
- 表未建立 → 503 `角色数据表未初始化，请先执行数据库迁移`（先重启后迁移的防御口径）

写操作全部落 system_auth_log（role_create / role_update / role_delete），与业务写入同一事务，
commit 后调用 role_service.invalidate_rbac_cache()——被改角色下账号的下一个请求即按新值判定。
"""
import logging
from datetime import datetime
from typing import FrozenSet, List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app import role_service, schemas
from app.audit import log_access
from app.db import get_db
from app.models import SystemRole, SystemRolePerm, SystemUser
from app.rbac import (
    ADMIN_LOCK_PERMS,
    ALL_PERMS,
    PERM_GROUPS,
    PERM_ROLE_READ,
    PERM_ROLE_WRITE,
    ROLE_ADMIN,
    LoginUser,
    require_perm,
)
from app.routers.users import _audit

logger = logging.getLogger("wecom.roles")

router = APIRouter(prefix="/api/v1/auth/roles", tags=["角色权限配置"])

# 审计里权限点差异最多列出的编码数，超出部分记「等 N 项」（role_perm_design §3.4.3）
PERM_DIFF_LIMIT = 8

TABLE_NOT_READY_ERROR = "角色数据表未初始化，请先执行数据库迁移"
ADMIN_LOCK_ERROR = (
    "admin 角色必须保留用户管理与角色权限配置权限"
    "（system:user:read/write、system:role:read/write），无法保存"
)


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _require_table() -> None:
    """六个端点入口统一探测：system_role 表不存在时 503，而不是 SQL 异常变 500。"""
    if not role_service.role_table_ready():
        raise HTTPException(status_code=503, detail=TABLE_NOT_READY_ERROR)


def _get_role(db: Session, code: str) -> SystemRole:
    row = db.execute(
        select(SystemRole).where(SystemRole.code == code, SystemRole.deleted == 0)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=f"角色 {code} 不存在")
    return row


def _is_builtin_admin(role: SystemRole) -> bool:
    return role.code == ROLE_ADMIN and role.builtin == 1


def _role_item(
    db: Session,
    role: SystemRole,
    user_count: Optional[int] = None,
) -> schemas.RoleDetail:
    """角色项：名称/档位/权限点以 get_role_bundle 为准（与鉴权读取同一路径）。

    如内置 admin 的权限行被直接改库清空，这里展示的权限点仍含强制并入的管理入口权限。
    """
    bundle = role_service.get_role_bundle(db, role.code)
    if user_count is None:
        user_count = role_service.count_role_users(db, role.code)
    return schemas.RoleDetail(
        code=role.code,
        name=bundle.name,
        data_scope=bundle.data_scope,
        perm_count=len(bundle.perms),
        builtin=role.builtin == 1,
        status=role.status if role.status is not None else 1,
        user_count=int(user_count or 0),
        remark=role.remark,
        update_time=role.update_time,
        perms=sorted(bundle.perms),
    )


def _user_counts(db: Session) -> dict:
    """各角色被未删除账号引用的数量 {role_code: n}。"""
    rows = db.execute(
        select(SystemUser.role, func.count())
        .where(SystemUser.deleted == 0)
        .group_by(SystemUser.role)
    ).all()
    return {code: int(n) for code, n in rows}


def _validate_perms(perms: List[str]) -> FrozenSet[str]:
    """权限点编码必须全部在 ALL_PERMS 内（去重）；否则 422。"""
    unknown = sorted({p for p in perms if p not in ALL_PERMS})
    if unknown:
        raise HTTPException(status_code=422, detail=f"未知权限点：{', '.join(unknown)}")
    return frozenset(perms)


def _load_perm_rows(db: Session, code: str) -> Set[str]:
    return set(
        db.execute(
            select(SystemRolePerm.perm).where(SystemRolePerm.role_code == code)
        ).scalars().all()
    )


def _replace_perms(db: Session, code: str, perms: FrozenSet[str]) -> None:
    """先删后插整表替换（单事务内，由调用方 commit）。"""
    db.execute(delete(SystemRolePerm).where(SystemRolePerm.role_code == code))
    for perm in sorted(perms):
        db.add(SystemRolePerm(role_code=code, perm=perm))


def _perm_diff_text(old: Set[str], new: FrozenSet[str]) -> str:
    """权限点差异：只记增删编码，最多列 8 个，超出部分记「等 N 项」。"""
    removed = sorted(old - new)
    added = sorted(new - old)
    diffs = [f"-{p}" for p in removed] + [f"+{p}" for p in added]
    shown = diffs[:PERM_DIFF_LIMIT]
    rest = len(diffs) - len(shown)
    if rest > 0:
        shown.append(f"等 {rest} 项")
    return f"权限点 {len(old)}→{len(new)}（{','.join(shown)}）" if diffs else f"权限点 {len(new)} 项（无增删）"


# ---------------------------------------------------------------------------
# GET / 角色列表
# ---------------------------------------------------------------------------
@router.get("", response_model=schemas.RoleListResponse, summary="角色列表（仅 admin）")
def list_roles(
    login: LoginUser = Depends(require_perm(PERM_ROLE_READ)),
    db: Session = Depends(get_db),
) -> schemas.RoleListResponse:
    _require_table()
    rows = db.execute(
        select(SystemRole).where(SystemRole.deleted == 0)
        .order_by(SystemRole.builtin.desc(), SystemRole.id.asc())
    ).scalars().all()
    counts = _user_counts(db)
    return schemas.RoleListResponse(
        items=[_role_item(db, r, counts.get(r.code, 0)) for r in rows]
    )


# ---------------------------------------------------------------------------
# GET /perms 权限点目录（必须注册在 /{code} 之前，避免被当成角色编码）
# ---------------------------------------------------------------------------
@router.get("/perms", response_model=schemas.PermCatalogResponse, summary="权限点目录（分组）")
def perm_catalog(
    login: LoginUser = Depends(require_perm(PERM_ROLE_READ)),
) -> schemas.PermCatalogResponse:
    _require_table()
    groups = [
        schemas.PermGroup(
            group=grp,
            perms=[schemas.PermItem(code=code, name=name) for code, name in perms],
        )
        for grp, perms in PERM_GROUPS
    ]
    return schemas.PermCatalogResponse(total=len(ALL_PERMS), groups=groups)


# ---------------------------------------------------------------------------
# GET /{code} 角色详情
# ---------------------------------------------------------------------------
@router.get("/{code}", response_model=schemas.RoleDetail, summary="角色详情（含权限点）")
def get_role(
    code: str,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_ROLE_READ)),
    db: Session = Depends(get_db),
) -> schemas.RoleDetail:
    _require_table()
    item = _role_item(db, _get_role(db, code))
    # V1.0 M3：角色权限配置查看审计（权限数据属敏感配置）
    log_access(request, login, "view", "role_detail", scope=f"code={code}")
    return item


# ---------------------------------------------------------------------------
# POST / 创建自定义角色
# ---------------------------------------------------------------------------
@router.post("", response_model=schemas.RoleDetail, summary="创建自定义角色（仅 admin）")
def create_role(
    body: schemas.RoleCreateRequest,
    login: LoginUser = Depends(require_perm(PERM_ROLE_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.RoleDetail:
    _require_table()
    perms = _validate_perms(body.perms)
    code = body.code.strip()
    # 唯一约束 uk_role_code 不区分软删：已删编码不可复用（审计日志保存的是编码字符串）
    exists = db.execute(
        select(func.count()).select_from(SystemRole).where(SystemRole.code == code)
    ).scalar()
    if exists:
        raise HTTPException(status_code=409, detail=f"角色编码 {code} 已存在")

    role = SystemRole(
        code=code,
        name=body.name,
        data_scope=body.data_scope,
        builtin=0,
        status=1,
        remark=body.remark,
        creator=login.username,
        updater=login.username,
    )
    db.add(role)
    _replace_perms(db, code, perms)
    _audit(db, operator=login.username, action="role_create", target=code,
           success=True,
           remark=f"创建角色 {code}（{role.name}，{role.data_scope}，{len(perms)} 项权限）操作人 {login.username}")
    db.commit()
    role_service.invalidate_rbac_cache()
    logger.info("角色已创建 code=%s operator=%s", code, login.username)
    return _role_item(db, role, 0)


# ---------------------------------------------------------------------------
# PUT /{code} 更新角色（名称/档位/权限点/状态/备注）
# ---------------------------------------------------------------------------
@router.put("/{code}", response_model=schemas.RoleDetail, summary="更新角色（仅 admin）")
def update_role(
    code: str,
    body: schemas.RoleUpdateRequest,
    login: LoginUser = Depends(require_perm(PERM_ROLE_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.RoleDetail:
    _require_table()
    role = _get_role(db, code)
    provided = body.model_fields_set
    changes: List[str] = []

    # 权限点：出现即整表替换（[] = 清空）
    new_perms: Optional[FrozenSet[str]] = None
    if "perms" in provided and body.perms is not None:
        new_perms = _validate_perms(body.perms)
        # 接口层自锁保护：保存 admin 权限时四个管理入口权限点必须保留
        if _is_builtin_admin(role) and not ADMIN_LOCK_PERMS <= new_perms:
            raise HTTPException(status_code=400, detail=ADMIN_LOCK_ERROR)

    # 状态：admin 不可停用；被账号引用的角色不可停用
    if "status" in provided and body.status is not None and body.status != role.status:
        if body.status == 0:
            if _is_builtin_admin(role):
                raise HTTPException(status_code=400, detail="admin 角色不可停用")
            refs = role_service.count_role_users(db, role.code)
            if refs:
                raise HTTPException(
                    status_code=409,
                    detail=f"该角色仍有 {refs} 个账号引用，无法停用，请先调整这些账号的角色",
                )
        role.status = body.status
        changes.append(f"状态→{'启用' if body.status == 1 else '停用'}")

    if "name" in provided and body.name is not None and body.name != role.name:
        changes.append(f"名称 {role.name}→{body.name}")
        role.name = body.name
    if "data_scope" in provided and body.data_scope is not None:
        new_scope = body.data_scope.upper()
        if new_scope != (role.data_scope or "").upper():
            changes.append(f"可见域 {role.data_scope}→{new_scope}")
            role.data_scope = new_scope
    if "remark" in provided and body.remark != role.remark:
        role.remark = body.remark
        changes.append("备注")
    if new_perms is not None:
        old_perms = _load_perm_rows(db, code) & ALL_PERMS
        if old_perms != new_perms:
            changes.append(_perm_diff_text(old_perms, new_perms))
        _replace_perms(db, code, new_perms)

    if changes:
        role.updater = login.username
        role.update_time = datetime.now()
        db.add(role)
    # 写操作留痕：无实际变更也记一笔（role_perm_design T03 验收 8：每个写操作有审计记录）
    _audit(db, operator=login.username, action="role_update", target=code,
           success=True,
           remark=f"更新角色 {code}：{'；'.join(changes) if changes else '无实际变更'}")
    db.commit()
    db.refresh(role)
    role_service.invalidate_rbac_cache()
    logger.info("角色已更新 code=%s changes=%s operator=%s", code, changes, login.username)
    return _role_item(db, role)


# ---------------------------------------------------------------------------
# DELETE /{code} 删除自定义角色
# ---------------------------------------------------------------------------
@router.delete("/{code}", response_model=schemas.MessageResponse, summary="删除自定义角色（仅 admin）")
def delete_role(
    code: str,
    login: LoginUser = Depends(require_perm(PERM_ROLE_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.MessageResponse:
    _require_table()
    role = _get_role(db, code)
    if role.builtin == 1:
        raise HTTPException(status_code=400, detail="内置角色不可删除")
    refs = role_service.count_role_users(db, role.code)
    if refs:
        raise HTTPException(
            status_code=409,
            detail=f"该角色仍有 {refs} 个账号引用，无法删除，请先调整这些账号的角色",
        )

    # 软删角色 + 同一事务内物理删除其全部权限行；编码因唯一约束不可复用
    role.deleted = 1
    role.updater = login.username
    role.update_time = datetime.now()
    db.add(role)
    db.execute(delete(SystemRolePerm).where(SystemRolePerm.role_code == role.code))
    _audit(db, operator=login.username, action="role_delete", target=role.code,
           success=True, remark=f"删除角色 {role.code}（{role.name}）")
    db.commit()
    role_service.invalidate_rbac_cache()
    logger.info("角色已删除 code=%s operator=%s", role.code, login.username)
    return schemas.MessageResponse(message=f"角色 {role.code} 已删除")
