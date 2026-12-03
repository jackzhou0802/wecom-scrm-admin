# -*- coding: utf-8 -*-
"""角色数据服务：角色数据的唯一读写入口（PRD §3.10；role_perm_design §3.2 / §3.3）。

规范来源：
- PRD §2.3 用户级覆盖规则 / §3.9 U-05 / §3.10 R-01～R-04
- role_perm_design_2026-11-25.md §1.2（被清空不回退默认、TTL 缓存、admin 自锁三道防线）
  / §3.3（缓存 key 与失效点）/ §7.3（缓存失效约定）/ §7.4（有效档位计算口径）

职责与边界：
- seed_builtin_roles：启动期幂等落库内置六角色及其默认权限点（seeding 不写进迁移文件）
- get_role_bundle：鉴权链路的唯一读取入口（进程内 TTL 缓存，SCRM_RBAC_CACHE_TTL_SECONDS）
- resolve_scope_level / resolve_login_grants：有效配置档位合成（rbac.require_auth /
  routers.auth.login / me 共用）
- role_is_assignable / count_role_users：角色可分配性校验与引用计数

关键纪律：
- 「被清空后不回退默认」：seeding 与运行时读取都只以「system_role 行是否存在」为判据，
  绝不以「权限行数为 0」决定是否回填；行存在但权限行为空时 get_role_bundle 返回空集。
- 依赖方向（严禁成环）：routers/* → role_service → rbac（常量 + LoginUser）。
  本模块顶部不导入 data_scope 与任何 router；data_scope 在 invalidate_rbac_cache 内延迟导入。
- 任何对 system_role / system_role_perm 的写入，以及对 system_user 的 role /
  data_scope_override / wecom_userid / dept_scope 的写入，提交后必须调用 invalidate_rbac_cache()。
- 表缺失（MySQL 先重启后迁移）只告警不阻断：内置角色回退代码常量，其余编码空权限点 + SELF，
  既有接口行为与改造前一致。
"""
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Dict, FrozenSet, Optional, Set, Tuple

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import SessionLocal, engine
from app.models import SystemRole, SystemRolePerm, SystemUser
from app.rbac import (
    ADMIN_LOCK_PERMS,
    ALL_PERMS,
    DATA_SCOPES,
    ROLE_ADMIN,
    ROLE_NAMES,
    ROLE_PERMS,
)

logger = logging.getLogger("wecom.role")

# 角色 bundle 进程内缓存 TTL（秒）；0 表示禁用缓存（每次直查 DB）
RBAC_CACHE_TTL_SECONDS = int(os.getenv("SCRM_RBAC_CACHE_TTL_SECONDS", "30") or 0)

ROLE_TABLE_NAME = "system_role"

# 内置六角色（seeding 顺序即列表默认顺序）
BUILTIN_ROLE_CODES: Tuple[str, ...] = (
    ROLE_ADMIN,
    "ops_manager",
    "store_leader",
    "ops_specialist",
    "viewer",
    "wecom_member",
)

ROLE_NOT_ASSIGNABLE_ERROR = "角色不存在或已停用"

_RBAC_CACHE: Dict[str, Tuple[float, "RoleBundle"]] = {}
_RBAC_LOCK = threading.Lock()
# None=尚未探测 / True=已就绪（首次为真后缓存）/ False=未就绪（每次重新探测）
_TABLE_READY: Optional[bool] = None
_TABLE_MISSING_WARNED = False


# ---------------------------------------------------------------------------
# 角色 bundle（不可变对象，可安全放缓存）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RoleBundle:
    """一个角色在库内的完整授权快照。

    - data_scope：角色档位 SELF/DEPT/SUB/ALL（注意不是账号级 data_scope_override）
    - perms：库内权限点（已过滤掉不在 ALL_PERMS 的编码；内置 admin 恒含 ADMIN_LOCK_PERMS）
    - active：status == 1 且未删除；被引用的停用角色按空权限点 + SELF 处理（防御口径）
    """

    code: str
    name: str
    data_scope: str                 # 角色档位 SELF/DEPT/SUB/ALL
    perms: FrozenSet[str]           # 库内权限点（已过滤掉不在 ALL_PERMS 的编码）
    builtin: bool
    active: bool


# ---------------------------------------------------------------------------
# 表就绪探测
# ---------------------------------------------------------------------------
def role_table_ready() -> bool:
    """system_role 表是否已建立（首次为真后缓存；为假时每次重新探测）。"""
    global _TABLE_READY, _TABLE_MISSING_WARNED
    with _RBAC_LOCK:
        if _TABLE_READY:
            return True
    ready = False
    try:
        from sqlalchemy import inspect

        ready = bool(inspect(engine).has_table(ROLE_TABLE_NAME))
    except SQLAlchemyError as exc:  # noqa: BLE001  连接失败按未就绪处理，不阻断
        logger.warning("探测 %s 表失败（%s）", ROLE_TABLE_NAME, type(exc).__name__)
    if ready:
        with _RBAC_LOCK:
            _TABLE_READY = True
    elif not _TABLE_MISSING_WARNED:
        _TABLE_MISSING_WARNED = True
        logger.warning(
            "%s 表未建立，角色数据回退代码常量；请先执行数据库迁移（alembic upgrade head）",
            ROLE_TABLE_NAME,
        )
    return ready


def _mark_table_not_ready() -> None:
    global _TABLE_READY
    with _RBAC_LOCK:
        _TABLE_READY = None
        _RBAC_CACHE.clear()


# ---------------------------------------------------------------------------
# 启动期 seeding
# ---------------------------------------------------------------------------
def seed_builtin_roles() -> int:
    """启动期幂等落库内置六角色及其默认权限点，返回本次新建的角色数。

    - 行已存在（含软删行）则完全不动：不覆盖名称、档位、权限点——即便其权限行已被清空，
      也绝不回填默认值（「被清空后不回退默认」，PRD §3.10.2）
    - 表不存在只告警并返回 0（MySQL 先重启后迁移的防御口径）
    """
    if not role_table_ready():
        return 0
    created = 0
    try:
        with SessionLocal() as db:
            # 判据：行是否存在（唯一约束 uk_role_code 不区分软删，存在即跳过）
            existing: Set[str] = set(db.execute(select(SystemRole.code)).scalars().all())
            for code in BUILTIN_ROLE_CODES:
                if code in existing:
                    continue
                db.add(SystemRole(
                    code=code,
                    name=ROLE_NAMES[code],
                    data_scope=DATA_SCOPES[code],
                    builtin=1,
                    status=1,
                    remark=None,
                    creator="system",
                    updater="system",
                ))
                for perm in sorted(ROLE_PERMS[code]):
                    db.add(SystemRolePerm(role_code=code, perm=perm))
                created += 1
            db.commit()
    except SQLAlchemyError as exc:  # noqa: BLE001
        logger.warning("内置角色落库失败（%s），鉴权回退代码常量，不阻断启动", type(exc).__name__)
        return 0
    if created:
        invalidate_rbac_cache()
    logger.info("内置角色就绪：本次新建 %s 个，库内共 %s 个内置角色", created, len(BUILTIN_ROLE_CODES))
    return created


# ---------------------------------------------------------------------------
# 读取入口（带 TTL 缓存）
# ---------------------------------------------------------------------------
def _fallback_bundle(role_code: str) -> RoleBundle:
    """表不存在 / 行不存在时的回退：内置角色取代码常量，其余编码空权限点 + SELF。"""
    if role_code in ROLE_PERMS:
        return RoleBundle(
            code=role_code,
            name=ROLE_NAMES[role_code],
            data_scope=DATA_SCOPES[role_code],
            perms=ROLE_PERMS[role_code],
            builtin=True,
            active=True,
        )
    return RoleBundle(
        code=role_code, name=role_code, data_scope="SELF",
        perms=frozenset(), builtin=False, active=True,
    )


def _load_role_bundle(db: Session, role_code: str) -> RoleBundle:
    """直查库内角色行与权限行（未删除的行）；表缺失或查询失败回退代码常量。"""
    if not role_table_ready():
        return _fallback_bundle(role_code)
    try:
        row = db.execute(
            select(SystemRole).where(SystemRole.code == role_code, SystemRole.deleted == 0)
        ).scalar_one_or_none()
        if row is None:
            return _fallback_bundle(role_code)
        perms: Set[str] = set(
            db.execute(
                select(SystemRolePerm.perm).where(SystemRolePerm.role_code == role_code)
            ).scalars().all()
        )
    except SQLAlchemyError as exc:  # noqa: BLE001  表在运行中被删除等异常：回退常量并重新探测
        db.rollback()
        _mark_table_not_ready()
        logger.warning(
            "读取角色 %s 失败（%s），本次回退代码常量；请确认已执行数据库迁移",
            role_code, type(exc).__name__,
        )
        return _fallback_bundle(role_code)
    perms &= ALL_PERMS
    builtin = row.builtin == 1
    if builtin and row.code == ROLE_ADMIN:
        # 读取层强制并集：admin 的管理入口权限点在任何情况下强制生效
        # （即便被直接改库清空，admin 也不会失去用户管理与角色权限配置入口）
        perms |= ADMIN_LOCK_PERMS
    return RoleBundle(
        code=row.code,
        name=row.name,
        data_scope=row.data_scope or "SELF",
        perms=frozenset(perms),
        builtin=builtin,
        active=(row.status == 1),
    )


def get_role_bundle(db: Session, role_code: str) -> RoleBundle:
    """鉴权链路的唯一读取入口（带 TTL 缓存）。

    - 库内行存在：以库为准（权限点为空也是空，不回退默认）
    - 库内行不存在或表不存在：内置角色回退 rbac.ROLE_PERMS / DATA_SCOPES / ROLE_NAMES，
      其余编码返回空权限点 + SELF
    """
    now = time.monotonic()
    if RBAC_CACHE_TTL_SECONDS > 0:
        with _RBAC_LOCK:
            hit = _RBAC_CACHE.get(role_code)
        if hit is not None and hit[0] > now:
            return hit[1]
    bundle = _load_role_bundle(db, role_code)
    if RBAC_CACHE_TTL_SECONDS > 0:
        with _RBAC_LOCK:
            _RBAC_CACHE[role_code] = (now + RBAC_CACHE_TTL_SECONDS, bundle)
    return bundle


def invalidate_rbac_cache() -> None:
    """清空角色 bundle 缓存，并连带清空可见域缓存（data_scope.invalidate_scope_cache）。

    调用方：角色创建/更新/删除、用户新建/更新（role / data_scope_override /
    wecom_userid / dept_scope）、seeding 写入后；均在 commit 之后调用。
    """
    from app.data_scope import invalidate_scope_cache  # 延迟导入，避免循环依赖

    with _RBAC_LOCK:
        _RBAC_CACHE.clear()
    invalidate_scope_cache()
    logger.info("角色权限/可见域缓存已失效（角色或账号授权变更）")


# ---------------------------------------------------------------------------
# 有效档位合成
# ---------------------------------------------------------------------------
def resolve_scope_level(data_scope_override: Optional[str], role_scope: str) -> str:
    """有效配置档位：账号级档位非 ROLE 则取之，否则取角色档位。纯函数。"""
    override = (data_scope_override or "ROLE").strip().upper()
    if override in ("SELF", "DEPT", "SUB", "ALL"):
        return override
    return (role_scope or "SELF").strip().upper()


def resolve_login_grants(db: Session, user: SystemUser) -> Tuple[RoleBundle, str]:
    """返回 (角色 bundle, 有效配置档位)。require_auth / login / me 共用。

    防御口径：已停用但仍被引用的角色（正常路径不可达，仅手工改库可致），
    有效权限点按空集、有效档位按 SELF 处理——调用方据 bundle.active 取权限点。
    """
    bundle = get_role_bundle(db, user.role)
    if not bundle.active:
        return bundle, "SELF"
    return bundle, resolve_scope_level(user.data_scope_override, bundle.data_scope)


# ---------------------------------------------------------------------------
# 角色可分配性 / 引用计数
# ---------------------------------------------------------------------------
def role_is_assignable(db: Session, role_code: str) -> Optional[str]:
    """角色可否分配给账号：可用返回 None，否则返回错误文案（不存在 / 已停用）。

    文案不含编码值（保持既有「不回显」口径）。表未建立时回退代码常量：内置六角色仍可分配，
    与改造前 Literal 六值校验行为一致。
    """
    if not role_table_ready():
        return None if role_code in ROLE_PERMS else ROLE_NOT_ASSIGNABLE_ERROR
    try:
        status = db.execute(
            select(SystemRole.status).where(
                SystemRole.code == role_code, SystemRole.deleted == 0
            )
        ).scalar_one_or_none()
    except SQLAlchemyError:  # noqa: BLE001
        db.rollback()
        return ROLE_NOT_ASSIGNABLE_ERROR
    if status is None or status != 1:
        return ROLE_NOT_ASSIGNABLE_ERROR
    return None


def count_role_users(db: Session, role_code: str) -> int:
    """引用该角色的未删除账号数（含停用账号）。"""
    return db.execute(
        select(func.count()).select_from(SystemUser)
        .where(SystemUser.role == role_code, SystemUser.deleted == 0)
    ).scalar() or 0
