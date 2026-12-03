# -*- coding: utf-8 -*-
"""行级数据权限（W3）：可见域计算 + SQL 查询构造层强制注入。

规范来源：
- PRD §2.3 数据权限（可见域 SELF/DEPT/SUB/ALL 四档）
- 评估报告 §2.2.1：行级数据权限必须下沉到 SQL 查询构造层，由公共构造器
  统一注入 where 条件，**禁止各业务接口自行拼可见域条件**（防遗漏）
- 评估报告 §2.2.2 越权测试点清单（tests/test_w3_scope.py 覆盖）

设计要点：
- ``get_visible_scope(login, db) → VisibleScope``：按**有效配置档位**（``login.data_scope``，
  账号级 data_scope_override 与角色档位的合成结果，见 role_service.resolve_login_grants）计算
  可见部门 id 集合 / 成员 id 集合；ALL 为哨兵（集合字段 None 表示不限量）
- 根部门来源（并集）：
  1. 用户绑定 wecom_userid → wecom_member 的全部归属部门（wecom_member_dept）
  2. system_user.dept_scope（纯后台账号的本部门根，存企微部门 id wecom_dept_id）
- SELF：仅本人成员 + 本人归属部门（部门树裁剪到本人部门节点）
- DEPT：根部门本身的全部成员；SUB：根部门 + 递归全部子孙部门的成员
- DEPT/SUB 无任何根部门归属 → 按最小档 SELF 兜底（PRD §3.9.5 / §3.10.4，
  role_perm_design T02）；兜底后仍未绑定成员（既未绑定企微成员也未设 dept_scope）→ NONE
  （空集合，查询结果恒为空），语义为「无任何组织数据可见」
- 实际生效档位的口径只在本模块实现（``_effective_level``）；用户列表用
  ``preview_effective_scopes()`` 批量取值（该预览只做 DEPT/SUB→SELF 降级，不做 NONE 判定），
  其他模块不得自行复制判断逻辑
- 进程内 TTL 缓存（SCRM_SCOPE_CACHE_TTL_SECONDS，默认 30s），
  key = (user_id, 归一化后的有效配置档位, dept_scope, wecom_userid)——档位先经
  「白名单外（含误传 "ROLE"）按 SELF 处理」归一化再入 key：角色档位 / 账号覆盖
  变化后新结果落在不同 key 上，旧值不会被误用；非法档位与 SELF 共享同一结果
  （_compute_scope 对两者口径一致），不会串用不同可见域；
  通讯录同步完成后 invalidate_scope_cache() 主动失效，角色/账号授权变更后由
  role_service.invalidate_rbac_cache() 连带失效
    - 业务路由只允许传 LoginUser 调 get_visible_scope + apply_* 构造器，
      不得自行拼接任何可见域 where 条件（本模块是唯一注入点）
    - W11：新增会话存档专用构造器 apply_chat_archive_scope（方案 §5.3），
      行级 = (sender_member OR receiver_member) ∈ (可见成员 ∩ 存档员工)
"""
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Dict, FrozenSet, Optional, Set, Tuple

from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from app.models import (
    WeComChatArchiveMember,
    WeComDepartment,
    WeComMember,
    WeComMemberDept,
    SystemUser,
)
from app.rbac import LoginUser

logger = logging.getLogger("wecom.scope")

# 进程内可见域缓存 TTL（秒）；0 表示禁用缓存（每次直查 DB）
SCOPE_CACHE_TTL_SECONDS = int(os.getenv("SCRM_SCOPE_CACHE_TTL_SECONDS", "30") or 0)

_SCOPE_CACHE: dict = {}
_SCOPE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 可见域结果对象
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class VisibleScope:
    """一次请求的可见域快照。

    字段为 None 表示「不限制」（ALL 哨兵）；为空集合表示「无可见数据」（NONE）。
    id 均为本地自增 id（wecom_department.id / wecom_member.id）。
    """

    level: str                                # ALL / SUB / DEPT / SELF / NONE
    dept_ids: Optional[FrozenSet[int]]        # 可见部门集合（None=不限）
    member_ids: Optional[FrozenSet[int]]      # 可见成员集合（None=不限）
    wecom_userids: Optional[FrozenSet[str]]   # 可见成员的企微 userid（None=不限）

    @property
    def unrestricted(self) -> bool:
        """ALL 档：不加任何过滤条件。"""
        return self.member_ids is None


# ---------------------------------------------------------------------------
# 可见域计算
# ---------------------------------------------------------------------------
def get_visible_scope(login: LoginUser, db: Session) -> VisibleScope:
    """按登录用户的**有效配置档位**计算可见域（带 TTL 缓存，同步/授权变更后失效）。

    缓存 key 用归一化后的有效配置档位而不是 login.role：角色档位或账号覆盖
    变化时有效档位随之变化，新旧结果落在不同 key 上，旧值不会被误用（防越权/看不到数据）。
    档位先按「白名单外（含误传 "ROLE"）→ SELF」归一化（口径同 _effective_level 的
    非法档位分支），保证缓存 key 不出现非法值。
    """
    level = (login.data_scope or "SELF").upper()
    if level not in ("ALL", "DEPT", "SUB", "SELF"):
        level = "SELF"
    key = (login.user_id, level, login.dept_scope, login.wecom_userid)
    now = time.monotonic()
    if SCOPE_CACHE_TTL_SECONDS > 0:
        with _SCOPE_LOCK:
            hit = _SCOPE_CACHE.get(key)
            if hit is not None and hit[0] > now:
                return hit[1]
    scope = _compute_scope(login, db)
    if SCOPE_CACHE_TTL_SECONDS > 0:
        with _SCOPE_LOCK:
            _SCOPE_CACHE[key] = (now + SCOPE_CACHE_TTL_SECONDS, scope)
    return scope


def invalidate_scope_cache() -> None:
    """清空可见域缓存（通讯录同步完成后调用，保证部门/成员变更即时生效）。"""
    with _SCOPE_LOCK:
        _SCOPE_CACHE.clear()
        _TASK_CREATORS_CACHE.clear()
    # 统计慢聚合缓存（客户/跟进去重计数、成员→门店映射）连带失效：
    # 同步任务落库后数据面已变，缓存若不清理会展示旧值（最长 TTL 窗口）。
    # 延迟导入防循环依赖（stats 路由 import data_scope）；stats 未加载时不阻断。
    try:
        from app.routers.stats import clear_stats_caches  # noqa: PLC0415

        clear_stats_caches()
    except Exception:  # noqa: BLE001
        pass
    logger.info("可见域/任务创建人缓存已失效（组织数据变更）")


def _dept_roots(
    db: Session, wecom_userid: Optional[str], dept_scope: Optional[int]
) -> Tuple[Optional[WeComMember], Set[int]]:
    """根部门集合：绑定成员的归属部门 ∪ dept_scope 指定的部门根（本地自增 id）。

    返回 (绑定的成员行或 None, 根部门 id 集合)。可见域计算与用户列表预览共用本入口。
    """
    root_ids: Set[int] = set()
    member: Optional[WeComMember] = None
    if wecom_userid:
        member = db.execute(
            select(WeComMember).where(WeComMember.wecom_userid == wecom_userid)
        ).scalar_one_or_none()
        if member is not None:
            root_ids.update(
                db.execute(
                    select(WeComMemberDept.department_id)
                    .where(WeComMemberDept.member_id == member.id)
                ).scalars()
            )
    if dept_scope is not None:
        dept_local_id = db.execute(
            select(WeComDepartment.id).where(WeComDepartment.wecom_dept_id == dept_scope)
        ).scalar_one_or_none()
        if dept_local_id is not None:
            root_ids.add(dept_local_id)
    return member, root_ids


def _effective_level(level: str, has_roots: bool) -> str:
    """有效配置档位经「DEPT/SUB 无部门归属按 SELF 兜底」后的档位（role_perm_design §7.4，
    全项目唯一实现处；用户列表 / login / me 的 data_scope_effective 均取自此）。

    - DEPT/SUB 且无任何根部门归属 → 按最小档 SELF 兜底
    - 非法档位值（含误传的 "ROLE"）→ 按 SELF 处理（最小权限，绝不落到 SUB/ALL）
    注意：本函数只做档位降级；「SELF 但未绑定成员 → 可见域 NONE」由 _compute_scope 判定，
    data_scope_effective 对该类账号仍显示 SELF（role_perm_design T03 验收 6）。
    """
    level = (level or "SELF").upper()
    if level not in ("ALL", "DEPT", "SUB", "SELF"):
        level = "SELF"
    if level in ("DEPT", "SUB") and not has_roots:
        # DEPT / SUB：无根部门 → 按最小档 SELF 兜底（PRD §3.9.5 / §3.10.4）
        level = "SELF"
    return level


def preview_effective_scopes(db: Session, users) -> Dict[int, str]:
    """批量预览账号的实际生效档位（用户列表 / login / me 展示用）→ {user_id: 档位}。

    取值 ALL/SUB/DEPT/SELF。口径复用 _effective_level，有效配置档位复用
    role_service.resolve_login_grants，本函数不自行复制判断逻辑。
    """
    from app import role_service  # 延迟导入，避免循环依赖

    result: Dict[int, str] = {}
    for user in users:
        _bundle, level = role_service.resolve_login_grants(db, user)
        if level == "ALL":
            has_roots = False
        else:
            _member, root_ids = _dept_roots(db, user.wecom_userid, user.dept_scope)
            has_roots = bool(root_ids)
        result[user.id] = _effective_level(level, has_roots)
    return result


def _compute_scope(login: LoginUser, db: Session) -> VisibleScope:
    # login.data_scope 必须是有效配置档位（SELF/DEPT/SUB/ALL），绝不可能是 "ROLE"
    level = (login.data_scope or "SELF").upper()

    # ALL：哨兵档，集合字段置 None（查询构造器据此不加条件）
    if level == "ALL":
        return VisibleScope(level="ALL", dept_ids=None, member_ids=None, wecom_userids=None)

    # 根部门集合：绑定成员的归属部门 ∪ dept_scope 指定的部门根
    member, root_ids = _dept_roots(db, login.wecom_userid, login.dept_scope)

    # DEPT / SUB：无根部门 → 先降为 SELF，再判断是否绑定成员
    level = _effective_level(level, bool(root_ids))

    # SELF：仅本人成员（含本人部门节点用于部门树裁剪）；未绑定成员 → NONE（无任何数据可见）
    if level == "SELF":
        if member is None:
            return VisibleScope(level="NONE", dept_ids=frozenset(root_ids),
                                member_ids=frozenset(), wecom_userids=frozenset())
        return VisibleScope(
            level="SELF",
            dept_ids=frozenset(root_ids),
            member_ids=frozenset({member.id}),
            wecom_userids=frozenset({member.wecom_userid}),
        )

    if level == "DEPT":
        dept_ids: FrozenSet[int] = frozenset(root_ids)
    else:  # SUB：根部门 + 递归全部子孙
        dept_ids = frozenset(root_ids | _descendant_ids(db, root_ids))

    member_ids = frozenset(
        db.execute(
            select(WeComMemberDept.member_id)
            .where(WeComMemberDept.department_id.in_(dept_ids))
        ).scalars()
    )
    wecom_userids: FrozenSet[str] = frozenset()
    if member_ids:
        wecom_userids = frozenset(
            db.execute(
                select(WeComMember.wecom_userid).where(WeComMember.id.in_(member_ids))
            ).scalars()
        )
    return VisibleScope(level=level, dept_ids=dept_ids,
                        member_ids=member_ids, wecom_userids=wecom_userids)


def _descendant_ids(db: Session, root_ids: Set[int]) -> Set[int]:
    """沿 wecom_department.parent_id 自根集合向下递归收集全部子孙部门 id。"""
    edges = db.execute(select(WeComDepartment.id, WeComDepartment.parent_id)).all()
    children: dict = {}
    for dept_id, parent_id in edges:
        if parent_id is not None:
            children.setdefault(parent_id, []).append(dept_id)
    seen: Set[int] = set()
    queue = [pid for pid in root_ids if pid in children]
    while queue:
        current = queue.pop()
        if current in seen:
            continue
        seen.add(current)
        queue.extend(children.get(current, []))
    return seen


# ---------------------------------------------------------------------------
# SQL 查询构造器（唯一可见域注入点；业务路由只传 LoginUser，不自行拼条件）
# ---------------------------------------------------------------------------
def apply_member_scope(stmt, scope: VisibleScope):
    """成员列表过滤：注入可见成员集合（WeComMember 查询）。"""
    if scope.member_ids is None:
        return stmt
    return stmt.where(WeComMember.id.in_(scope.member_ids))


def apply_dept_scope(stmt, scope: VisibleScope):
    """部门查询过滤：注入可见部门集合（WeComDepartment 查询，子树裁剪）。"""
    if scope.dept_ids is None:
        return stmt
    return stmt.where(WeComDepartment.id.in_(scope.dept_ids))


def apply_follow_member_scope(stmt, scope: VisibleScope, member_col: ColumnElement):
    """W4 预留接入位：客户/客户群等按「跟进成员」归属的行级过滤。

    用法（W4 客户列表示例）::

        stmt = select(WeComCustomer).where(...)
        stmt = apply_follow_member_scope(stmt, scope, WeComCustomerFollow.member_id)
    """
    if scope.member_ids is None:
        return stmt
    return stmt.where(member_col.in_(scope.member_ids))


# 任务可见创建人集合缓存（独立 TTL；跟 scope 同步失效）
_TASK_CREATORS_CACHE: dict = {}


def visible_task_creators(
    db: Session, scope: VisibleScope, own_username: str
) -> Optional[Set[str]]:
    """同步任务/日志的可见创建人集合（creator ∈ 可见成员，admin 全量）。

    返回 None 表示不限制（ALL）；否则为「本人用户名 + 可见成员绑定的后台账号
    用户名」集合（本人创建的任务始终可见）。

    性能优化（P0）：scope 缓存命中时 creators 结果稳定，按 scope+username 做
    进程内 TTL 缓存，避免每 2s 轮询都重查 SystemUser 表（IN 数百 ID）。
    """
    if scope.wecom_userids is None:
        return None
    # 缓存 key：scope 内容 + own_username（frozenset 直接可哈希）
    cache_key = (own_username, scope.wecom_userids)
    now = time.monotonic()
    if SCOPE_CACHE_TTL_SECONDS > 0:
        with _SCOPE_LOCK:
            hit = _TASK_CREATORS_CACHE.get(cache_key)
            if hit is not None and hit[0] > now:
                return hit[1]
    names: Set[str] = {own_username}
    if scope.wecom_userids:
        names.update(
            db.execute(
                select(SystemUser.username)
                .where(SystemUser.wecom_userid.in_(scope.wecom_userids))
            ).scalars()
        )
    if SCOPE_CACHE_TTL_SECONDS > 0:
        with _SCOPE_LOCK:
            _TASK_CREATORS_CACHE[cache_key] = (now + SCOPE_CACHE_TTL_SECONDS, names)
    return names


def apply_chat_archive_scope(
    stmt,
    scope: VisibleScope,
    sender_member_col: ColumnElement,
    receiver_member_col: ColumnElement,
    archive_member_subq,
):
    """会话消息行级过滤：`(sender_member OR receiver_member) ∈ (可见成员 ∩ 存档员工)`。

    唯一注入点纪律（方案 §5.3）：会话列表/消息/统计查询一律经本构造器注入，
    业务路由禁止自行拼行级条件。

    - scope.member_ids is None（ALL 档）：仅限「存档员工集合」（status=1），
      不加可见成员交集。
    - 否则：在存档员工子查询上再叠加 `member_id ∈ scope.member_ids`，
      即「存档员工 ∩ 可见成员」。
    - 群聊行级：群聊 receiver_member_id 为 NULL，按发送者 sender_member_id 归属；
      「群接收成员」维度（tolist 含存档员工）本期不展开为 SQL 条件（方案 §4.3 P2-2）。

    Args:
        stmt: 待注入的 select 语句。
        scope: 当前请求可见域（get_visible_scope 结果）。
        sender_member_col: 发送者本地成员 id 列（WeComChatArchiveMsg.sender_member_id）。
        receiver_member_col: 接收方本地成员 id 列（WeComChatArchiveMsg.receiver_member_id）。
        archive_member_subq: 存档员工子查询
            `select(WeComChatArchiveMember.member_id).where(status == 1)`。

    Returns:
        注入后的 stmt（可直接继续 .where()/.order_by()）。
    """
    subq = archive_member_subq
    if scope.member_ids is not None:
        # 空集合用 {-1} 哨兵保证 SQL 合法且结果恒为空（in_(空集合) 会编译错误）
        subq = subq.where(
            WeComChatArchiveMember.member_id.in_(scope.member_ids or {-1})
        )
    return stmt.where(
        or_(sender_member_col.in_(subq), receiver_member_col.in_(subq))
    )
