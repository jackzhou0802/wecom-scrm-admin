# -*- coding: utf-8 -*-
"""RBAC：权限点字典 + 角色→权限映射 + 登录态依赖注入（W2）。

规范来源：
- PRD §2.1 六角色 / §2.2 权限矩阵 / §2.3 数据可见域
- 评估报告 R4 / §2.3.1：中间件校验会话并注入 LoginUser（含角色、权限点集合、
  数据可见域档位），权限装饰器校验

权限点命名规范：`wecom:<资源>:<动作>`（读/写区分）；系统域权限点 `system:<资源>:<动作>`：
- 已落地：config / sync / dept / member（W1-W2）+ system:user（W3 用户管理）+
  customer/tag/group/msg（W4-W7）+ stat/alert（W8）+ transfer/contactway（W9）
  （W1-W2 预留清单中的 transfer:read|execute 落地为 wecom:transfer:read|exec）
行级数据权限（SELF/DEPT/SUB/ALL）的可见域计算与 SQL 强制注入见 app/data_scope.py。

角色权限配置（PRD §3.10，role_perm_design）：「角色 → 权限点 / 档位」改为库内可配置
（system_role / system_role_perm），运行时经 app/role_service.get_role_bundle 读取（TTL 缓存）。
本模块的 ROLE_PERMS / DATA_SCOPES / ROLE_NAMES / perms_of_role / data_scope_of / role_name_of
降级为「默认值与兜底」用途：启动期 seeding 的数据来源、表缺失/行不存在时的回退值。
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, FrozenSet, Optional, Tuple

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import SystemSession, SystemUser
from app.security import (
    SESSION_TTL_SECONDS,
    hash_token,
)

# ---------------------------------------------------------------------------
# 权限点常量（本阶段生效）
# ---------------------------------------------------------------------------
PERM_CONFIG_READ = "wecom:config:read"       # 企微接入配置查看
PERM_CONFIG_WRITE = "wecom:config:write"     # 企微接入配置保存/轮换/连通测试
PERM_SYNC_READ = "wecom:sync:read"           # 同步任务/日志查看
PERM_SYNC_TRIGGER = "wecom:sync:trigger"     # 同步任务触发
PERM_DEPT_READ = "wecom:dept:read"           # 部门树/门店映射查看
PERM_DEPT_WRITE = "wecom:dept:write"         # 门店映射维护
PERM_MEMBER_READ = "wecom:member:read"       # 成员列表查看
# W4 客户管理（PRD §2.2 客户列表/详情：六角色均可见，行级按可见域过滤；
# 敏感字段明文仅 admin —— PRD §2.3）
PERM_CUSTOMER_READ = "wecom:customer:read"             # 客户列表/详情查看
PERM_CUSTOMER_VIEW_SENSITIVE = "wecom:customer:viewSensitive"  # 敏感字段（unionid）明文查看（仅 admin）
# W5 打标签/备注（PRD §2.2：打标签/备注四角色；viewer/wecom_member ❌）
PERM_CUSTOMER_MARK = "wecom:customer:mark"             # 客户打标签 + 本地备注编辑（admin/ops_manager/store_leader/ops_specialist）
# W5 企业标签库（PRD §2.2：标签库查看除 wecom_member 外全角色；新增/删除仅 admin/ops_manager）
PERM_TAG_READ = "wecom:tag:read"                       # 企业标签库查看（含 viewer，不含 wecom_member）
PERM_TAG_WRITE = "wecom:tag:write"                     # 企业标签库新增/删除（仅 admin/ops_manager）
# W6 客户群（PRD §2.2 客户群列表/详情：六角色均可读，行级按群主 ∈ 可见成员过滤；
# wecom_member 靠 SELF 数据域天然只见自己为群主的群）
PERM_GROUP_READ = "wecom:group:read"                   # 客户群列表/详情查看（六角色）
PERM_GROUP_MARK = "wecom:group:mark"                   # 群标签本地维护（admin/ops_manager/store_leader/ops_specialist；G-01）
# W7 触达运营（PRD §2.2：群发任务创建/取消四角色；任务与回执查看含 viewer，不含 wecom_member）
PERM_MSG_CREATE = "wecom:msg:create"                   # 创建/取消群发任务（admin/ops_manager/store_leader/ops_specialist）
PERM_MSG_READ = "wecom:msg:read"                       # 群发任务列表/详情/回执查看（五角色含 viewer，不含 wecom_member）
# W8 统计与预警（PRD §2.2：统计看板五角色——admin/ops_manager 全量、store_leader 本门店、
# ops_specialist SELF、viewer 只读，wecom_member ❌；预警查看同五角色，规则配置仅 admin/ops_manager）
PERM_STAT_READ = "wecom:stat:read"                     # 统计看板/趋势/门店流失/排行/流失明细（五角色，行级按可见成员）
PERM_ALERT_READ = "wecom:alert:read"                   # 预警记录查看（五角色；行级=通知对象含本人或配置权限全量）
PERM_ALERT_CONFIG = "wecom:alert:config"               # 预警规则配置/手动评估/处理记录（仅 admin/ops_manager）
# W9 客户分配/转移（PRD §3.6 离职继承 + §2.2；查看五角色含 viewer，wecom_member ❌；
# 执行分配 admin/ops_manager/store_leader——门店负责人可执行本门店移交）
PERM_TRANSFER_READ = "wecom:transfer:read"             # 待分配池/转移记录查看（五角色，行级按转移双方成员）
PERM_TRANSFER_EXEC = "wecom:transfer:exec"             # 执行客户/客户群转移（admin/ops_manager/store_leader）
# W9 获客自动化（渠道活码）：配置管理仅 admin/ops_manager（PRD 收敛口径）
PERM_CONTACTWAY_CONFIG = "wecom:contactway:config"     # 渠道活码查看/创建/修改/删除（admin/ops_manager）
# W3 用户管理（PRD §2.2「角色与权限配置」仅 admin）
PERM_USER_READ = "system:user:read"          # 用户列表查看
PERM_USER_WRITE = "system:user:write"        # 用户创建/更新/重置密码
# 角色权限配置（PRD §3.10 R-01～R-04；role_perm_design §7.1）
PERM_ROLE_READ = "system:role:read"          # 角色权限查看
PERM_ROLE_WRITE = "system:role:write"        # 角色权限配置
# W10 数据库连接配置（仅 admin；w10_design.md §四）
PERM_DBCONFIG_READ = "system:dbconfig:read"  # 数据库连接配置查看
PERM_DBCONFIG_WRITE = "system:dbconfig:write"  # 数据库连接配置保存/测试/启停用
# W11 会话内容存档（chatarchive_backend_tasks.md §2.7 / 方案 §5.1/§5.2）
PERM_CHATARCHIVE_READ = "wecom:chatarchive:read"                      # 会话列表/消息/统计查看（五角色）
PERM_CHATARCHIVE_VIEW_SENSITIVE = "wecom:chatarchive:viewSensitive"   # 正文明文查看（仅 admin，写审计）
PERM_CHATARCHIVE_CONFIG = "wecom:chatarchive:config"                  # 存档员工管理+配置+触发同步（admin+ops_manager）
# 朋友圈（PRD §3.4 P-01/P-02/P-03；moment_design §1.6：与群发 2 权限点命名对齐）
PERM_MOMENT_CREATE = "wecom:moment:create"             # 创建朋友圈任务/素材上传/列表对账（admin/ops_manager/store_leader/ops_specialist）
PERM_MOMENT_READ = "wecom:moment:read"                 # 朋友圈列表/详情/送达明细/手动刷新查看（五角色含 viewer，不含 wecom_member）
# N1 成员操作日志（OPER_LOG_tech_2026-11-27.md §5：与 PERM_STAT_READ 同角色集——
# 数据统计域只读权限，行级按 userid ∈ 可见成员；触发接口走 PERM_SYNC_TRIGGER）
PERM_OPERLOG_READ = "wecom:operlog:read"               # 操作日志看板/预警/明细查看
# P1 轻量预警中心（2026-11-30：操作预警独立页；与旧 W8 wecom:alert:* 数据预警体系
# 分离——旧体系走 wecom_alert_rule/record，本组走 wecom_oper_log_alert）
PERM_ALERTCENTER_READ = "wecom:alertcenter:read"       # 操作预警页/预警列表/阈值查看
PERM_ALERTCENTER_MANAGE = "wecom:alertcenter:manage"   # 操作预警处理（标记已处理/退回）
# V1.05 预警闭环处置（feat/v105-alert-disposition，FR-ALERT-001）：三套预警统一处置
# （认领/处理/忽略），admin/ops_manager；与各来源既有处理权限 any-of 兼容（不收回存量）
PERM_ALERT_HANDLE = "wecom:alert:handle"               # 预警处置（认领/处理完成/忽略）
# V1.0 操作审计（feat/v1-dashboard-audit）：系统内部账号数据访问审计，区别于鉴权侧
# system_auth_log 与企微成员外部操作日志；仅 admin/ops_manager
PERM_AUDIT_READ = "system:audit:read"                  # 操作审计查看（数据访问审计台账）
# V1.2 报表订阅（feat/v11-roadmap FR-REPORT-001）：定时邮件报表管理（admin/ops_manager）
PERM_REPORT_MANAGE = "wecom:report:manage"             # 报表订阅管理（新建/启停/删除/测试发送）
# 导出日志（feat/export-log-and-perf，2026-12-08）：导出任务日志查看。
# 有此权限 = 可看**全部人员**的导出记录（管理员视角，含他人参数与错误信息）；
# 无此权限 = 只能看本人提交的导出任务（前端日志页按此降级，不报错）。
PERM_EXPORT_LOG_READ = "wecom:export:log"             # 导出日志查看（全员导出记录）

ALL_PERMS = frozenset({
    PERM_CONFIG_READ, PERM_CONFIG_WRITE,
    PERM_SYNC_READ, PERM_SYNC_TRIGGER,
    PERM_DEPT_READ, PERM_DEPT_WRITE, PERM_MEMBER_READ,
    PERM_CUSTOMER_READ, PERM_CUSTOMER_VIEW_SENSITIVE, PERM_CUSTOMER_MARK,
    PERM_TAG_READ, PERM_TAG_WRITE,
    PERM_GROUP_READ, PERM_GROUP_MARK,
    PERM_MSG_CREATE, PERM_MSG_READ,
    PERM_STAT_READ, PERM_ALERT_READ, PERM_ALERT_CONFIG,
    PERM_TRANSFER_READ, PERM_TRANSFER_EXEC, PERM_CONTACTWAY_CONFIG,
    PERM_USER_READ, PERM_USER_WRITE,
    PERM_ROLE_READ, PERM_ROLE_WRITE,
    PERM_DBCONFIG_READ, PERM_DBCONFIG_WRITE,
    PERM_CHATARCHIVE_READ, PERM_CHATARCHIVE_VIEW_SENSITIVE, PERM_CHATARCHIVE_CONFIG,
    PERM_MOMENT_CREATE, PERM_MOMENT_READ,
    PERM_OPERLOG_READ,
    PERM_ALERTCENTER_READ, PERM_ALERTCENTER_MANAGE,
    PERM_ALERT_HANDLE,
    PERM_AUDIT_READ,
    PERM_REPORT_MANAGE,
    PERM_EXPORT_LOG_READ,
})

# admin 管理入口权限集（role_perm_design §1.2 admin 自锁三道防线）：
# - 接口层：保存 admin 权限时四个权限点必须保留（否则 400）
# - 读取层：get_role_bundle 对内置 admin 强制并入本集合（直接改库清空也仍然生效）
# - 角色层：admin 不可删除、不可停用
# 修改此集合需同步修改 app/routers/roles.py 的 400 文案
ADMIN_LOCK_PERMS = frozenset({
    PERM_USER_READ, PERM_USER_WRITE, PERM_ROLE_READ, PERM_ROLE_WRITE,
})

# 权限点目录（前端角色权限矩阵的唯一来源，role_perm_design §7.1 / PRD §3.10 R-02 单一事实来源）
# 结构：[(分组名, [(权限点编码, 中文名), ...]), ...]；分组名与中文标签取自交互原型 PERMCAT
# 新增权限点必须同时登记三处：上方常量、ALL_PERMS、本目录
PERM_GROUPS: Tuple[Tuple[str, Tuple[Tuple[str, str], ...]], ...] = (
    ("客户管理", (
        (PERM_CUSTOMER_READ, "客户列表/详情查看"),
        (PERM_CUSTOMER_MARK, "客户打标签/备注"),
        (PERM_CUSTOMER_VIEW_SENSITIVE, "敏感字段明文查看"),
    )),
    ("企业标签库", (
        (PERM_TAG_READ, "标签库查看"),
        (PERM_TAG_WRITE, "标签库新增/删除"),
    )),
    ("客户群", (
        (PERM_GROUP_READ, "客户群列表/详情"),
        (PERM_GROUP_MARK, "群标签本地维护"),
    )),
    ("触达运营", (
        (PERM_MSG_CREATE, "创建/取消群发任务"),
        (PERM_MSG_READ, "群发任务/回执查看"),
        (PERM_MOMENT_CREATE, "创建朋友圈任务/上传素材"),
        (PERM_MOMENT_READ, "朋友圈任务/回执查看"),
    )),
    ("数据统计与预警", (
        (PERM_STAT_READ, "统计看板/门店分析"),
        (PERM_OPERLOG_READ, "成员操作日志查看"),
        (PERM_ALERTCENTER_READ, "操作预警查看"),
        (PERM_ALERTCENTER_MANAGE, "操作预警处理"),
        (PERM_ALERT_READ, "预警记录查看"),
        (PERM_ALERT_CONFIG, "预警规则配置"),
        (PERM_ALERT_HANDLE, "预警处置（认领/处理/忽略）"),
    )),
    ("客户分配与获客", (
        (PERM_TRANSFER_READ, "转移记录查看"),
        (PERM_TRANSFER_EXEC, "执行客户/群转移"),
        (PERM_CONTACTWAY_CONFIG, "获客活码配置"),
    )),
    ("组织与权限", (
        (PERM_DEPT_READ, "部门/门店查看"),
        (PERM_DEPT_WRITE, "门店映射维护"),
        (PERM_MEMBER_READ, "成员列表查看"),
    )),
    ("系统管理", (
        (PERM_CONFIG_READ, "企微接入配置查看"),
        (PERM_CONFIG_WRITE, "企微接入配置写入"),
        (PERM_SYNC_READ, "同步任务查看"),
        (PERM_SYNC_TRIGGER, "同步任务触发"),
        (PERM_USER_READ, "用户管理查看"),
        (PERM_USER_WRITE, "用户管理写入"),
        (PERM_ROLE_READ, "角色权限查看"),
        (PERM_ROLE_WRITE, "角色权限配置"),
        (PERM_DBCONFIG_READ, "数据库连接查看"),
        (PERM_DBCONFIG_WRITE, "数据库连接配置"),
        (PERM_AUDIT_READ, "操作审计查看"),
        (PERM_REPORT_MANAGE, "报表订阅管理"),
        (PERM_EXPORT_LOG_READ, "导出日志查看（全员导出记录）"),
    )),
    ("会话内容存档", (
        (PERM_CHATARCHIVE_READ, "会话/消息/统计查看"),
        (PERM_CHATARCHIVE_CONFIG, "存档员工与配置"),
        (PERM_CHATARCHIVE_VIEW_SENSITIVE, "正文明文查看"),
    )),
)

# ---------------------------------------------------------------------------
# 角色定义（PRD §2.1 / §2.3）
# ---------------------------------------------------------------------------
ROLE_ADMIN = "admin"
ROLE_OPS_MANAGER = "ops_manager"
ROLE_STORE_LEADER = "store_leader"
ROLE_OPS_SPECIALIST = "ops_specialist"
ROLE_VIEWER = "viewer"
ROLE_WECOM_MEMBER = "wecom_member"

ROLE_NAMES: Dict[str, str] = {
    ROLE_ADMIN: "超级管理员",
    ROLE_OPS_MANAGER: "运营主管",
    ROLE_STORE_LEADER: "门店负责人",
    ROLE_OPS_SPECIALIST: "运营专员",
    ROLE_VIEWER: "只读访客",
    ROLE_WECOM_MEMBER: "企微成员",
}

# 数据可见域档位（PRD §2.3；W3 在 SQL 层强制注入）
DATA_SCOPES: Dict[str, str] = {
    ROLE_ADMIN: "ALL",
    ROLE_OPS_MANAGER: "SUB",
    ROLE_STORE_LEADER: "DEPT",
    ROLE_OPS_SPECIALIST: "SELF",
    ROLE_VIEWER: "SELF",
    ROLE_WECOM_MEMBER: "SELF",
}

# 角色 → 权限点映射（PRD §2.2 权限矩阵；本阶段已有功能 + wecom_member 只读集）
# system:user:* 仅 admin（角色与权限配置，其余角色一律无此权限点）
ROLE_PERMS: Dict[str, FrozenSet[str]] = {
    # 超级管理员：全部功能 + 授权/同步/角色/接入配置 + 敏感字段明文（留审计）
    ROLE_ADMIN: ALL_PERMS,
    # 运营主管：同步触发/查看（✅/✅），客户可见（SUB 行级）+ 打标签/备注 +
    # 标签库增删（PRD §2.2 新增标签 admin/ops_manager）+ 客户群读（SUB 行级），
    # 不含接入配置（❌）
    ROLE_OPS_MANAGER: frozenset({
        PERM_SYNC_READ, PERM_SYNC_TRIGGER,
        PERM_DEPT_READ, PERM_MEMBER_READ,
        PERM_CUSTOMER_READ, PERM_CUSTOMER_MARK,
        PERM_TAG_READ, PERM_TAG_WRITE,
        PERM_GROUP_READ, PERM_GROUP_MARK,
        PERM_MSG_CREATE, PERM_MSG_READ,
        PERM_STAT_READ, PERM_ALERT_READ, PERM_ALERT_CONFIG,
        PERM_OPERLOG_READ,
        PERM_ALERTCENTER_READ, PERM_ALERTCENTER_MANAGE,
        PERM_ALERT_HANDLE,
        PERM_TRANSFER_READ, PERM_TRANSFER_EXEC, PERM_CONTACTWAY_CONFIG,
        PERM_CHATARCHIVE_READ, PERM_CHATARCHIVE_CONFIG,
        PERM_MOMENT_CREATE, PERM_MOMENT_READ,
        PERM_AUDIT_READ,
        PERM_REPORT_MANAGE,
        PERM_EXPORT_LOG_READ,
    }),
    # 门店负责人：客户/组织/客户群数据（DEPT 行级）+ 打标签/备注 + 标签库查看 +
    # 群发任务创建/取消 + 任务/回执查看 + 统计看板（本门店，DEPT 行级）+
    # 预警查看（通知对象行级）；规则配置 ❌；同步任务 ❌；会话存档查看 ✅（DEPT 行级）
    ROLE_STORE_LEADER: frozenset({
        PERM_DEPT_READ, PERM_MEMBER_READ,
        PERM_CUSTOMER_READ, PERM_CUSTOMER_MARK,
        PERM_TAG_READ,
        PERM_GROUP_READ, PERM_GROUP_MARK,
        PERM_MSG_CREATE, PERM_MSG_READ,
        PERM_STAT_READ, PERM_ALERT_READ,
        PERM_OPERLOG_READ,
        PERM_TRANSFER_READ, PERM_TRANSFER_EXEC,
        PERM_CHATARCHIVE_READ,
        PERM_MOMENT_CREATE, PERM_MOMENT_READ,
    }),
    # 运营专员：客户/组织/客户群数据（SELF 行级）+ 打标签/备注 + 标签库查看 +
    # 群发任务创建/取消 + 任务/回执查看 + 统计看板（SELF 行级）+ 预警查看 +
    # 转移记录/待分配池查看（执行 ❌——SELF 域移交需主管级审批口径）
    ROLE_OPS_SPECIALIST: frozenset({
        PERM_DEPT_READ, PERM_MEMBER_READ,
        PERM_CUSTOMER_READ, PERM_CUSTOMER_MARK,
        PERM_TAG_READ,
        PERM_GROUP_READ, PERM_GROUP_MARK,
        PERM_MSG_CREATE, PERM_MSG_READ,
        PERM_STAT_READ, PERM_ALERT_READ,
        PERM_OPERLOG_READ,
        PERM_TRANSFER_READ,
        PERM_CHATARCHIVE_READ,
        PERM_MOMENT_CREATE, PERM_MOMENT_READ,
    }),
    # 只读访客：只读授权范围（SELF 行级；标签库/客户群/群发任务/统计看板/预警记录可看，
    # 打标签/备注 ❌、群发创建/取消 ❌、规则配置 ❌；会话存档查看 ✅（SELF 行级））
    ROLE_VIEWER: frozenset({
        PERM_DEPT_READ, PERM_MEMBER_READ,
        PERM_CUSTOMER_READ, PERM_TAG_READ,
        PERM_GROUP_READ,
        PERM_MSG_READ,
        PERM_STAT_READ, PERM_ALERT_READ,
        PERM_OPERLOG_READ,
        PERM_TRANSFER_READ,
        PERM_CHATARCHIVE_READ,
        PERM_MOMENT_READ,
    }),
    # 一线企微成员：只读自己名下客户与本人为群主的客户群（SELF 行级；
    # 标签库 ❌、打标签 ❌）
    ROLE_WECOM_MEMBER: frozenset({
        PERM_DEPT_READ, PERM_MEMBER_READ, PERM_CUSTOMER_READ, PERM_GROUP_READ,
    }),
}


def perms_of_role(role: str) -> FrozenSet[str]:
    """取角色**默认**权限点集合（代码常量；未知角色 → 空集，最小权限）。

    角色权限配置上线后，运行时鉴权一律经 role_service.get_role_bundle 以库内为准；
    本函数只供 seeding 默认值与表缺失/行不存在时的回退使用。
    """
    return ROLE_PERMS.get(role, frozenset())


def role_name_of(role: str) -> str:
    """取角色默认名称（回退用途；运行时名称以库内 system_role.name 为准）。"""
    return ROLE_NAMES.get(role, role)


def data_scope_of(role: str) -> str:
    """取角色默认数据可见域档位（回退用途；运行时以库内 system_role.data_scope 为准）。"""
    return DATA_SCOPES.get(role, "SELF")


# ---------------------------------------------------------------------------
# 登录态（注入到路由的 LoginUser）
# ---------------------------------------------------------------------------
@dataclass
class LoginUser:
    """当前请求的登录用户（由 require_auth 注入）。

    wecom_userid / dept_scope 供 W3 可见域计算（app/data_scope.py）使用：
    - wecom_userid：绑定的企微成员（SELF/DEPT/SUB 根部门来源之一）
    - dept_scope：本部门根企微部门 id（纯后台账号的部门归属）

    档位三个概念不可串用（role_perm_design §7.2 / §7.4）：
    - data_scope_override：账号级数据范围 ROLE/SELF/DEPT/SUB/ALL（ROLE=继承角色档位）
    - data_scope：有效配置档位（账号级档位非 ROLE 则取之，否则取角色档位）
      —— VisibleScope 据此计算，绝不能把 "ROLE" 传进 _compute_scope
    """

    user_id: int
    username: str
    role: str
    role_name: str
    data_scope: str
    perms: FrozenSet[str] = field(default_factory=frozenset)
    session_id: int = 0
    session_expires_at: Optional[datetime] = None
    wecom_userid: Optional[str] = None
    dept_scope: Optional[int] = None
    data_scope_override: str = "ROLE"

    def has_perm(self, perm: str) -> bool:
        return perm in self.perms


# ---------------------------------------------------------------------------
# 依赖注入：require_auth / require_perm
# ---------------------------------------------------------------------------
def _parse_bearer(authorization: Optional[str]) -> Optional[str]:
    """解析 Authorization: Bearer <token> 头（大小写不敏感）。"""
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        return None
    return parts[1].strip()


def build_login_user(db: Session, user: SystemUser, session_id: int = 0,
                     session_expires_at: Optional[datetime] = None) -> LoginUser:
    """由库内用户构造 LoginUser（权限/有效档位每次请求现算，不缓存）。

    供两处复用：
    - ``authenticate``：Bearer 会话校验通过后；
    - 导出下载票据：票据已绑定 user_id，无需会话即可还原同一身份口径。
    """
    from app import role_service  # 延迟导入，避免循环依赖（项目惯例）

    bundle, effective_level = role_service.resolve_login_grants(db, user)
    return LoginUser(
        user_id=user.id,
        username=user.username,
        role=user.role,
        role_name=bundle.name,
        data_scope=effective_level,                       # 有效配置档位，data_scope 据此计算
        data_scope_override=(user.data_scope_override or "ROLE"),
        perms=bundle.perms if bundle.active else frozenset(),
        session_id=session_id,
        session_expires_at=session_expires_at,
        wecom_userid=user.wecom_userid,
        dept_scope=user.dept_scope,
    )


def authenticate(db: Session, authorization: Optional[str]) -> LoginUser:
    """同步版会话校验（require_auth 的实现体）：未登录/过期/吊销 → 401。

    抽成同步函数的原因：个别端点需要在「Bearer 头」与「其它凭证（如导出下载票据）」
    之间二选一，无法用 Depends(require_auth) 表达（票据场景不能带 Authorization 头）。
    require_auth 仍保持原签名与行为，只是转调本函数。
    """
    token = _parse_bearer(authorization)
    if token is None:
        raise HTTPException(status_code=401, detail="未登录或凭证缺失，请先登录")
    session = db.execute(
        select(SystemSession).where(SystemSession.token_hash == hash_token(token))
    ).scalar_one_or_none()
    now = datetime.now()
    if session is None or session.revoked == 1 or session.expires_at <= now:
        raise HTTPException(status_code=401, detail="登录已过期或会话已吊销，请重新登录")
    user = db.get(SystemUser, session.user_id)
    if user is None or user.status != 1 or user.deleted == 1:
        raise HTTPException(status_code=401, detail="账号不可用，请联系管理员")
    # 滑动续期
    if session.expires_at - now < timedelta(seconds=SESSION_TTL_SECONDS / 2):
        session.expires_at = now + timedelta(seconds=SESSION_TTL_SECONDS)
        db.add(session)
        db.commit()
    return build_login_user(db, user, session_id=session.id,
                            session_expires_at=session.expires_at)


async def require_auth(
    request: Request,
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(default=None, description="Bearer 不透明 token"),
) -> LoginUser:
    """会话校验依赖：注入 LoginUser；未登录/过期/吊销 → 401。

    - token 仅在内存比对（库内为 SHA-256 摘要），绝不落日志
    - 剩余不足半程 TTL 时滑动续期（评估报告 §2.3.1）
    - 权限点与有效配置档位经 role_service 取库内角色数据（每次请求重新计算，会话里不存权限，
      改角色/账号数据范围后下一个请求即生效）
    """
    return authenticate(db, authorization)


def require_perm(perm: str):
    """权限校验依赖工厂：`Depends(require_perm("wecom:sync:trigger"))`。

    先经 require_auth 校验会话，再校验权限点；无权限 → 403（不泄露权限归属细节），
    并写操作审计 deny 一条（V1.0 M3：越权访问尝试留痕；延迟导入 app.audit
    防循环依赖，惯例同 require_auth 的 role_service）。
    """

    async def _dep(
        request: Request,
        login: LoginUser = Depends(require_auth),
    ) -> LoginUser:
        if not login.has_perm(perm):
            from app.audit import log_access  # 延迟导入，避免循环依赖

            log_access(request, login, "deny", perm,
                       scope=request.url.path, remark="越权访问被拒绝")
            raise HTTPException(status_code=403, detail="无操作权限，请联系管理员")
        return login

    return _dep
