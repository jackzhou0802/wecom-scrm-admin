# -*- coding: utf-8 -*-
"""朋友圈权限点一次性幂等回填（moment_design §1.6，H7/R7）。

背景：角色→权限点已改为库内可配置（system_role / system_role_perm，role_perm_design），
seed_builtin_roles() 只在「角色行不存在」时写默认权限点——**存量库（UAT 已部署）不会
自动获得新权限点**。新增 wecom:moment:create / wecom:moment:read 后，除 admin 外所有
角色在存量库会看不到朋友圈菜单 / 403（R7 高风险）。

ensure_moment_perms()（一次性、幂等、绝不阻断启动）：
1. 检查 system_role / system_role_perm / system_auth_log 表存在性；任一不存在 →
   只告警、不阻断、**不写标记**（等并行工作线完成后下次启动再补）。
2. 幂等标记：查 system_auth_log 是否已有 action='moment_perm_bootstrap'；有 → 直接返回。
   **这一步必须**：否则每次启动都补齐会覆盖管理员在「角色权限配置」页手动移除的权限，
   违反 R-02「被清空编辑后不得回退为默认（以库内为准）」。
3. 无标记 → 按 PRD §2.2 矩阵 INSERT 缺失的 (role_code, perm)（**只增不删、不覆盖**）：
   - wecom:moment:create → admin / ops_manager / store_leader / ops_specialist
   - wecom:moment:read   → 上述 + viewer
   - wecom_member 两者皆无；已存在的自定义角色**不自动授予**
4. 调既有 role_service.invalidate_rbac_cache() 使缓存失效（不改 role_service.py 文件）；
   写一条 SystemAuthLog(action='moment_perm_bootstrap', status=1) 作标记，同一事务提交。

全程 try/except 收敛为日志：权限回填失败绝不阻塞服务启动（鉴权回退代码常量兜底）。
"""
import logging

from sqlalchemy import inspect, select

from app.models import SystemAuthLog, SystemRole, SystemRolePerm

logger = logging.getLogger("wecom.moment_perm_bootstrap")

# 审计标记 action（与回滚方案「删除标记行以便将来重跑」对应）
BOOTSTRAP_ACTION = "moment_perm_bootstrap"

# PRD §2.2 权限矩阵（只增不删；自定义角色不自动授予）
_MOMENT_CREATE_ROLES = ("admin", "ops_manager", "store_leader", "ops_specialist")
_MOMENT_READ_ROLES = _MOMENT_CREATE_ROLES + ("viewer",)

PERM_MOMENT_CREATE = "wecom:moment:create"
PERM_MOMENT_READ = "wecom:moment:read"


def _tables_ready(inspector) -> bool:
    """三张依赖表是否齐备（role_perm 域由并行工作线/迁移提供）。"""
    names = set(inspector.get_table_names())
    return {"system_role", "system_role_perm", "system_auth_log"}.issubset(names)


def ensure_moment_perms() -> None:
    """启动期一次性幂等回填朋友圈权限点（绝不抛错、绝不阻断启动）。"""
    try:
        from app.db import engine

        inspector = inspect(engine)
        if not _tables_ready(inspector):
            logger.warning(
                "朋友圈权限点回填跳过：system_role/system_role_perm/system_auth_log 表未就绪"
                "（并行工作线或迁移未完成），下次启动再补"
            )
            return

        from app.db import SessionLocal

        db = SessionLocal()
        try:
            # ① 幂等标记：已回填过 → 直接返回（绝不覆盖管理员手动移除的权限，R-02）
            marked = db.execute(
                select(SystemAuthLog.id).where(SystemAuthLog.action == BOOTSTRAP_ACTION)
            ).first()
            if marked is not None:
                return

            # ② 只增不删 INSERT 缺失行（内置角色且 role 行存在；自定义角色不授予）
            role_codes = set(
                db.execute(select(SystemRole.code).where(SystemRole.deleted == 0)).scalars()
            )
            existing = set(
                db.execute(
                    select(SystemRolePerm.role_code, SystemRolePerm.perm).where(
                        SystemRolePerm.perm.in_((PERM_MOMENT_CREATE, PERM_MOMENT_READ))
                    )
                ).all()
            )
            inserted = 0
            for perm, roles in (
                (PERM_MOMENT_CREATE, _MOMENT_CREATE_ROLES),
                (PERM_MOMENT_READ, _MOMENT_READ_ROLES),
            ):
                for role_code in roles:
                    if role_code not in role_codes:
                        continue  # 角色行不存在（seeding 未完成）→ 下次启动再补
                    if (role_code, perm) in existing:
                        continue  # 已授予（可能管理员手动加过）→ 不覆盖
                    db.add(SystemRolePerm(role_code=role_code, perm=perm))
                    inserted += 1

            # ③ 标记行与权限行同一事务提交
            db.add(
                SystemAuthLog(
                    username="system",
                    action=BOOTSTRAP_ACTION,
                    status=1,
                    remark=f"朋友圈权限点一次性回填：新增 {inserted} 条 (role_code, perm)",
                )
            )
            db.commit()

            # ④ 缓存失效（既有 role_service；不改其文件）
            if inserted:
                from app import role_service

                role_service.invalidate_rbac_cache()
            logger.info("朋友圈权限点回填完成：新增 %s 条 (role_code, perm)", inserted)
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        logger.exception("朋友圈权限点回填异常（不阻断启动；鉴权回退代码常量兜底）")
