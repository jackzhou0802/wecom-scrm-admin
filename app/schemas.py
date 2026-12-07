# -*- coding: utf-8 -*-
"""Pydantic v2 请求/响应模型。

安全约束（报告 §2.1.1 / 任务要求）：
- 响应中 secret 一律脱敏为 `****尾4位`，永不返回明文
- 请求中的明文 secret 只在处理瞬间存在于内存，不落日志
"""
from datetime import date, datetime
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SECRET_TYPE = Literal["contact", "app"]


def mask_secret(secret: str | None) -> Optional[str]:
    """secret 脱敏：`****尾4位`；空值返回 None；过短值返回 `****`。"""
    if not secret:
        return None
    tail = secret[-4:] if len(secret) >= 4 else ""
    return f"****{tail}"


class ConfigSaveRequest(BaseModel):
    """保存/更新配置请求。

    自建应用授权模式：首次创建时 ``app_secret`` 必填（将应用加入「客户联系 → 可调用接口的应用」后使用同一 Secret）。
    ``contact_secret`` 仅兼容旧客户端，可留空；已有配置时各 secret 留空表示保留原值。
    """

    corp_id: str = Field(..., min_length=1, max_length=64, description="企业 CorpID")
    contact_secret: Optional[str] = Field(
        default=None, max_length=255,
        description="通讯录同步 Secret（管理工具→通讯录同步；可选，留空=保留原值；未配则通讯录回退自建应用 Secret）",
    )
    app_secret: Optional[str] = Field(
        default=None, max_length=255,
        description="自建应用 Secret 明文（客户 API 用；留空=保留已配置值）",
    )
    agent_id: Optional[str] = Field(default=None, max_length=32, description="自建应用 AgentId（更新时留空=保留原值）")
    callback_token: Optional[str] = Field(
        default=None, max_length=64,
        description="企微回调 Token 明文（T4 事件接收验签用，可选；留空=保留已配置值）",
    )
    callback_aes_key: Optional[str] = Field(
        default=None, max_length=64,
        description="企微回调 EncodingAESKey 明文（43 字符，T4 事件接收解密用，可选；留空=保留已配置值）",
    )
    config_name: str = Field(default="主环境", max_length=64, description="配置名称")
    remark: Optional[str] = Field(default=None, max_length=255, description="备注")

    @field_validator("corp_id", "agent_id")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        return v.strip() if isinstance(v, str) else v


class ConfigResponse(BaseModel):
    """当前启用配置（secret 脱敏显示）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    config_name: str
    corp_id: str
    contact_secret_masked: Optional[str] = Field(description="客户联系 secret 脱敏值 ****尾4位")
    app_secret_masked: Optional[str] = Field(description="自建应用 secret 脱敏值 ****尾4位")
    callback_token_masked: Optional[str] = Field(
        default=None, description="回调 Token 脱敏值（事件接收验签凭据，未配置为 None）"
    )
    callback_aes_key_masked: Optional[str] = Field(
        default=None, description="回调 EncodingAESKey 脱敏值（事件接收解密凭据，未配置为 None）"
    )
    agent_id: Optional[str] = None
    status: int
    remark: Optional[str] = None
    update_time: datetime


class RotationItem(BaseModel):
    """最近轮换记录条目。"""

    id: int
    action: str
    secret_type: str
    operator: str
    result: str
    remark: Optional[str] = None
    create_time: datetime


class ConfigDetailResponse(BaseModel):
    """GET / 完整响应：当前启用配置 + 最近轮换记录。"""

    config: Optional[ConfigResponse] = None
    recent_rotations: List[RotationItem] = Field(default_factory=list)


class TestConnectionRequest(BaseModel):
    """连通性测试请求：留空字段回退到当前启用配置（密文解密后使用）。"""

    corp_id: Optional[str] = Field(default=None, max_length=64, description="企业 CorpID（留空=用已存配置）")
    contact_secret: Optional[str] = Field(default=None, max_length=255, description="客户联系 secret（留空=用已存配置）")
    app_secret: Optional[str] = Field(default=None, max_length=255, description="自建应用 secret（留空=用已存配置）")


class ConnectionItem(BaseModel):
    """单项连通性测试结果。"""

    name: str = Field(description="测试项名称")
    secret_type: SECRET_TYPE
    success: bool
    errcode: Optional[int] = Field(default=None, description="企微 errcode（网络异常时为 None）")
    errmsg: Optional[str] = Field(default=None, description="企微 errmsg 或本地错误信息")
    error_type: Optional[str] = Field(
        default=None, description="错误分类: auth_error / rate_limit / token_expired / network_error / unknown"
    )
    elapsed_ms: int = Field(default=0, description="耗时（毫秒）")
    skipped: bool = Field(default=False, description="该项未配置，跳过测试")


class TestConnectionResponse(BaseModel):
    corp_id: str
    items: List[ConnectionItem]
    total_elapsed_ms: int


class RotateRequest(BaseModel):
    """密钥轮换请求：传入新 secret（指定 contact 或 app 类型）。"""

    secret_type: SECRET_TYPE = Field(description="轮换的 secret 类型: contact / app")
    new_secret: str = Field(..., min_length=1, max_length=255, description="新 secret 明文")
    remark: Optional[str] = Field(default=None, max_length=255, description="备注")


class RotateResponse(BaseModel):
    """轮换结果：新启用配置（脱敏）+ 被灰度保留的旧配置 id。"""

    config: ConfigResponse
    old_config_id: int = Field(description="旧配置 id（status=0 灰度保留）")


class AuditItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    action: str
    secret_type: str
    operator: str
    client_ip: Optional[str] = None
    result: str
    remark: Optional[str] = None
    old_config_id: Optional[int] = None
    new_config_id: Optional[int] = None
    create_time: datetime


class HistoryResponse(BaseModel):
    """审计记录分页列表。"""

    total: int
    page: int
    page_size: int
    items: List[AuditItem]


# ===========================================================================
# W1 通讯录同步 + 门店映射（/api/v1/wecom/sync）
# ===========================================================================
TASK_TYPE = Literal[
    "contact", "customer", "group", "groups", "tag", "tags", "stat", "stats",
    "group_stats", "stats_backfill", "oper_log",
]
TRIGGER_TYPE = Literal["manual", "cron", "event"]
TASK_STATUS = Literal["running", "success", "partial", "failed"]
LOG_ACTION = Literal["insert", "update", "delete", "skip"]


class SyncTriggerResponse(BaseModel):
    """触发同步响应：立即返回 task_id，进度经 GET /tasks/{id} 轮询。"""

    task_id: int
    task_type: TASK_TYPE
    status: TASK_STATUS
    message: str


class SyncJobItem(BaseModel):
    """定时任务项（page-sync「定时任务」区块；状态以 DB 最近一次运行为准）。"""

    id: str = Field(description="job id（与 APScheduler 注册一致）")
    name: str
    trigger: str = Field(description="cron / interval")
    schedule: str = Field(description="周期描述（展示用）")
    run_path: str = Field(
        description="手动启动对应的触发接口路径（moment: 前缀=朋友圈 API，其余=sync API）",
    )
    next_run_time: Optional[datetime] = Field(
        default=None, description="下次运行时间（调度器未挂载/未启动时为 None）"
    )
    last_task_id: Optional[int] = Field(default=None, description="最近一次运行的任务 id")
    last_status: Optional[str] = Field(
        default=None, description="最近一次运行状态 running/success/partial/failed（无运行为 None）"
    )
    last_start_time: Optional[datetime] = None
    last_end_time: Optional[datetime] = None
    last_total: int = 0
    last_success: int = 0
    last_fail: int = 0
    running: bool = Field(default=False, description="最近一次运行是否仍在执行")


class SyncJobListResponse(BaseModel):
    """定时任务列表（静态注册清单 + DB 最近运行状态）。"""

    items: List[SyncJobItem]
    scheduler_alive: bool = Field(description="调度器是否已挂载（重启窗口期为 False）")


class KpiSnapshotResponse(BaseModel):
    """KPI 快照手动固化结果（POST /sync/kpi-snapshot，feat/v1-dashboard-audit）。"""

    stat_date: str = Field(description="统计日（T-1 或指定历史日）")
    inserted: int = Field(description="本次新建快照行数（upsert 覆盖不计数）")
    metrics: Dict[str, int] = Field(description="固化指标 {metric: value}")
    message: str = Field(description="结果提示")


class DashboardKpi(BaseModel):
    """工作台首页 KPI 卡（值来自 wecom_kpi_snapshot 最新统计日）。"""

    key: str
    label: str
    value: int


class DashboardAlertItem(BaseModel):
    """工作台首页未处理预警速览项。"""

    source: str = Field(description="moment 朋友圈预警 / operlog 操作预警")
    level: str = Field(description="high/mid")
    title: str = Field(description="预警标题（可读文案）")
    alert_date: Optional[date] = Field(default=None, description="预警数据日期")
    created_time: Optional[datetime] = Field(default=None, description="预警产生时间")


class DashboardTaskHealth(BaseModel):
    """工作台首页任务健康度。"""

    failed_today: int = Field(default=0, description="今日失败任务数")
    partial_today: int = Field(default=0, description="今日部分失败（黄色档）任务数（V1.05）")
    running: int = Field(default=0, description="当前运行中任务数")
    last_success_time: Optional[datetime] = Field(default=None, description="最近一次成功任务的结束时间")


class DashboardSummaryResponse(BaseModel):
    """工作台首页聚合响应。"""

    snapshot_date: Optional[str] = Field(default=None, description="快照统计日（无快照为 None）")
    kpis: List[DashboardKpi] = Field(description="KPI 卡（快照 5 项存量）")
    alerts: List[DashboardAlertItem] = Field(description="未处置预警 top10（w8 + moment + operlog）")
    alert_pending_total: int = Field(default=0, description="未处置预警总数（pending/claimed，三源合计；V1.05）")
    task_health: DashboardTaskHealth = Field(description="同步任务健康度")


# ---------------------------------------------------------------------------
# V1.05 FR-DQ-001：数据质量监控页（GET /data-quality/summary，复用 wecom:stat:read）
# 只展示与计数，不做自动修复（PRD §五边界）
# ---------------------------------------------------------------------------
class DQAttribution(BaseModel):
    """客户归属率（①）：有效客户占全部客户比例；未归属客户为统计盲区，本页单独计数。"""

    customer_total: int = Field(description="全部客户数（含跟进关系全部解除的失效客户）")
    customer_active: int = Field(description="有效客户数（status=1，归属口径）")
    customer_inactive: int = Field(description="失效客户数（status=0，跟进关系全部解除）")
    attribution_rate: Optional[float] = Field(default=None, description="归属率 %（无客户时为 None）")
    follow_active: int = Field(description="有效跟进关系数（客户×成员）")
    note: str = Field(description="口径说明（盲区提示）")


class DQSyncHealthItem(BaseModel):
    """同步任务健康（②）：按 SCHEDULED_JOBS_META 逐任务给最近运行 + 近 7 天成败。"""

    job_id: str = Field(description="调度 job id（与 SCHEDULED_JOBS_META 一致）")
    name: str
    trigger: str = Field(description="cron / interval")
    schedule: str = Field(description="计划描述（可读文案）")
    last_task_id: Optional[int] = Field(default=None, description="最近一次任务记录 id")
    last_status: Optional[str] = Field(default=None, description="最近一次状态（无记录为 None）")
    last_run_time: Optional[datetime] = Field(default=None, description="最近一次开始时间")
    last_success_time: Optional[datetime] = Field(default=None, description="最近一次成功结束时间")
    total_7d: int = Field(default=0, description="近 7 天运行次数")
    success_7d: int = Field(default=0, description="近 7 天成功次数")
    fail_7d: int = Field(default=0, description="近 7 天失败+部分失败次数")
    success_rate_7d: Optional[float] = Field(default=None, description="近 7 天成功率 %（无运行为 None）")


class DQSnapshotCoverage(BaseModel):
    """KPI 快照覆盖（③）：wecom_kpi_snapshot 全司维度按日覆盖情况（联动 FR-SNAP-001）。"""

    first_date: Optional[str] = Field(default=None, description="最早固化统计日（无快照为 None）")
    latest_date: Optional[str] = Field(default=None, description="最新固化统计日")
    days_covered: int = Field(default=0, description="已固化统计日天数")
    expected_days: int = Field(default=0, description="自首日起应覆盖天数（T-1 截止）")
    missing_dates: List[str] = Field(default_factory=list, description="缺失统计日列表（最多 15 个）")
    missing_total: int = Field(default=0, description="缺失天数合计")
    coverage_rate: Optional[float] = Field(default=None, description="覆盖率 %（无快照为 None）")


class DQFullTaskItem(BaseModel):
    """全量任务完成度（④）：各全量同步 task_type 最近一次手动运行状态。"""

    task_type: str
    label: str = Field(description="可读名称（如 客户群全量）")
    task_id: Optional[int] = Field(default=None, description="最近一次任务记录 id（从未运行为 None）")
    status: Optional[str] = Field(default=None)
    total: Optional[int] = Field(default=None)
    success: Optional[int] = Field(default=None)
    fail: Optional[int] = Field(default=None)
    start_time: Optional[datetime] = Field(default=None)
    end_time: Optional[datetime] = Field(default=None)


class DQFieldMissingItem(BaseModel):
    """关键字段缺失率单项（⑤，字段清单待 TBD-05 拍板，初版三项）。"""

    key: str
    label: str
    missing: int = Field(description="缺失行数")
    total: int = Field(description="统计基数行数")
    rate: Optional[float] = Field(default=None, description="缺失率 %（基数为 0 时为 None）")


class DQFieldMissing(BaseModel):
    """关键字段缺失率汇总（初版三项：客户昵称 / 企微备注 / 标签）。"""

    items: List[DQFieldMissingItem]
    note: str = Field(description="字段清单待 TBD-05 拍板说明")


class DataQualitySummaryResponse(BaseModel):
    """数据质量监控页聚合响应（一页五块，只展示与计数）。"""

    generated_at: datetime = Field(description="数据生成时间")
    attribution: DQAttribution = Field(description="①客户归属率")
    sync_health: List[DQSyncHealthItem] = Field(description="②同步任务健康")
    snapshot_coverage: DQSnapshotCoverage = Field(description="③KPI 快照覆盖")
    full_tasks: List[DQFullTaskItem] = Field(description="④全量任务完成度")
    field_missing: DQFieldMissing = Field(description="⑤关键字段缺失率")


class AuditLogItem(BaseModel):
    """操作审计台账项（wecom_audit_log，只追加不可删改；V1.0 M3）。"""

    id: int
    user_id: int = Field(description="操作人 system_user.id")
    username: str = Field(description="操作人用户名快照（避免 join）")
    action: str = Field(description="动作：view/export/deny/trigger")
    action_label: str = Field(description="动作中文名（未知动作原样返回）")
    target: Optional[str] = Field(default=None, description="目标：页面 id/数据集编码/权限点")
    scope: Optional[str] = Field(default=None, description="范围/查询参数摘要（脱敏）")
    client_ip: Optional[str] = Field(default=None, description="来源 IP")
    user_agent: Optional[str] = Field(default=None, description="User-Agent")
    remark: Optional[str] = None
    create_time: Optional[datetime] = Field(default=None, description="操作时间")


class AuditLogListResponse(BaseModel):
    """审计台账分页响应（GET /audit/logs）。"""

    total: int
    page: int
    page_size: int
    items: List[AuditLogItem]


class SyncTaskItem(BaseModel):
    """同步任务列表项。"""

    id: int
    task_type: str
    trigger_type: str
    status: str
    total: int
    success: int
    fail: int
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    elapsed_seconds: Optional[int] = Field(default=None, description="耗时（秒）")
    progress: Optional[int] = Field(default=None, description="进度百分比 0-100（running 时计算）")
    remark: Optional[str] = None
    create_time: datetime


class SyncTaskDetail(SyncTaskItem):
    """任务详情（含日志条数）。"""

    logs_total: int = 0


class SyncTaskListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[SyncTaskItem]


class SyncLogItem(BaseModel):
    """对象级同步日志。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    sync_task_id: int
    object_type: str
    object_key: str
    action: str
    status: int
    error_code: Optional[str] = None
    error_msg: Optional[str] = None
    sync_time: Optional[datetime] = None


class SyncLogListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[SyncLogItem]


class DepartmentItem(BaseModel):
    """部门（含门店映射字段）。"""

    id: int
    wecom_dept_id: int
    name: str
    parent_id: Optional[int] = None
    wecom_parent_id: Optional[int] = None
    order_no: int = 0
    is_store: int = 0
    store_name: Optional[str] = None
    status: int = 1
    sync_time: Optional[datetime] = None
    member_count: int = Field(default=0, description="在职成员数（主部门+兼任合计）")


class DepartmentNode(DepartmentItem):
    """部门树节点。"""

    children: List["DepartmentNode"] = Field(default_factory=list)


class DepartmentTreeResponse(BaseModel):
    items: List[DepartmentNode]


class DepartmentListResponse(BaseModel):
    """门店映射平铺列表。"""

    items: List[DepartmentItem]


class StoreMappingUpdateRequest(BaseModel):
    """门店映射维护请求（is_store / store_name 为本地维护字段）。"""

    department_id: int = Field(..., description="本地部门 id")
    # strict：拒绝 lax 模式下 "yes"/"1"/null 等被静默转布尔的输入（E6b 修复）
    is_store: bool = Field(..., strict=True, description="是否门店节点")
    store_name: Optional[str] = Field(
        default=None, max_length=128, description="门店名称（is_store=true 且留空时默认取部门名）"
    )

    @field_validator("store_name")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        return v.strip() if isinstance(v, str) and v.strip() else None


class StoreMappingUpdateResponse(BaseModel):
    """门店映射更新结果。"""

    id: int
    wecom_dept_id: int
    name: str
    is_store: int
    store_name: Optional[str] = None
    update_time: Optional[datetime] = None


def mask_mobile(mobile: Optional[str]) -> Optional[str]:
    """手机号脱敏：保留前 3 后 4（不足 7 位整体遮蔽）。"""
    if not mobile:
        return None
    if len(mobile) < 7:
        return "****"
    return f"{mobile[:3]}****{mobile[-4:]}"


class MemberItem(BaseModel):
    """成员列表项（mobile 脱敏）。"""

    id: int
    wecom_userid: str
    name: str
    mobile_masked: Optional[str] = None
    position: Optional[str] = None
    is_leader: int = 0
    department_id: Optional[int] = None
    department_names: List[str] = Field(default_factory=list)
    status: int = 1
    sync_time: Optional[datetime] = None


class MemberListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[MemberItem]


# ===========================================================================
# W2 登录鉴权（/api/v1/auth）
# ===========================================================================
class LoginRequest(BaseModel):
    """登录请求。错误提示统一「用户名或密码错误」，不区分账号存在性。"""

    username: str = Field(..., min_length=1, max_length=64, description="用户名")
    password: str = Field(..., min_length=1, max_length=128, description="密码")

    @field_validator("username")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip() if isinstance(v, str) else v


class UserInfo(BaseModel):
    """当前用户信息（不含密码哈希等敏感字段）。

    档位三个概念不可串用（role_perm_design §3.4.3 / §7.4）：
    - data_scope：有效配置档位（账号级非 ROLE 则取之，否则取角色档位）
    - data_scope_override：账号级数据范围 ROLE/SELF/DEPT/SUB/ALL（新增）
    - data_scope_effective：经「DEPT/SUB 无部门归属按 SELF 兜底」后的实际生效档位（新增）
    """

    id: int
    username: str
    role: str
    role_name: str
    wecom_userid: Optional[str] = None
    data_scope: str = Field(description="有效配置档位: ALL/SUB/DEPT/SELF")
    data_scope_override: str = Field(default="ROLE", description="账号级数据范围: ROLE/SELF/DEPT/SUB/ALL")
    data_scope_effective: str = Field(default="SELF", description="实际生效档位: ALL/SUB/DEPT/SELF（DEPT/SUB 无部门归属按 SELF 兜底）")


class LoginResponse(BaseModel):
    """登录成功：不透明 token（仅内存/客户端会话持有）+ 用户信息 + 权限点列表。"""

    token: str = Field(description="不透明 token（Bearer 方式携带）")
    user: UserInfo
    perms: List[str] = Field(default_factory=list)


class MeResponse(BaseModel):
    """当前登录态。"""

    user: UserInfo
    perms: List[str] = Field(default_factory=list)
    session_expires_at: Optional[datetime] = None


class PasswordChangeRequest(BaseModel):
    """修改自己密码：改后吊销该用户全部会话。"""

    old_password: str = Field(..., min_length=1, max_length=128, description="旧密码")
    new_password: str = Field(..., min_length=8, max_length=64, description="新密码（8-64 位）")


class MessageResponse(BaseModel):
    """通用消息响应。"""

    message: str


# ===========================================================================
# W3 用户管理（/api/v1/auth/users，仅 admin）+ 行级数据权限
# ===========================================================================
# 角色权限配置（PRD §3.10；role_perm_design §3.4）：角色不再限定六值枚举，
# role 改为「格式校验（pattern）+ 库内存在且启用（路由层 422）」
ROLE_CODE_PATTERN = r"^[a-z][a-z0-9_]{1,31}$"
SCOPE_LEVEL = Literal["SELF", "DEPT", "SUB", "ALL"]
SCOPE_OVERRIDE = Literal["ROLE", "SELF", "DEPT", "SUB", "ALL"]


class UserItem(BaseModel):
    """用户管理列表项（不含密码哈希）。dept_scope 为企微部门 id（本部门根）。

    - data_scope：有效配置档位（账号级为 ROLE 时与改造前的「角色档位」取值一致）
    - data_scope_override / data_scope_effective：账号级数据范围 / 实际生效档位（新增字段）
    """

    id: int
    username: str
    role: str = Field(description="角色编码（内置六角色或自定义角色）")
    role_name: str
    wecom_userid: Optional[str] = None
    dept_scope: Optional[int] = Field(default=None, description="本部门根企微部门 id（DEPT/SUB 可见域）")
    data_scope: str = Field(description="有效配置档位: ALL/SUB/DEPT/SELF")
    data_scope_override: str = Field(default="ROLE", description="账号级数据范围: ROLE/SELF/DEPT/SUB/ALL")
    data_scope_effective: str = Field(default="SELF", description="实际生效档位: ALL/SUB/DEPT/SELF（DEPT/SUB 无部门归属按 SELF 兜底）")
    status: int = 1
    remark: Optional[str] = None
    create_time: datetime
    update_time: Optional[datetime] = None


class UserListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[UserItem]


class UserCreateRequest(BaseModel):
    """创建后台用户（admin 专用；密码 8-64 位，PBKDF2 哈希落库）。"""

    username: str = Field(..., min_length=2, max_length=64, description="登录用户名（唯一）")
    password: str = Field(..., min_length=8, max_length=64, description="初始密码（8-64 位）")
    role: str = Field(..., pattern=ROLE_CODE_PATTERN, max_length=32, description="角色编码")
    data_scope_override: SCOPE_OVERRIDE = Field(default="ROLE", description="账号级数据范围（默认 ROLE 继承角色档位）")
    wecom_userid: Optional[str] = Field(default=None, max_length=64, description="关联企微成员 userid（可空）")
    dept_scope: Optional[int] = Field(default=None, description="本部门根企微部门 id（可空）")
    remark: Optional[str] = Field(default=None, max_length=255)

    @field_validator("username")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip() if isinstance(v, str) else v
        return v


class UserUpdateRequest(BaseModel):
    """更新用户（角色/数据范围/dept_scope/状态/企微绑定/备注）。

    语义：字段未出现在请求体 = 不修改；出现且为 null = 清空（wecom_userid/dept_scope/remark，
    以及 data_scope_override=null 表示恢复为 ROLE 继承角色档位）；
    role/status 出现且为 null 视为非法（422 由类型系统先行拦截）。
    """

    role: Optional[str] = Field(default=None, pattern=ROLE_CODE_PATTERN, max_length=32, description="角色编码")
    data_scope_override: Optional[SCOPE_OVERRIDE] = Field(
        default=None, description="账号级数据范围（null=恢复 ROLE 继承角色档位）"
    )
    status: Optional[int] = Field(default=None, ge=0, le=1, description="1 启用 / 0 停用")
    wecom_userid: Optional[str] = Field(default=None, max_length=64)
    dept_scope: Optional[int] = Field(default=None, description="本部门根企微部门 id（null=清空）")
    remark: Optional[str] = Field(default=None, max_length=255)

    @field_validator("wecom_userid")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        return v.strip() if isinstance(v, str) and v.strip() else None


class UserResetPasswordRequest(BaseModel):
    """管理员重置用户密码（重置后吊销该用户全部会话）。"""

    new_password: str = Field(..., min_length=8, max_length=64, description="新密码（8-64 位）")


class RoleOption(BaseModel):
    """用户管理页角色下拉项（仅启用且未删除的角色）。"""

    code: str
    name: str
    data_scope: str = Field(description="角色档位: SELF/DEPT/SUB/ALL")


class RoleOptionsResponse(BaseModel):
    items: List[RoleOption]


# ===========================================================================
# 角色权限配置（/api/v1/auth/roles，仅 admin；PRD §3.10；role_perm_design §3.4.1）
# ===========================================================================
class RoleItem(BaseModel):
    """角色列表项（不分页，一次全量返回）。"""

    code: str
    name: str
    data_scope: str = Field(description="角色档位: SELF/DEPT/SUB/ALL")
    perm_count: int = Field(description="权限点数量")
    builtin: bool = Field(description="是否内置角色")
    status: int = Field(description="1 启用 / 0 停用")
    user_count: int = Field(description="引用该角色的账号数")
    remark: Optional[str] = None
    update_time: Optional[datetime] = None


class RoleListResponse(BaseModel):
    items: List[RoleItem]


class PermItem(BaseModel):
    code: str
    name: str


class PermGroup(BaseModel):
    group: str
    perms: List[PermItem]


class PermCatalogResponse(BaseModel):
    """权限点目录（前端角色权限矩阵的唯一来源，单一事实来源）。"""

    total: int
    groups: List[PermGroup]


class RoleDetail(RoleItem):
    perms: List[str] = Field(default_factory=list)


class RoleCreateRequest(BaseModel):
    """创建自定义角色：编码创建后不可改，软删后不可复用。"""

    code: str = Field(..., pattern=ROLE_CODE_PATTERN, description="角色编码 ^[a-z][a-z0-9_]{1,31}$")
    name: str = Field(..., min_length=2, max_length=32, description="角色名称")
    data_scope: SCOPE_LEVEL = "SELF"
    remark: Optional[str] = Field(default=None, max_length=255)
    perms: List[str] = Field(default_factory=list, description="权限点编码列表（可选，默认空集）")

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        return v.strip() if isinstance(v, str) else v


class RoleUpdateRequest(BaseModel):
    """更新角色（字段未出现=不改）。

    perms 出现即整表替换，[] 表示清空；status 仅 0/1。
    """

    name: Optional[str] = Field(default=None, min_length=2, max_length=32)
    data_scope: Optional[SCOPE_LEVEL] = None
    perms: Optional[List[str]] = None
    status: Optional[int] = Field(default=None, ge=0, le=1)
    remark: Optional[str] = Field(default=None, max_length=255)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: Optional[str]) -> Optional[str]:
        return v.strip() if isinstance(v, str) else v


# ===========================================================================
# W4 客户同步 + 客户列表/详情（/api/v1/wecom/customers）
# ===========================================================================
def mask_unionid(unionid: Optional[str]) -> Optional[str]:
    """unionid 脱敏：`un****尾4位`；空值 None；过短整体遮蔽（PRD §2.3）。"""
    if not unionid:
        return None
    if len(unionid) < 8:
        return "****"
    return f"un****{unionid[-4:]}"


class CustomerFollowBrief(BaseModel):
    """列表行的跟进成员简要信息。"""

    wecom_userid: str
    member_name: str = ""
    follow_state: Optional[str] = None
    store_name: Optional[str] = None


class CustomerTagItem(BaseModel):
    """客户标签（tag_id 维度；tag_name 由 W5 标签库解析，未同步时 None → 前端回退 tag_id）。"""

    tag_id: str
    tag_name: Optional[str] = None


class CustomerLiveTagItem(BaseModel):
    """客户标签名称（92114 单客户详情 type=2 个人 / type=3 规则组的 tag_name）。

    规则组标签库接口不可调用，名称只从客户详情读取。规则组标签不存规则组名称
    （group_name 空）；个人标签（type=2）带分组名。企业标签（type=1）走企业标签库。
    """

    tag_type: int = Field(default=3, description="2 个人标签 / 3 规则组标签")
    group_name: Optional[str] = Field(default=None, description="个人标签分组名（tag_type=2）；规则组标签为空")
    tag_name: str
    tag_id: Optional[str] = Field(default=None, description="92114 type=3 有 tag_id；本展示只使用 tag_name")


class CustomerItem(BaseModel):
    """客户列表项（unionid 脱敏；标签名解析依赖 W5 标签库，本阶段返回标签数与 tag_id）。"""

    external_userid: str
    name: Optional[str] = None
    avatar: Optional[str] = None
    type: Optional[int] = None
    gender: Optional[int] = None
    unionid_masked: Optional[str] = None
    corp_name: Optional[str] = None
    add_way: Optional[int] = None
    add_time: Optional[datetime] = Field(default=None, description="最早跟进关系的添加时间")
    wecom_remark: Optional[str] = Field(default=None, description="主跟进成员（最早跟进关系）的企微备注")
    follow_count: int = 0
    tag_count: int = 0
    tag_ids: List[str] = Field(default_factory=list)
    tags: List[CustomerTagItem] = Field(default_factory=list, description="标签（tag_name 经 W5 标签库解析，未同步回退 tag_id）")
    follows: List[CustomerFollowBrief] = Field(default_factory=list)
    rule_tags: List[CustomerLiveTagItem] = Field(default_factory=list, description="规则组标签名称（W41 落库缓存，type=3 的 tag_name，按名称去重；未同步/无标签为空）")
    personal_tags: List[CustomerLiveTagItem] = Field(default_factory=list, description="个人标签（W43 落库缓存，type=2，带分组名，按 分组+名称 去重；未同步/无标签为空）")
    store_names: List[str] = Field(default_factory=list)
    status: int = 1
    sync_time: Optional[datetime] = None


class CustomerListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[CustomerItem]


class CustomerFollowItem(BaseModel):
    """客户详情的跟进成员明细。"""

    wecom_userid: str
    member_name: str = ""
    follow_state: Optional[str] = None
    add_way: Optional[int] = None
    add_time: Optional[datetime] = None
    wecom_remark: Optional[str] = None
    oper_userid: Optional[str] = None
    tag_ids: List[str] = Field(default_factory=list)
    tags: List[CustomerTagItem] = Field(default_factory=list, description="标签（tag_name 经 W5 标签库解析，未同步回退 tag_id）")
    live_tags: List[CustomerLiveTagItem] = Field(default_factory=list, description="该跟进人的客户标签（W41/W43：type=2 个人 / type=3 规则组，tag_type 区分；企微不可达时为空）")
    status: int = 1
    sync_time: Optional[datetime] = None


class CustomerDetail(BaseModel):
    """客户详情：基础信息 + 跟进成员 + 标签（unionid 脱敏；admin 可查明文并留审计）。"""

    external_userid: str
    name: Optional[str] = None
    avatar: Optional[str] = None
    type: Optional[int] = None
    gender: Optional[int] = None
    unionid_masked: Optional[str] = None
    corp_name: Optional[str] = None
    corp_full_name: Optional[str] = None
    add_way: Optional[int] = None
    local_remark: Optional[str] = None
    add_time: Optional[datetime] = None
    follows: List[CustomerFollowItem] = Field(default_factory=list)
    tags: List[CustomerTagItem] = Field(default_factory=list)
    store_names: List[str] = Field(default_factory=list)
    status: int = 1
    sync_time: Optional[datetime] = None


class CustomerFollowListResponse(BaseModel):
    total: int
    items: List[CustomerFollowItem]


class RevealUnionidResponse(BaseModel):
    """敏感字段明文查看结果（仅 admin + 审计；PRD §2.3）。"""

    external_userid: str
    unionid: Optional[str] = None


# ===========================================================================
# W5：企业标签库 + 客户打标签 + 本地备注
# ===========================================================================
class CorpTagItem(BaseModel):
    """企业标签库条目（含规则组标签 type=3，前端标注且不可本地创建）。"""

    tag_id: str
    tag_name: str
    group_id: Optional[str] = None
    group_name: Optional[str] = None
    tag_type: int = Field(default=1, description="1 企业标签 / 3 规则组标签")
    status: int = 1
    sync_time: Optional[datetime] = None
    customer_cnt: int = Field(default=0, description="打上该标签的有效客户数（去重）。未带 with_usage 时为 0")
    pct: float = Field(default=0, description="占当前筛选基数的百分比，保留 1 位")


class CorpTagListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    total_customers: int = Field(default=0, description="占比分母。全部=有效客户；指定门店=该门店有效客户")
    tagged_customers: int = Field(default=0, description="当前范围内至少有一条客户标签的有效客户数")
    untagged_customers: int = Field(default=0, description="当前范围内未打标的有效客户数")
    coverage_rate: float = Field(default=0, description="打标覆盖率 %，保留 1 位")
    orphans: List["TagStat"] = Field(default_factory=list, description="有客户但企业标签库和规则组标签目录都没有的标签，最多 50 条")
    orphan_cnt: int = Field(default=0, description="孤儿标签总数")
    rule_tags: List["TagStat"] = Field(default_factory=list, description="规则组标签。名称来自已落库目录。选门店后人数为 0 的不返回")
    items: List[CorpTagItem]


class CorpTagCreateRequest(BaseModel):
    """新建企业标签（add_corp_tag 写回企微；PRD C-05：只允许企业标签 type=1）。

    企业微信限制（官方文档 92117）：标签名最长 30 字；标签必须归属标签组，group_id 必填。
    """

    tag_name: str = Field(min_length=2, max_length=30, description="标签名（2-30 字，企业微信上限）")
    group_id: Optional[str] = Field(default=None, max_length=64, description="归属的已有标签组 id（必填，缺失由路由返回 400 说明；企业微信不支持独立标签）")


class CorpTagCreateResponse(BaseModel):
    tag_id: str
    tag_name: str
    group_id: Optional[str] = None
    group_name: Optional[str] = None
    tag_type: int = 1
    message: str = "标签已写回企业微信并回显"


class CorpTagDeleteResponse(BaseModel):
    tag_id: str
    message: str = "标签已在企业微信删除，本地已软删"


class TagStoreOption(BaseModel):
    """标签库门店筛选项（本地部门 id，名称优先用门店名）。"""

    id: int
    name: str


class TagStoreOptionsResponse(BaseModel):
    items: List[TagStoreOption]


class TagStat(BaseModel):
    """标签维度打标统计（FR-SEG-001）。"""

    tag_id: str
    tag_name: str = Field(default="", description="标签名（孤儿标签为空串）")
    group_name: Optional[str] = None
    customer_cnt: int = Field(description="打标有效客户数（去重）")
    pct: float = Field(description="占有效客户基数 %（保留 1 位）")


CorpTagListResponse.model_rebuild()


class TagGroupStat(BaseModel):
    """标签组维度统计（组内 tags 按客户数降序，cap top）。"""

    group_id: Optional[str] = None
    group_name: str
    tag_cnt: int = Field(description="组内命中标签数")
    customer_cnt_sum: int = Field(description="组内标签客户数合计（同一客户多标签会重复计数，仅排序用）")
    tags: List[TagStat]


class TagAnalysisResponse(BaseModel):
    """标签分布分析响应（总部视角，企业级口径，与标签库一致不做行级裁剪）。"""

    total_customers: int = Field(description="有效客户基数（wecom_customer.status=1）")
    tagged_customers: int = Field(description="≥1 个标签的去重有效客户数")
    untagged_customers: int = Field(description="未打标有效客户数")
    coverage_rate: float = Field(description="打标覆盖率 %（本地维护侧口径，与企微侧不可互校）")
    groups: List[TagGroupStat] = Field(description="标签组分布（组间按客户数合计降序）")
    orphans: List[TagStat] = Field(default_factory=list, description="孤儿标签（分布命中但标签库已删/未同步）")
    orphan_cnt: int = Field(default=0, description="孤儿标签总数（提示标签库同步缺口）")


class CustomerMarkTagRequest(BaseModel):
    """客户打标签（mark_tag 写回企微；接口清单 §3.3 约束）。

    - wecom_userid：跟进成员（external_userid 必须是其外部联系人，路由层校验跟进关系）
    - add_tag / remove_tag：企业标签 id 列表；两者不可同时为空（422）
    """

    wecom_userid: str = Field(min_length=1, max_length=64)
    add_tag: List[str] = Field(default_factory=list, max_length=100)
    remove_tag: List[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def _check_not_both_empty(self) -> "CustomerMarkTagRequest":
        add_tag = [t for t in self.add_tag if t and t.strip()]
        remove_tag = [t for t in self.remove_tag if t and t.strip()]
        if not add_tag and not remove_tag:
            raise ValueError("add_tag 与 remove_tag 不可同时为空")
        return self


class CustomerMarkTagResultItem(BaseModel):
    """逐项打标结果（部分失败可重试提示）。"""

    tag_id: str
    action: str = Field(description="add / remove")
    status: str = Field(description="success 成功 / skipped 已跳过（幂等）/ failed 失败")
    errcode: Optional[int] = None
    errmsg: Optional[str] = None


class CustomerMarkTagResponse(BaseModel):
    external_userid: str
    results: List[CustomerMarkTagResultItem] = Field(default_factory=list)
    success_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    message: str = "打标签完成"


class CustomerRemarkRequest(BaseModel):
    """客户本地备注（PRD C-03：≤500 字，不写回企微）。"""

    wecom_userid: str = Field(min_length=1, max_length=64, description="跟进成员（行级校验用）")
    remark: str = Field(default="", max_length=500, description="备注文本；空串=清空本地备注")


class CustomerRemarkResponse(BaseModel):
    external_userid: str
    remark: Optional[str] = None
    message: str = "本地备注已保存（不写回企业微信）"


# ===========================================================================
# W6：客户群同步 + 群列表/详情（/api/v1/wecom/groups）
# ===========================================================================
class GroupItem(BaseModel):
    """客户群列表项（行级按群主 ∈ 可见成员过滤；群主名批量解析）。"""

    chat_id: str
    name: Optional[str] = None
    owner: str
    owner_name: str = ""
    member_count: int = 0
    create_time: Optional[datetime] = None
    status: int = 1
    sync_time: Optional[datetime] = None
    # 所属门店（群主归属部门沿部门树上溯最近 is_store=1 节点；群主无门店归属时均 None）
    store_dept_id: Optional[int] = Field(default=None, description="所属门店部门本地 id（主门店）")
    store_name: Optional[str] = Field(default=None, description="所属门店名（群主跨多门店时顿号拼接）")
    tags: List[str] = Field(default=[], description="群本地标签（G-01，本地维护）")


class GroupTagsSetRequest(BaseModel):
    """群标签整体替换（G-01）：tags 即该群标签全集；空列表 = 清空。"""

    tags: List[str] = Field(default_factory=list, description="标签名列表（去重由服务端收口）")


class GroupTagsSetResponse(BaseModel):
    chat_id: str
    tags: List[str] = Field(default_factory=list)


class GroupListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[GroupItem]


class GroupStoreOption(BaseModel):
    """客户群「所属门店」筛选选项（仅含当前账号可见范围内有群的门店）。"""

    dept_id: int = Field(description="门店部门本地 id（作 store_dept_id 筛选值）")
    name: str = Field(description="门店名（store_name 优先，回退部门名）")
    group_count: int = Field(default=0, description="该门店下正常状态的可见群数")


class GroupStoreOptionsResponse(BaseModel):
    """客户群「所属门店」筛选选项响应。"""

    items: List[GroupStoreOption] = Field(default_factory=list)


class GroupMemberItem(BaseModel):
    """群成员明细（member_type 标注内部/外部身份；外部 unionid 脱敏展示）。"""

    member_userid: str
    member_type: int = Field(default=1, description="1 企业成员 / 2 外部联系人")
    member_name: Optional[str] = None
    unionid_masked: Optional[str] = None
    join_time: Optional[datetime] = None
    status: int = 1


class GroupDetail(BaseModel):
    """客户群详情：基础信息 + 成员列表（内部成员名解析 / 外部客户名回查）。"""

    chat_id: str
    name: Optional[str] = None
    owner: str
    owner_name: str = ""
    notice: Optional[str] = None
    member_count: int = 0
    create_time: Optional[datetime] = None
    status: int = 1
    sync_time: Optional[datetime] = None
    members: List[GroupMemberItem] = Field(default_factory=list)


# ===========================================================================
# W7：批量群发任务 + 发送回执（/api/v1/wecom/msg-tasks）
# ===========================================================================
MSG_CHAT_TYPE = Literal["single", "group"]
MSG_TARGET_TYPE = Literal["all", "tag", "specify"]
MSG_TASK_STATUS = Literal[
    "created", "confirming", "done", "partial", "canceled", "failed"
]

# 群发接口约束（接口清单 §3.5 / §五速查）
MSG_TEXT_BYTE_LIMIT = 4000        # 文本 ≤4000 字节（UTF-8）
MSG_ATTACHMENT_LIMIT = 9          # 附件 ≤9 个
MSG_CHAT_LIMIT = 2000             # chat_id_list ≤2000
MSG_EXTERNAL_LIMIT = 10000        # external_userid ≤1万
MSG_SENDER_LIMIT = 100            # 发送成员上限（本地口径，防误传全量名单）


class MsgAttachment(BaseModel):
    """附件条目（msgtype + 各类型专属字段；extra=allow 联调透传）。

    image: {img_key}; link: {title, desc, url, pic_url};
    miniprogram: {title, pic_media_id, page}; video/file: {media_id}
    """

    model_config = ConfigDict(extra="allow")

    msgtype: Literal["image", "link", "miniprogram", "video", "file"]


class MsgTaskCreateRequest(BaseModel):
    """创建群发任务请求（PRD M-02）。

    圈选互斥（服务端双保险，422）：
    - chat_type=single：target_type=specify → external_userids 必填非空（≤1万）；
      target_type=tag → tag_filter 必填；target_type=all → 不带目标圈选
    - chat_type=group：target_type=specify → chat_ids 必填非空（≤2000）；
      group 仅支持 tag/specify/all 圈选同上，且 sender_userids 必须恰好 1 人
      （add_msg_template 的 sender 为单一成员，接口清单 §3.5）
    - text 与 attachments 不可同时为空；text ≤4000 字节；附件 ≤9
    """

    task_name: str = Field(..., min_length=1, max_length=64, description="任务名称")
    chat_type: MSG_CHAT_TYPE = Field(..., description="single 发客户 / group 发客户群")
    target_type: MSG_TARGET_TYPE = Field(..., description="圈选方式：all 全部 / tag 标签 / specify 指定")
    tag_filter: Optional[List[List[str]]] = Field(
        default=None,
        description="标签组列表 [[tag_id,...],...]：组内 OR、组间 AND（target_type=tag 必填）",
    )
    external_userids: List[str] = Field(
        default_factory=list, max_length=MSG_EXTERNAL_LIMIT,
        description="指定客户 external_userid（single+specify）",
    )
    chat_ids: List[str] = Field(
        default_factory=list, max_length=MSG_CHAT_LIMIT,
        description="指定客户群 chat_id（group+specify）",
    )
    sender_userids: List[str] = Field(
        ..., min_length=1, max_length=MSG_SENDER_LIMIT, description="发送成员 userid 列表"
    )
    allow_select: bool = Field(default=True, description="是否允许成员自行选择客户发送")
    text: Optional[str] = Field(default=None, description="文本内容（≤4000 字节）")
    attachments: List[MsgAttachment] = Field(
        default_factory=list, max_length=MSG_ATTACHMENT_LIMIT, description="附件（≤9 个）"
    )
    force: bool = Field(
        default=False, description="频控风险确认（超限 409 后携 true 重试创建，risk_noted=1）"
    )

    @field_validator("task_name", "text")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("external_userids", "chat_ids", "sender_userids", "tag_filter")
    @classmethod
    def _dedup(cls, v):
        """列表去重去空（圈选/发送成员重复传入按一元计）。"""
        if v is None:
            return None
        if isinstance(v, list):
            return [x for x in v if x is not None and str(x).strip()]
        return v

    @model_validator(mode="after")
    def _check_target_and_content(self) -> "MsgTaskCreateRequest":
        # ---- 圈选互斥（QA W7 S1-P2 修复：全组合矩阵，多余字段一律 422 而非静默忽略）----
        # 矩阵：target_type ∈ {specify, tag, all} × chat_type ∈ {single, group}
        # × 圈选字段 ∈ {tag_filter, external_userids, chat_ids}——target_type 与圈选
        # 字段一一对应，任何「并存」或「缺失」组合都显式拒绝（触达操作误派发不可逆，
        # 意图歧义不可接受，绝不让多余字段被静默忽略后按另一意图派发）
        if self.chat_type == "single" and self.chat_ids:
            raise ValueError("chat_type=single 不可指定 chat_ids（圈选互斥）")
        if self.chat_type == "group" and self.external_userids:
            raise ValueError("chat_type=group 不可指定 external_userids（圈选互斥）")
        if self.target_type == "specify":
            if self.tag_filter:
                raise ValueError("target_type=specify 不可指定 tag_filter（圈选互斥）")
            if self.chat_type == "single" and not self.external_userids:
                raise ValueError("target_type=specify 需提供 external_userids")
            if self.chat_type == "group" and not self.chat_ids:
                raise ValueError("target_type=specify 需提供 chat_ids")
        elif self.target_type == "tag":
            # S1-P2：single+tag+external_userids 曾被静默忽略（按标签派发）——不可接受
            if self.external_userids:
                raise ValueError("target_type=tag 不可指定 external_userids（圈选互斥）")
            if self.chat_ids:
                raise ValueError("target_type=tag 不可指定 chat_ids（圈选互斥）")
            if not self.tag_filter:
                raise ValueError("target_type=tag 需提供 tag_filter")
        else:  # all：全部客户/群，由企微侧圈选，本地不得携带任何圈选字段
            if self.tag_filter:
                raise ValueError("target_type=all 不可指定 tag_filter（圈选互斥）")
            if self.external_userids:
                raise ValueError("target_type=all 不可指定 external_userids（圈选互斥）")
            if self.chat_ids:
                raise ValueError("target_type=all 不可指定 chat_ids（圈选互斥）")
        # 内容互斥 + 上限（服务端双保险：前端拦截后仍强校验）
        text_bytes = len((self.text or "").encode("utf-8"))
        if not (self.text or "").strip() and not self.attachments:
            raise ValueError("text 与 attachments 不可同时为空")
        if text_bytes > MSG_TEXT_BYTE_LIMIT:
            raise ValueError(f"文本内容超限：{text_bytes} 字节 > 上限 {MSG_TEXT_BYTE_LIMIT} 字节")
        if len(self.attachments) > MSG_ATTACHMENT_LIMIT:
            raise ValueError(f"附件数量超限：{len(self.attachments)} > 上限 {MSG_ATTACHMENT_LIMIT}")
        if self.chat_type == "group" and len(self.sender_userids) != 1:
            raise ValueError("chat_type=group 的发送成员必须恰好 1 人（add_msg_template sender 为单一成员）")
        if self.target_type == "specify" and self.chat_type == "single" and len(self.external_userids) > MSG_EXTERNAL_LIMIT:
            raise ValueError(f"指定客户数超限：{len(self.external_userids)} > 上限 {MSG_EXTERNAL_LIMIT}")
        if self.target_type == "specify" and self.chat_type == "group" and len(self.chat_ids) > MSG_CHAT_LIMIT:
            raise ValueError(f"指定客户群数超限：{len(self.chat_ids)} > 上限 {MSG_CHAT_LIMIT}")
        return self


class MsgTaskItem(BaseModel):
    """群发任务列表项（行级：创建者=本人或可见域内成员；admin 全量）。"""

    id: int
    task_name: str
    msgid: Optional[str] = None
    chat_type: str
    target_type: str
    status: str
    fail_errcode: Optional[int] = None
    fail_errmsg: Optional[str] = None
    target_count: int = 0
    sender_count: int = 0
    risk_noted: bool = False
    creator_name: str = ""
    cancel_time: Optional[datetime] = None
    last_receipt_time: Optional[datetime] = None
    create_time: datetime


class MsgTaskListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[MsgTaskItem]


class MsgMemberStatusItem(BaseModel):
    """成员发送状态（回执表 wecom_msg_receipt 聚合行）。"""

    member_userid: str
    member_name: str = ""
    send_status: int = Field(default=0, description="0 待发送 / 1 已发送 / 2-4 失败态")
    send_time: Optional[datetime] = None
    touch_count: int = Field(default=0, description="该成员触达客户/群数（send_state=1 的明细行数）")


class MsgTaskStats(BaseModel):
    """三要素统计（PRD M-04：已发送成员数 / 触达客户数 / 未发送成员）。"""

    total_members: int = 0
    sent_members: int = 0
    failed_members: int = 0
    pending_members: int = 0
    touched_customers: int = 0


class MsgTaskDetail(BaseModel):
    """群发任务详情：配置 + 三要素统计 + 成员状态表。"""

    id: int
    task_name: str
    msgid: Optional[str] = None
    chat_type: str
    target_type: str
    tag_filter: Optional[list] = None
    external_userids: List[str] = Field(default_factory=list)
    chat_ids: List[str] = Field(default_factory=list)
    sender_userids: List[str] = Field(default_factory=list)
    allow_select: bool = True
    text: Optional[str] = None
    attachments: List[dict] = Field(default_factory=list)
    status: str
    fail_errcode: Optional[int] = None
    fail_errmsg: Optional[str] = None
    target_count: int = 0
    risk_noted: bool = False
    creator_name: str = ""
    cancel_time: Optional[datetime] = None
    create_time: datetime
    stats: MsgTaskStats = Field(default_factory=MsgTaskStats)
    members: List[MsgMemberStatusItem] = Field(default_factory=list)


class MsgTaskCreateResponse(MsgTaskItem):
    """创建结果：企微调用失败也落库（status=failed + errcode/errmsg 可查）。"""

    risk_confirmed: bool = Field(default=False, description="是否经频控风险确认（force）创建")
    message: str = ""


class MsgSendResultItem(BaseModel):
    """触达明细行（wecom_msg_send_detail）：可追溯客户/群 + 企微原始状态码。"""

    member_userid: str
    member_name: str = ""
    external_userid: Optional[str] = None
    customer_name: Optional[str] = None
    chat_id: Optional[str] = None
    group_name: Optional[str] = None
    send_state: int = Field(default=0, description="0 待发送 / 1 已发送 / 2-4 失败态")
    send_time: Optional[datetime] = None


class MsgSendResultListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[MsgSendResultItem]


class MsgRiskDetail(BaseModel):
    """频控风险提示（409 响应体）。"""

    limit: int = Field(description="当月频控上限（=当月天数）")
    over_limit_count: int = Field(description="超限目标数")
    over_limit_samples: List[str] = Field(default_factory=list, description="超限目标样例（≤10 个）")
    message: str = ""


class MsgRefreshResponse(BaseModel):
    """手动刷新回执结果。"""

    id: int
    status: str
    message: str = ""


# ===========================================================================
# W8：数据统计与预警（/api/v1/wecom/stats + /api/v1/wecom/alert-rules + /alerts）
# ===========================================================================
ALERT_METRIC = Literal["new_contact", "negative_feedback"]
ALERT_DIMENSION = Literal["store", "member"]
ALERT_COMPARE = Literal[">=", "<="]
ALERT_PERIOD = Literal["day", "n_days"]
# 趋势查询天数上限（企微 180 天保留 → 本地持久化历史即解决方案）
TREND_DAYS_LIMIT = 180


class StatOverviewResponse(BaseModel):
    """运营统计指标卡片（PRD S-01）。

    数据来源（口径固化）：
    - customer_total：被可见成员跟进的有效客户数，按客户去重（W4 口径；同一客户被多个
      成员添加只算 1 个）
    - follow_total：有效跟进关系数 = wecom_customer_follow 有效行数（客户 × 跟进成员，
      不去重；与企业微信「客户联系」统计按关系链计算的口径一致）
    - today_new / yesterday_new：本地真实新增口径（wecom_customer_follow，add_time 落在
      当日/昨日且 add_way∈1..16 主动添加；2026-12-04 起官方 new_contact_cnt 因混入
      继承/分配且不可剔除而不再用于展示）
    - today_loss：wecom_stat_daily 当日聚合（行级=可见成员）
    - today_data_ready：今日官方数据是否已出。企业微信行为统计次日才出数——日内/次日
      05:00 定时入库后，今日聚合恒为全 0，此时 today_loss 不代表真实值，前端显示
      「待更新」并改用昨日口径（全企业口径判定，不受可见域影响）。today_new 为本地
      实时口径，不受该标记影响
    - yesterday_loss：昨日官方聚合；mom_*_prev：昨日 vs 前日环比
    - today_new_local / today_new_sync_time / mom_new_local：今日新增的本地实时口径
      （跟进关系 add_time 落在今日且 add_way∈1..16；企业微信次日才出今日数，卡片日内
      优先展示该值）。流失无本地口径，仍只展示官方昨日值
    - total_loss：wecom_stat_daily 全期 negative_feedback_cnt 累计（本地持久化历史）
    """

    stat_date: date
    customer_total: int = 0
    follow_total: int = Field(
        default=0,
        description="有效跟进关系数（客户×跟进成员，不去重；同企业微信客户统计关系链口径）",
    )
    today_new: int = Field(
        default=0,
        description="今日新增（本地口径：add_time 落在今日且 add_way∈1..16 的跟进关系行数）",
    )
    today_loss: int = 0
    total_loss: int = 0
    today_data_ready: bool = Field(
        default=True,
        description="今日官方数据是否已出（false=企业微信尚未出今日数，today_loss 为未出数占位 0；today_new 为本地口径不受影响）",
    )
    today_new_local: Optional[int] = Field(
        default=None,
        description="今日新增（本地实时口径）：跟进关系 add_time 落在今日且 add_way∈1..16（主动添加）的行数，随客户增量每 4 小时刷新；None=未统计",
    )
    today_new_sync_time: Optional[datetime] = Field(
        default=None, description="本地今日新增对应的最近一次成功客户增量同步结束时间"
    )
    mom_new_local: Optional[float] = Field(
        default=None, description="本地今日新增较昨日新增（本地口径）的环比（%；今日为进行中）"
    )
    yesterday_new: int = Field(
        default=0, description="昨日新增（本地口径：add_way∈1..16 主动添加）"
    )
    yesterday_loss: int = 0
    mom_new_prev: Optional[float] = Field(default=None, description="昨日新增较前日环比（%）")
    mom_loss_prev: Optional[float] = Field(default=None, description="昨日流失较前日环比（%）")
    trend_new: List[int] = Field(default_factory=list, description="近 N 日每日新增序列")
    trend_loss: List[int] = Field(default_factory=list, description="近 N 日每日删除/拉黑序列")
    trend_dates: List[date] = Field(default_factory=list, description="近 N 日日期序列")
    mom_new: Optional[float] = Field(default=None, description="今日新增环比（%，昨 0 今日>0 为 None）")
    mom_loss: Optional[float] = Field(default=None, description="今日流失环比（%）")


class TrendPoint(BaseModel):
    """趋势序列单日点（新增 vs 删除/拉黑，含环比）。

    new_contact_cnt 为本地口径（add_way∈1..16 主动添加），negative_feedback_cnt 为官方口径。
    """

    stat_date: date
    new_contact_cnt: int = 0
    negative_feedback_cnt: int = 0
    mom_new: Optional[float] = None
    mom_loss: Optional[float] = None


class StatTrendResponse(BaseModel):
    """近 N 天趋势（默认 30，≤180；支持门店/成员下钻，与可见域交集）。"""

    days: int
    start_date: date
    end_date: date
    points: List[TrendPoint]
    store_dept_id: Optional[int] = None
    member_userid: Optional[str] = None


class StoreLossItem(BaseModel):
    """门店流失看板行（PRD S-02：成员→部门→门店映射聚合）。"""

    store_dept_id: int
    store_name: str = ""
    today_new: int = Field(
        default=0, description="今日新增（本地口径：add_way∈1..16 主动添加；不依赖官方出数）"
    )
    today_loss: int = 0
    total_loss: int = 0
    mom_loss: Optional[float] = Field(default=None, description="当日流失环比（%，今日 vs 昨日）")
    # 2026-11-26 补充：企业微信行为统计次日才出数，日内 today_loss 恒为 0，
    # 页面以「昨日 vs 前日」作为当日可比口径；下列字段给出两天的原始值与环比。
    # 2026-12-04：新增三项（today/yesterday/prev_new）已切本地口径，交接/分配不计。
    yesterday_new: int = Field(default=0, description="昨日新增（本地口径：add_way∈1..16）")
    yesterday_loss: int = Field(default=0, description="昨日流失")
    prev_new: int = Field(default=0, description="前日新增（本地口径：add_way∈1..16）")
    prev_loss: int = Field(default=0, description="前日流失")
    mom_loss_prev: Optional[float] = Field(default=None, description="昨日流失环比（%，昨日 vs 前日）")
    mom_new: Optional[float] = Field(default=None, description="当日新增环比（%，今日 vs 昨日）")
    mom_new_prev: Optional[float] = Field(default=None, description="昨日新增环比（%，昨日 vs 前日）")


class StoreLossResponse(BaseModel):
    stat_date: date
    today_data_ready: bool = Field(
        default=True,
        description="今日官方数据是否已出（企业微信次日更新；False 时 today_loss 为 0 不代表真实为 0；today_new 为本地口径不受影响）",
    )
    items: List[StoreLossItem]


class StoreBenchItem(BaseModel):
    """门店横比行（FR-BENCH-001）：窗口 [T-N, T-1] 四域区间合计。"""

    store_dept_id: int
    store_name: str = ""
    # 客户域（新增=本地跟进关系表窗口合计；其余=wecom_stat_daily 窗口合计）
    new_contact_cnt: int = Field(
        default=0, description="窗口新增客户数（本地口径：add_way∈1..16 主动添加，交接/分配不计）"
    )
    loss_cnt: int = 0
    net_cnt: int = Field(default=0, description="窗口净增 = 新增 - 流失")
    total_loss: int = Field(default=0, description="全期累计流失（无日期边界）")
    mom_new: Optional[float] = Field(default=None, description="窗口新增环比 %（vs 上一等长窗口）")
    mom_loss: Optional[float] = Field(default=None, description="窗口流失环比 %")
    # 沟通域
    chat_cnt: int = 0
    message_cnt: int = 0
    reply_percentage: Optional[float] = Field(default=None, description="窗口平均回复率 %（无数据为 None）")
    # 群域（wecom_group_stat_daily 日增量列窗口合计）
    group_new_cnt: int = Field(default=0, description="窗口新增客户群数")
    group_new_member_cnt: int = Field(default=0, description="窗口新增群人数")
    mom_group_new: Optional[float] = None
    mom_group_member: Optional[float] = None
    # 朋友圈域（wecom_moment_store_daily 窗口合计）
    moment_delivered_cnt: int = Field(default=0, description="客户送达人次")
    moment_visible_cnt: int = Field(default=0, description="客户可见人次")
    deliver_rate: Optional[float] = Field(default=None, description="送达率 %（可见 0 → None）")


class StoreBenchResponse(BaseModel):
    """门店横比响应：items 已按排序口径排列（首行=排名 1，None 恒置尾）。"""

    days: int
    start_date: date
    end_date: date
    items: List[StoreBenchItem]


class StoreDailyTrendPoint(BaseModel):
    """门店单日趋势点（近 N 日窗口，供前端迷你折线/环比徽章）。"""

    stat_date: date
    new_contact: int = Field(
        default=0, description="当日新增客户数（本地口径：add_way∈1..16 主动添加）"
    )
    negative_feedback: int = 0
    msg_total: int = 0
    active_members: int = 0
    new_chat: int = 0
    new_member: int = 0
    group_total: int = 0
    member_total: int = 0
    active_groups: int = 0


class StoreDailyItem(BaseModel):
    """门店分析分区行（T-1 单日快照：成员行为 + 客户群两张日统计表按门店聚合）。

    两表均带冗余 store_dept_id（同步时按部门树上溯 is_store=1 解析），门店维度
    直接 GROUP BY，查询期不 join 部门树；行级可见域与 /overview、/store-loss 同源。
    """

    store_dept_id: Optional[int] = Field(
        default=None, description="门店本地部门 id（NULL=未归属门店，前端置底展示）"
    )
    store_name: str = ""
    # —— 客户维度（新增=本地跟进关系表聚合；其余=wecom_stat_daily 当日聚合）——
    new_contact: int = Field(
        default=0,
        description="当日新增客户数（本地口径，关系链合计：add_way∈1..16 主动添加，交接/分配不计）",
    )
    negative_feedback: int = Field(default=0, description="当日客户删除/拉黑次数合计")
    chat_cnt: int = Field(default=0, description="当日聊天总数合计")
    message_cnt: int = Field(default=0, description="当日消息总数合计")
    reply_percentage: Optional[float] = Field(
        default=None, description="平均回复率（%，按成员日行 AVG，NULL 行忽略）"
    )
    active_members: int = Field(
        default=0, description="当日有聊天行为的成员数（chat_cnt>0 的成员行数）"
    )
    # —— 群维度（wecom_group_stat_daily 当日聚合）——
    group_total: int = Field(default=0, description="客户群总数（期末快照合计）")
    new_chat: int = Field(default=0, description="当日新增客户群数合计")
    new_member: int = Field(default=0, description="当日客户群新增群人数合计")
    member_total: int = Field(default=0, description="群总人数（期末快照合计）")
    msg_total: int = Field(default=0, description="当日群消息总数合计")
    active_groups: int = Field(
        default=0, description="有发过消息的群数（期末累计口径，chat_has_msg 合计）"
    )
    # —— 客户存量快照（跟进关系表实时聚合；仅单店模式返回，与日期区间无关）——
    follow_total: int = Field(
        default=0, description="客户关系总数（有效跟进关系数，截至最近同步）"
    )
    customer_total: int = Field(
        default=0, description="纯客户数（该店成员去重客户数，截至最近同步）"
    )
    # —— 区间环比（range 模式：区间合计 vs 上一等长周期；day 模式为 None）——
    mom_new_contact: Optional[float] = Field(default=None, description="新增客户区间环比 %")
    mom_negative_feedback: Optional[float] = Field(default=None, description="删除/拉黑区间环比 %")
    mom_new_chat: Optional[float] = Field(default=None, description="新增群数区间环比 %")
    mom_new_member: Optional[float] = Field(default=None, description="新增群人数区间环比 %")
    mom_msg_total: Optional[float] = Field(default=None, description="群消息数区间环比 %")
    mom_active_members: Optional[float] = Field(default=None, description="活跃成员区间环比 %")
    # —— 近 N 日趋势（升序，末点=stat_date；缺日补 0）——
    trend: List[StoreDailyTrendPoint] = Field(
        default=[], description="近 trend_days 日趋势点（升序），前端画迷你折线与环比"
    )


class StoreDailyResponse(BaseModel):
    stat_date: date = Field(description="本次返回数据对应的统计日（range 模式=快照末日）")
    latest_date: date = Field(description="最近有数据的统计日（前端缺省提示用）")
    mode: str = Field(default="day", description="day=单日快照 / range=区间聚合")
    start_date: Optional[date] = Field(default=None, description="区间起点（range 模式）")
    end_date: Optional[date] = Field(default=None, description="区间终点（range 模式）")
    items: List[StoreDailyItem]


class MemberRankItem(BaseModel):
    """成员排行行（按新增/流失/回复率排序）。

    new_contact_cnt 为本地口径（add_way∈1..16 主动添加），其余指标为官方口径。
    """

    member_userid: str
    member_name: str = ""
    store_name: str = ""
    new_contact_cnt: int = Field(
        default=0, description="新增客户数（本地口径：add_way∈1..16 主动添加，交接/分配不计）"
    )
    negative_feedback_cnt: int = 0
    chat_cnt: int = 0
    message_cnt: int = 0
    reply_percentage: Optional[float] = None
    avg_reply_time: Optional[int] = None


class MemberRankResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[MemberRankItem]


class LossDetailItem(BaseModel):
    """客户流失明细行（PRD S-03）。

    数据源：wecom_follow_loss_event 解除事件流水（每次 1→0 追加一行）。
    loss_type 三态（0025，2026-12-07 落库判定，不再读取时现算）：
    - 「内部交接」transfer：客户当前仍被其他成员以 add_way∈{201,202} 有效持有；
    - 「员工删除客户」employee_delete：同成员 oper_type=2 删除日志昵称+时间窗匹配；
    - 「未判定」unknown：两类证据都无。**不等于客户删除/拉黑员工**——企微侧
      externalcontact/list 对客户删除/拉黑仍返回关系、详情无删除标识，官方仅给
      成员级 negative_feedback_cnt 聚合，无法生成客户级标识，故不做伪标识。
    match_confidence / match_detail 给出判定依据，供业务侧判断可信度。
    """

    external_userid: str
    customer_name: Optional[str] = None
    member_userid: str
    member_name: str = ""
    store_name: Optional[str] = None
    loss_type: str = "未判定"
    loss_type_code: str = "unknown"
    match_confidence: Optional[str] = None
    match_detail: Optional[str] = None
    loss_date: Optional[datetime] = None
    follow_state: Optional[str] = None
    add_time: Optional[datetime] = None


class LossDetailResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[LossDetailItem]


# ===========================================================================
# W11：客户群数据统计（/api/v1/wecom/stats/group-*，group_stat_design §7）
# ===========================================================================
GROUP_RANK_ORDER = Literal["new_chat", "chat_total", "new_member", "msg", "active"]
BACKFILL_OBJECT = Literal["member", "group"]


class GroupStatOverviewResponse(BaseModel):
    """客户群指标卡片（设计 §7 / §8.3，数据源 wecom_group_stat_daily）。

    - 群总数（期末）：区间最后一日 chat_total 求和（截至当天口径的快照）
    - 新增群数 / 新增群人数 / 群消息总数：区间合计
    - 活跃群数：区间内每日 chat_has_msg 合计的日均值（四舍五入）
    - 环比：本区间 vs 上一等长区间（无基期 → None，前端展示「新增」）
    - 日期范围为 [start, end] 闭区间，end 默认昨日（T-1 口径，当日拉不到）
    """

    stat_date: date = Field(description="区间截止日（T-1 口径，默认昨日）")
    start_date: date
    end_date: date
    store_dept_id: Optional[int] = None
    chat_total: int = 0
    new_chat_cnt: int = 0
    new_member_cnt: int = 0
    msg_total: int = 0
    active_chat_cnt: int = Field(default=0, description="区间内日均有消息群数")
    mom_new_chat: Optional[float] = None
    mom_new_member: Optional[float] = None
    trend_dates: List[date] = Field(default_factory=list, description="近 N 日日期序列")
    trend_new_chat: List[int] = Field(default_factory=list, description="每日新增群数序列")
    trend_new_member: List[int] = Field(default_factory=list, description="每日新增群人数序列")
    trend_msg_total: List[int] = Field(default_factory=list, description="每日群消息总数序列")


class GroupTrendPoint(BaseModel):
    """客户群趋势单日点（新增群/新增群人数/消息数，含环比）。"""

    stat_date: date
    new_chat_cnt: int = 0
    new_member_cnt: int = 0
    msg_total: int = 0
    mom_new_chat: Optional[float] = None
    mom_msg: Optional[float] = None


class GroupStoreTrendItem(BaseModel):
    """门店维度区间合计行（门店对比横向条形图数据源）。"""

    store_dept_id: int
    store_name: str = ""
    new_chat_cnt: int = 0
    new_member_cnt: int = 0
    msg_total: int = 0


class GroupTrendResponse(BaseModel):
    """客户群日趋势（≤180 天）+ 门店维度序列（设计 §7 / §8.3）。

    - points：每日新增群数 / 新增群人数 / 消息总数 + 环比（vs 前一日）
    - stores：区间内各门店合计（仅可见门店；已选具体门店时为空——
      单门店无对比意义，前端隐藏对比区）
    """

    days: int
    start_date: date
    end_date: date
    store_dept_id: Optional[int] = None
    points: List[GroupTrendPoint] = Field(default_factory=list)
    stores: List[GroupStoreTrendItem] = Field(default_factory=list)


class GroupOwnerRankItem(BaseModel):
    """群主排行行（按新增群数/群总数/群人数/消息数排序，设计 §8.3）。"""

    owner_userid: str
    owner_name: str = ""
    store_name: str = ""
    chat_total: int = Field(default=0, description="区间期末群总数（chat_max）")
    new_chat_cnt: int = 0
    new_member_cnt: int = 0
    msg_total: int = 0
    active_chat_cnt: int = Field(default=0, description="区间期末活跃群数（chat_has_msg）")


class GroupOwnerRankResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[GroupOwnerRankItem]


class StatsBackfillRequest(BaseModel):
    """统计历史数据初始化回填触发请求（group_stat_design §7.1）。

    - object：member（92132 成员统计）/ group（92133 群统计）；
      ⚠️ member 回填受 92132 多成员调用粒度验证（T10）拍板约束
    - days：回填天数（1~180；默认 180，企微侧仅保留 180 天）
    - end_date：截止日（默认昨日——T-1 口径，当日数据拉不到）
    """

    object: BACKFILL_OBJECT = Field(default="group", description="回填对象 member/group")
    days: int = Field(default=180, ge=1, le=180, description="回填天数（≤180）")
    end_date: Optional[date] = Field(default=None, description="截止日（默认昨日）")


class AlertRuleCreateRequest(BaseModel):
    """创建/更新预警规则（PRD S-04）。

    - stat_period=n_days 时 stat_period_n 必填（2-180）
    - scope：dimension=store → 门店本地部门 id 列表；member → 成员 userid 列表；
      空/None = 全部生效范围
    - notify_targets：后台用户名列表（'*'=全员）
    """

    rule_name: str = Field(..., min_length=1, max_length=64, description="规则名称")
    metric: ALERT_METRIC = Field(..., description="指标：new_contact / negative_feedback")
    dimension: ALERT_DIMENSION = Field(..., description="维度：store / member")
    threshold: int = Field(..., ge=0, le=10**9, description="阈值")
    compare: ALERT_COMPARE = Field(default=">=", description="比较方向 >= / <=")
    stat_period: ALERT_PERIOD = Field(default="day", description="统计周期：day / n_days")
    stat_period_n: Optional[int] = Field(
        default=None, ge=2, le=180, description="近 N 日（stat_period=n_days 必填）"
    )
    scope: Optional[List[str]] = Field(
        default=None, max_length=500, description="生效范围（维度对应 id/userid 列表，空=全部）"
    )
    notify_targets: List[str] = Field(
        default_factory=list, max_length=100, description="通知对象（后台用户名列表）"
    )
    status: int = Field(default=1, ge=0, le=1, description="1 启用 / 0 停用（停用不评估）")

    @field_validator("rule_name")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("规则名不可为空")
        return v

    @model_validator(mode="after")
    def _check_period(self) -> "AlertRuleCreateRequest":
        if self.stat_period == "n_days" and not self.stat_period_n:
            raise ValueError("stat_period=n_days 需提供 stat_period_n（近 N 日，2-180）")
        return self


class AlertRuleItem(BaseModel):
    """预警规则列表/详情项（scope/notify_targets 解析为数组）。"""

    id: int
    rule_name: str
    metric: str
    dimension: str
    threshold: int
    compare: str
    stat_period: str
    stat_period_n: Optional[int] = None
    scope: Optional[List[str]] = None
    notify_targets: List[str] = Field(default_factory=list)
    status: int = 1
    creator_name: str = ""
    create_time: datetime
    update_time: Optional[datetime] = None


class AlertRuleListResponse(BaseModel):
    total: int
    items: List[AlertRuleItem]


class AlertRecordItem(BaseModel):
    """预警记录项（站内通知；未处理=未读）。"""

    id: int
    alert_rule_id: int
    rule_name: str
    metric: Optional[str] = None
    dimension: Optional[str] = None
    threshold: Optional[int] = None
    compare: Optional[str] = None
    period_key: str = "day"
    hit_value: int
    hit_date: date
    dimension_key: str
    dimension_name: str = ""
    status: int = Field(default=0, description="0 待处置 / 1 已处理 / 2 已忽略 / 3 已认领（V1.05 四态）")
    handle_time: Optional[datetime] = None
    handle_user: Optional[str] = None
    handle_note: Optional[str] = Field(default=None, description="处置说明（忽略必填原因）")
    create_time: datetime


class AlertRecordListResponse(BaseModel):
    total: int
    unread: int = Field(default=0, description="未处理（未读）数")
    page: int
    page_size: int
    items: List[AlertRecordItem]


class AlertRecordHandleRequest(BaseModel):
    """预警记录处置（V1.05 四态；映射见 app/alert_disposition.py）。"""

    status: int = Field(default=1, ge=0, le=3, description="1 已处理 / 2 已忽略（note 必填）/ 3 已认领 / 0 重置待处置")
    note: Optional[str] = Field(default=None, max_length=255, description="处置说明（status=2 必填）")


class AlertEvaluateResponse(BaseModel):
    """手动评估结果。"""

    created: int = Field(default=0, description="新生成的预警记录数（去重后）")
    stat_date: date
    message: str = ""


# ---------------------------------------------------------------------------
# W9 客户分配/转移 + 获客自动化（渠道活码）
# ---------------------------------------------------------------------------
TRANSFER_RECORD_STATUS = Literal["pending", "done", "failed"]
TRANSFER_TYPE = Literal["customer", "group"]


class ResignedMemberItem(BaseModel):
    """离职成员（待分配来源）。"""

    from_userid: str = Field(description="离职成员 userid")
    from_name: str = Field(default="", description="离职成员姓名")
    customer_count: int = Field(default=0, description="待分配客户数")
    group_count: int = Field(default=0, description="待转移客户群数")


class PendingCustomerItem(BaseModel):
    """待分配客户行：离职成员名下的有效跟进关系。"""

    external_userid: str
    customer_name: Optional[str] = None
    from_userid: str = Field(description="离职成员 userid")
    from_name: str = Field(default="", description="离职成员姓名")


class PendingGroupItem(BaseModel):
    """待转移客户群行：离职成员为群主的有效群。"""

    chat_id: str
    group_name: Optional[str] = None
    member_count: int = Field(default=0)
    from_userid: str = Field(description="离职群主 userid")
    from_name: str = Field(default="", description="离职群主姓名")


class PendingPoolResponse(BaseModel):
    """待分配池（本地口径：wecom_member.status=0 的离职成员及其名下客户/群）。"""

    resigned_members: List[ResignedMemberItem] = Field(default_factory=list)
    customers: List[PendingCustomerItem] = Field(default_factory=list)
    groups: List[PendingGroupItem] = Field(default_factory=list)
    total: int = Field(default=0, description="待分配项总数（客户 + 群）")


class TransferGapItem(BaseModel):
    """离职成员交接缺口行（按待继承总量降序，top 20）。"""

    from_userid: str
    from_name: str = ""
    customer_count: int = Field(default=0, description="名下有效跟进关系行数（待继承客户）")
    group_count: int = Field(default=0, description="名下有效群数（待继承群）")
    pending_total: int = Field(default=0, description="待继承总量 = 客户 + 群")


class SubscriptionItem(BaseModel):
    """报表订阅行（FR-REPORT-001）。"""

    id: int
    name: str
    report_type: str
    schedule_type: str
    schedule_time: str = Field(description="发送时刻 HH:MM（本地时区）")
    recipients: List[str] = Field(description="收件邮箱列表（已解析去重）")
    enabled: bool
    last_run_time: Optional[datetime] = None
    last_run_status: Optional[str] = Field(default=None, description="success / failed")
    last_run_msg: Optional[str] = Field(default=None, description="最近发送结果说明")


class SubscriptionSaveRequest(BaseModel):
    """订阅新建/修改请求（服务端收口：类型枚举/时刻范围/收件箱格式/名称唯一）。"""

    name: str = Field(min_length=1, max_length=64, description="订阅名称（唯一）")
    report_type: str = Field(default="daily_kpi", description="报表类型（本期仅 daily_kpi）")
    schedule_type: str = Field(default="daily", description="daily 每日 / weekly 每周一")
    schedule_hour: int = Field(default=9, ge=0, le=23)
    schedule_minute: int = Field(default=0, ge=0, le=59)
    recipients: str = Field(min_length=3, description="收件邮箱（逗号/分号分隔）")
    enabled: bool = Field(default=True)


class SubscriptionListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[SubscriptionItem]


class SubscriptionSendTestResponse(BaseModel):
    success: bool
    message: str = Field(description="发送结果说明（不含凭据）")


class TransferSummaryResponse(BaseModel):
    """离职继承监控总览（FR-OFF-001：待继承存量 + 处置速度 + 缺口榜）。"""

    resigned_member_cnt: int = Field(description="离职成员数（通讯录快照 status=0，发现滞后于实际离职）")
    pending_customer_cnt: int = Field(description="待继承客户数（离职成员名下 status=1 跟进关系行）")
    pending_group_cnt: int = Field(description="待继承群数")
    pending_total: int = Field(description="待继承总量 = 客户 + 群")
    done_customer_30d: int = Field(description="近 30 天客户继承完成数（status=done，受理中不计）")
    done_group_30d: int = Field(description="近 30 天客户群转移完成数")
    gaps: List[TransferGapItem] = Field(default_factory=list, description="离职成员缺口榜（降序 top 20）")


class TransferCustomerRequest(BaseModel):
    """客户分配/在职转接请求（离职分配与在职转接共用参数结构）。"""

    from_userid: str = Field(..., min_length=1, max_length=64, description="原成员 userid")
    to_userid: str = Field(..., min_length=1, max_length=64, description="接替成员 userid")
    external_userids: List[str] = Field(
        ..., min_length=1, max_length=1000, description="客户 external_userid 列表（≤1000）"
    )
    transfer_success_msg: Optional[str] = Field(
        default=None, max_length=200, description="接替成功后发给客户的开场白（可选）"
    )

    @field_validator("from_userid", "to_userid")
    @classmethod
    def _strip_uid(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("userid 不可为空")
        return v


class TransferResultItem(BaseModel):
    """逐客户转移结果（status 口径：success/skipped/failed，同 W5 打标签）。"""

    external_userid: str
    status: Literal["success", "skipped", "failed"] = "failed"
    errcode: Optional[int] = Field(default=None, description="企微逐客户 errcode（0/81051=成功）")
    errmsg: Optional[str] = Field(default=None, description="失败原因（本地校验或企微返回）")
    local_action: Optional[str] = Field(
        default=None, description="本地即时更新动作：rewritten 改写跟进行 / released 解除原跟进行 / none"
    )


class TransferCustomerResponse(BaseModel):
    """客户分配/在职转接响应（部分成功 → 200 + 逐项结果，全失败 → 502）。"""

    from_userid: str
    to_userid: str
    results: List[TransferResultItem] = Field(default_factory=list)
    success_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    message: str = ""


class TransferGroupRequest(BaseModel):
    """客户群转移请求。"""

    from_userid: str = Field(..., min_length=1, max_length=64, description="原群主 userid")
    new_owner: str = Field(..., min_length=1, max_length=64, description="新群主 userid")
    chat_ids: List[str] = Field(..., min_length=1, max_length=100, description="客户群 chat_id 列表（≤100）")


class TransferGroupResultItem(BaseModel):
    """逐群转移结果（企微 failed_chat_list 语义：不在列表 = 成功）。"""

    chat_id: str
    status: Literal["success", "skipped", "failed"] = "failed"
    errmsg: Optional[str] = Field(default=None, description="失败原因（本地校验或企微返回）")


class TransferGroupResponse(BaseModel):
    """客户群转移响应（部分成功 → 200 + 逐项结果，全失败 → 502）。"""

    from_userid: str
    new_owner: str
    results: List[TransferGroupResultItem] = Field(default_factory=list)
    success_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    message: str = ""


class TransferRecordItem(BaseModel):
    """客户/群转移记录行。"""

    id: int
    transfer_type: str = Field(description="customer / group")
    external_userid: str = Field(default="", description="客户 id（customer 记录）")
    chat_id: str = Field(default="", description="群 id（group 记录）")
    from_userid: str
    to_userid: str
    status: str = Field(description="pending / done / failed")
    err_code: Optional[int] = None
    err_msg: Optional[str] = None
    sync_time: Optional[datetime] = None
    create_time: datetime


class TransferRecordListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[TransferRecordItem]


class ContactWayCreateRequest(BaseModel):
    """创建渠道活码（写回企微 add_contact_way）。"""

    way_name: str = Field(..., min_length=1, max_length=64, description="活码名称（存企微 remark 字段）")
    way_type: Literal[1, 2] = Field(default=1, description="1 单人 / 2 多人")
    scene: Literal[1, 2] = Field(default=1, description="1 单聊 / 2 群聊")
    user: List[str] = Field(..., min_length=1, max_length=100, description="使用成员 userid 列表")
    skip_verify: bool = Field(default=True, description="免验证添加")
    state: Optional[str] = Field(default=None, max_length=64, description="渠道标记（统计回流用）")
    auto_tag_ids: Optional[List[str]] = Field(
        default=None, max_length=20, description="扫码自动打标签的企业标签 id 列表（可选）"
    )

    @field_validator("way_name")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("活码名称不可为空")
        return v


class ContactWayUpdateRequest(BaseModel):
    """修改渠道活码（写回企微 update_contact_way，全量字段提交）。"""

    way_name: str = Field(..., min_length=1, max_length=64, description="活码名称")
    way_type: Literal[1, 2] = Field(default=1, description="1 单人 / 2 多人")
    scene: Literal[1, 2] = Field(default=1, description="1 单聊 / 2 群聊")
    user: List[str] = Field(..., min_length=1, max_length=100, description="使用成员 userid 列表")
    skip_verify: bool = Field(default=True, description="免验证添加")
    state: Optional[str] = Field(default=None, max_length=64, description="渠道标记")
    auto_tag_ids: Optional[List[str]] = Field(
        default=None, max_length=20, description="扫码自动打标签的企业标签 id 列表（可选）"
    )


class ContactWayItem(BaseModel):
    """渠道活码行（本地表回显）。"""

    id: int
    config_id: str
    way_name: str
    way_type: int
    scene: int
    user: List[str] = Field(default_factory=list)
    state: Optional[str] = None
    skip_verify: int = 1
    auto_tag_ids: List[str] = Field(default_factory=list)
    qr_code_url: Optional[str] = None
    status: int = 1
    creator_name: str = ""
    create_time: datetime
    update_time: Optional[datetime] = None


class ContactWayListResponse(BaseModel):
    total: int
    items: List[ContactWayItem]


class ContactWayCreateResponse(BaseModel):
    """创建成功响应（含企微二维码链接回显）。"""

    id: int
    config_id: str
    way_name: str
    qr_code_url: Optional[str] = None
    message: str = "渠道活码创建成功"


# ---------------------------------------------------------------------------
# W10 数据库连接配置（w10_design.md §四；密码响应只给 ****，绝不回明文/密文）
# ---------------------------------------------------------------------------
class DbConfigSaveRequest(BaseModel):
    """新建/更新数据库连接配置。id 为空=新建；密码留空=保留原密文。"""

    id: Optional[int] = Field(default=None, description="配置 id（空=新建）")
    config_name: str = Field(..., min_length=1, max_length=64, description="配置名称")
    db_type: Literal["mysql"] = Field(default="mysql", description="数据库类型（MySQL-only，2026-11-27 移除 sqlite 选项）")
    host: Optional[str] = Field(default=None, max_length=128, description="主机（mysql 必填）")
    port: Optional[int] = Field(default=3306, ge=1, le=65535, description="端口")
    database_name: str = Field(..., min_length=1, max_length=64, description="库名")
    username: Optional[str] = Field(default=None, max_length=64, description="账号（mysql 必填）")
    password: Optional[str] = Field(default=None, max_length=255, description="密码明文（留空=保留已配置值）")
    pool_size: int = Field(default=10, ge=1, le=100, description="连接池大小")
    remark: Optional[str] = Field(default=None, max_length=255, description="备注")

    @field_validator("config_name", "host", "database_name", "username")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        return v.strip() if isinstance(v, str) else v

    @field_validator("host")
    @classmethod
    def _validate_host(cls, v: Optional[str]) -> Optional[str]:
        """host 格式白名单校验（安全加固 2026-12-02，防借「保存自动测连」做内网探测/URL 拼接注入）。

        仅允许：域名（字母/数字/点/连字符/下划线）或 IPv4 点分十进制；
        拒绝 URL scheme、userinfo(@)、方括号 IPv6、逗号分隔多 host、空白与控制字符。
        注意：本系统部署于内网，目标库本来就是内网地址（127.0.0.1 等），
        故不做「禁内网段」限制，只收窄格式面。空值交给 save_config 的必填校验。
        """
        if v is None or v == "":
            return v
        import re as _re
        if not _re.fullmatch(r"[A-Za-z0-9._-]{1,253}", v):
            raise ValueError("host 仅允许域名或 IPv4 地址（字母/数字/点/连字符/下划线），不得包含 scheme、@、端口、空格等字符")
        return v


class DbConfigItem(BaseModel):
    """配置列表条目（密码恒定 **** 占位，host/port/库名非敏感可回显）。"""

    id: int
    config_name: str
    db_type: str
    host: Optional[str] = None
    port: Optional[int] = None
    database_name: str
    username: Optional[str] = None
    password_masked: str = "****"
    pool_size: int = 10
    status: int = 0
    last_test_ok: Optional[int] = None
    last_test_time: Optional[datetime] = None
    last_test_msg: Optional[str] = None
    remark: Optional[str] = None
    update_time: Optional[datetime] = None


class DbConfigListResponse(BaseModel):
    """配置列表 + 当前生效来源标注（env=引导连接 / table=库内启用配置）。"""

    items: List[DbConfigItem]
    active_source: str = Field(description="当前生效来源: env / table")
    active_config_id: Optional[int] = Field(default=None, description="生效来源为 table 时的配置 id")


class DbTestConnectionResponse(BaseModel):
    """连接测试结果（独立临时 engine，不动主 engine）。"""

    success: bool
    elapsed_ms: int = 0
    server_version: Optional[str] = Field(default=None, description="SELECT VERSION() 结果")
    message: str = ""


class DbConfigActivateResponse(BaseModel):
    """启用/停用响应：v1 热切换策略 = 保存 + 重启生效。"""

    id: int
    status: int
    effective_after_restart: bool = True
    message: str = ""


# ---------------------------------------------------------------------------
# W10 客户初始化任务（w10_design.md §四：触发/进度/分片/resume）
# ---------------------------------------------------------------------------
class CustomerInitTriggerResponse(BaseModel):
    """触发初始化响应（总账 task_id + 主任务 id，统一入口轮询）。"""

    task_id: int = Field(description="总账 wecom_sync_task.id（同步任务管理页入口）")
    init_task_id: int = Field(description="初始化主任务 wecom_customer_init_task.id")
    status: str = "running"
    message: str = ""


class CustomerInitShardItem(BaseModel):
    """分片明细条目（失败排障用）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    shard_index: int
    member_count: int
    status: str
    attempt: int
    error_code: Optional[str] = None
    error_msg: Optional[str] = None
    started_time: Optional[datetime] = None
    finished_time: Optional[datetime] = None


class CustomerInitShardListResponse(BaseModel):
    """分片分页响应。"""

    total: int
    page: int
    page_size: int
    items: List[CustomerInitShardItem]


class CustomerInitProgressResponse(BaseModel):
    """初始化进度响应（主任务 + 分片汇总 + ETA 估算）。"""

    init_task_id: int
    sync_task_id: int
    status: str
    total_shards: int
    finished_shards: int
    failed_shards: int
    done_shards: int = Field(description="done 状态分片数")
    running_shards: int = Field(description="running 状态分片数")
    pending_shards: int = Field(description="pending 状态分片数")
    progress: int = Field(description="进度百分比 0-100")
    total_members: int
    customer_inserted: int
    customer_updated: int
    customer_skipped: int
    follow_inserted: int
    follow_updated: int
    follow_released: int
    eta_seconds: Optional[int] = Field(
        default=None, description="ETA 估算 = 剩余分片 × 平均单片耗时（分片粒度；数据不足时为 None）"
    )
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    remark: Optional[str] = None
    # P1 性能优化：进度接口内联 shards 第一页（前 20 条），前端省去一次请求。
    # 默认带 shards；调用方传 ?include_shards=0 可关闭（轻量轮询场景）。
    shards: Optional[CustomerInitShardListResponse] = Field(
        default=None, description="内联分片第一页（page=1&page_size=20）；include_shards=0 时为 None"
    )


class CustomerInitResumeResponse(BaseModel):
    """断点续跑响应。"""

    init_task_id: int
    task_id: int = Field(description="新总账任务 id")
    status: str = "running"
    message: str = ""


# ---------------------------------------------------------------------------
# W10 T3 客户增量同步（w10_design.md §1.5：list diff 三态 + 定时调度）
# ---------------------------------------------------------------------------
class CustomerDeltaTriggerResponse(BaseModel):
    """触发增量同步响应（进度沿用 wecom_sync_task，无独立主任务行）。"""

    task_id: int = Field(description="总账 wecom_sync_task.id（同步任务管理页入口）")
    task_type: str = "customer_delta"
    status: str = "running"
    message: str = ""


class CustomerDeltaLatestResponse(BaseModel):
    """最近一条增量任务概览（前端「上轮增量时间与结果」展示用）。"""

    task_id: int
    status: str
    trigger_type: str = Field(description="manual 手动 / cron 定时")
    total: int
    success: int
    fail: int
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    remark: Optional[str] = None
    message: str = "ok"


# ---------------------------------------------------------------------------
# W10 T4 客户变更事件（w10_design.md §1.5：落表 + 消费 + 查询/重放）
# ---------------------------------------------------------------------------
class EventItem(BaseModel):
    """事件条目（查询列表/详情）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    source: str
    event_type: str
    dedup_key: str
    external_userid: Optional[str] = None
    wecom_userid: Optional[str] = None
    status: str
    retry_count: int
    error_msg: Optional[str] = None
    process_time: Optional[datetime] = None
    create_time: datetime


class EventListResponse(BaseModel):
    """事件分页响应。"""

    total: int
    page: int
    page_size: int
    items: List[EventItem]


class EventReplayResponse(BaseModel):
    """事件重放响应（failed → pending，并自动触发事件消费任务）。"""

    id: int
    status: str = "pending"
    consume_task_id: Optional[int] = Field(
        default=None, description="自动触发的消费任务 id（互斥/配置缺失时为 None）"
    )
    message: str = ""


# ---------------------------------------------------------------------------
# W11 会话内容存档（chatarchive_backend_tasks.md §2.6 / 方案 §6）
# - secret / 私钥一律 mask_secret 脱敏（****尾4位），绝不回明文/密文
# - 正文默认 content_masked 占位，明文查看（reveal）留 T3
# ---------------------------------------------------------------------------
class ChatArchiveMemberItem(BaseModel):
    """存档员工列表条目（含成员姓名冗余，便于前端展示）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    member_id: int
    wecom_userid: str
    name: Optional[str] = Field(default=None, description="成员姓名（联查 wecom_member，无则 None）")
    scope: str = Field(default="all", description="all / customer / internal")
    status: int = Field(default=1, description="1 启用 / 0 停用")
    remark: Optional[str] = None
    create_time: Optional[datetime] = None


class ChatArchiveMemberListResponse(BaseModel):
    """存档员工分页响应。"""

    total: int
    page: int
    page_size: int
    items: List[ChatArchiveMemberItem]


class ChatArchiveMemberAddRequest(BaseModel):
    """添加单个存档员工请求（校验 wecom_member 存在）。"""

    wecom_userid: str = Field(..., min_length=1, max_length=64, description="企微成员 userid")
    scope: str = Field(default="all", max_length=16, description="all / customer / internal")
    remark: Optional[str] = Field(default=None, max_length=255, description="备注")

    @field_validator("wecom_userid", "scope", "remark")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        return v.strip() if isinstance(v, str) else v


class ChatArchiveMemberBatchItem(BaseModel):
    """批量添加/启停存档员工的单项。"""

    wecom_userid: str = Field(..., max_length=64, description="企微成员 userid")
    scope: Optional[str] = Field(default=None, max_length=16, description="all / customer / internal（留空不改）")
    status: Optional[int] = Field(default=None, description="1 启用 / 0 停用（留空不改）")


class ChatArchiveMemberBatchRequest(BaseModel):
    """批量添加/启停存档员工请求。"""

    items: List[ChatArchiveMemberBatchItem] = Field(..., description="操作项列表")


class ChatArchiveConfigItem(BaseModel):
    """会话存档配置条目（secret/私钥脱敏，公钥明文回显）。"""

    id: int
    config_name: str
    publickey_ver: int
    archive_secret_masked: Optional[str] = Field(default=None, description="secret 脱敏 ****尾4位")
    rsa_public_key: str = Field(description="RSA 公钥 PEM（公钥非敏感，可明文）")
    rsa_private_key_masked: Optional[str] = Field(default=None, description="私钥脱敏 ****尾4位")
    status: int = Field(default=1, description="1 启用 / 0 灰度保留（旧版本私钥）")
    remark: Optional[str] = None
    create_time: Optional[datetime] = None
    update_time: Optional[datetime] = None


class ChatArchiveConfigResponse(BaseModel):
    """会话存档配置响应（多版本私钥列表）。"""

    items: List[ChatArchiveConfigItem] = Field(default_factory=list)


class ChatArchiveConfigSaveRequest(BaseModel):
    """保存会话存档配置请求。

    - 留空字段沿用「保留原值」语义（同 ConfigSaveRequest 口径）
    - corp_id 仅用于校验/测试连接；同步运行时 corp_id 取启用的 wecom_access_config
    - rsa_private_key 留空时由服务端调用 crypto_archive.generate_rsa_keypair 生成
    """

    config_name: str = Field(..., min_length=1, max_length=64, description="配置名称")
    corp_id: Optional[str] = Field(default=None, max_length=64, description="企业 corpid（校验/测试连接用）")
    archive_secret: Optional[str] = Field(default=None, max_length=255, description="会话存档 secret 明文")
    rsa_public_key: Optional[str] = Field(default=None, description="RSA 公钥 PEM（私钥留空时忽略，由服务端生成）")
    rsa_private_key: Optional[str] = Field(default=None, description="RSA 私钥 PEM（留空则服务端生成密钥对）")
    remark: Optional[str] = Field(default=None, max_length=255, description="备注")

    @field_validator("config_name", "corp_id", "remark")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        return v.strip() if isinstance(v, str) else v


class ChatArchiveKeypairResponse(BaseModel):
    """服务端生成密钥对响应（仅返回公钥；私钥已加密落库不返回明文）。"""

    rsa_public_key: str = Field(description="RSA 公钥 PEM（需上传企微管理后台）")
    message: str = "密钥对生成成功"


class ChatArchiveTestConnectionResponse(BaseModel):
    """会话存档连通性测试响应（getchatdata seq=0 limit=1 试拉）。"""

    success: bool
    errcode: Optional[int] = Field(default=None, description="企微 errcode（网络异常时为 None）")
    errmsg: Optional[str] = Field(default=None, description="脱敏错误信息")
    message: str = ""


class ChatArchiveSyncTriggerResponse(BaseModel):
    """触发会话存档同步响应（进度沿用 wecom_sync_task）。"""

    task_id: int = Field(description="总账 wecom_sync_task.id")
    task_type: str = "chatarchive"
    status: str = "running"
    message: str = ""


class ChatArchiveConversationItem(BaseModel):
    """会话聚合条目（单聊按 sender+receiver 聚合，群聊按 room_id 聚合）。"""

    key: str = Field(description="会话 key（单聊 min:max，群聊 room_id）")
    conversation_type: str = Field(description="single 单聊 / group 群聊")
    peer_userid: Optional[str] = Field(default=None, description="单聊对方 userid（群聊为 None）")
    room_id: Optional[str] = Field(default=None, description="群聊 roomid（单聊为 None）")
    last_msg_time: Optional[datetime] = Field(default=None, description="最近消息时间")
    msg_count: int = Field(default=0, description="消息数")


class ChatArchiveConversationListResponse(BaseModel):
    """会话聚合分页响应。"""

    total: int
    page: int
    page_size: int
    items: List[ChatArchiveConversationItem]


class ChatArchiveMessageItem(BaseModel):
    """会话消息条目（正文默认脱敏占位；明文 reveal 留 T3）。"""

    id: int
    msgid: str
    action: str
    msg_type: str
    msg_time: datetime
    sender_userid: str
    sender_type: int = Field(description="1 内部 / 2 外部")
    receiver_type: str = Field(description="single / group")
    receiver_id: str
    room_id: Optional[str] = None
    content_masked: str = Field(default="****", description="正文默认脱敏占位")
    content_hash: Optional[str] = None
    sdkfileid: Optional[str] = None
    media_url: Optional[str] = None


class ChatArchiveMessageListResponse(BaseModel):
    """会话消息分页响应。"""

    total: int
    page: int
    page_size: int
    items: List[ChatArchiveMessageItem]


class ChatArchiveStatOverviewResponse(BaseModel):
    """会话存档统计概览（当前可见域聚合）。"""

    msg_total: int = 0
    chat_total: int = 0
    member_total: int = Field(default=0, description="存档员工数")
    text_cnt: int = 0
    image_cnt: int = 0
    voice_cnt: int = 0
    video_cnt: int = 0
    file_cnt: int = 0
    link_cnt: int = 0


class ChatArchiveStatTrendItem(BaseModel):
    """会话存档趋势单日条目。"""

    stat_date: date
    msg_total: int = 0
    chat_total: int = 0


class ChatArchiveStatTrendResponse(BaseModel):
    """会话存档趋势响应。"""

    items: List[ChatArchiveStatTrendItem] = Field(default_factory=list)


class ChatArchiveMemberRankItem(BaseModel):
    """会话存档成员排行条目。"""

    member_userid: str
    member_name: Optional[str] = Field(default=None, description="成员姓名")
    msg_total: int = 0
    chat_total: int = 0


class ChatArchiveMemberRankResponse(BaseModel):
    """会话存档成员排行分页响应。"""

    total: int
    page: int
    page_size: int
    items: List[ChatArchiveMemberRankItem]


# ===========================================================================
# 朋友圈（PRD §3.4 P-01/P-02/P-03；moment_design §4.1）
# 约束常量一律 import app.moment_contracts（单一事实来源 D1），不在本文件复写
# ===========================================================================
import time as _time  # noqa: E402  （追加段局部依赖，避免改动文件头部 import 区）

from app.moment_contracts import (  # noqa: E402
    MOMENT_IMAGE_LIMIT,
    MOMENT_LINK_LIMIT,
    MOMENT_MEDIA_TTL_SECONDS,
    MOMENT_SENDER_LIMIT,
    MOMENT_TAG_LIMIT,
    MOMENT_TEXT_BYTE_LIMIT,
    MOMENT_TEXT_CHAR_LIMIT,
    MOMENT_UPLOAD_MAX_BYTES,
)

MOMENT_ATTACHMENT_TYPE = Literal["image", "video", "link"]
# base64 膨胀上限（10MB → ~13.34M 字符；超限即请求体非法，防 OOM）
MOMENT_UPLOAD_BASE64_LIMIT = MOMENT_UPLOAD_MAX_BYTES * 4 // 3 + 1024


class MomentAttachment(BaseModel):
    """朋友圈附件条目（官方 95094 三选一：image ≤9 / video 1 / link 1）。

    extra=forbid：朋友圈附件结构严格，禁止透传未知字段（联调口径）。
    created_at 为上传接口返回的素材创建时间（unix 秒），用于 3 天过期双保险。
    """

    model_config = ConfigDict(extra="forbid")

    msgtype: MOMENT_ATTACHMENT_TYPE
    media_id: str = Field(..., min_length=1, max_length=128, description="素材 media_id（upload_attachment 返回，3 天有效）")
    title: Optional[str] = Field(default=None, max_length=64, description="链接标题（仅 link）")
    url: Optional[str] = Field(default=None, max_length=1024, description="链接 URL（仅 link，必填）")
    created_at: Optional[int] = Field(default=None, description="素材上传时间（unix 秒），过期校验依据")

    @field_validator("title", "url", "media_id")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None


class MomentTaskCreateRequest(BaseModel):
    """创建朋友圈任务请求（PRD §3.4.2，服务端双保险）。

    - task_name ≤64 字；留空兜底取文案前 20 字（决策 #5）
    - text ≤2000 字 / ≤4000 字节；text 与 attachments 不可同时为空（41089 实证）
    - 附件三选一不可混用：image ≤9 / video ==1 / link ==1；link 必须带 title+url+media_id（41006 实证）
    - 任一附件 created_at 距今超 3 天 → 422「素材已过期，请重新上传」（双保险）
    - sender_userids / visible_tag_list 去重去空
    - visible_tag_list 非空 → 「部分可见」，空 → 「公开」（官方 visible_range 语义）
    """

    task_name: Optional[str] = Field(
        default=None, max_length=64, description="任务名（留空自动取文案前 20 字）"
    )
    text: Optional[str] = Field(default=None, description="文案（≤2000 字 / ≤4000 字节）")
    attachments: List[MomentAttachment] = Field(
        default_factory=list, max_length=MOMENT_IMAGE_LIMIT, description="附件（三选一不可混用）"
    )
    sender_userids: List[str] = Field(
        ..., min_length=1, max_length=MOMENT_SENDER_LIMIT,
        description="执行成员 userid 列表（须在职且在操作者可见域内）",
    )
    visible_tag_list: List[str] = Field(
        default_factory=list, max_length=MOMENT_TAG_LIMIT,
        description="可见客户标签 id（仅 type=1 企业标签；空=公开）",
    )

    @field_validator("task_name", "text")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("sender_userids", "visible_tag_list")
    @classmethod
    def _dedup(cls, v: List[str]) -> List[str]:
        """列表去重去空（重复传入按一元计）。"""
        seen: List[str] = []
        for x in v or []:
            s = str(x).strip()
            if s and s not in seen:
                seen.append(s)
        return seen

    @model_validator(mode="after")
    def _check_content_and_attachments(self) -> "MomentTaskCreateRequest":
        # ① 任务名兜底：留空取文案前 20 字；两者皆无 → 不可创建
        if not self.task_name:
            self.task_name = (self.text or "")[:20]
        if not self.task_name:
            raise ValueError("任务名不可为空（留空时需提供文案以便自动取名）")
        # ② 文案与附件不可同时为空（社区实证 41089）
        if not (self.text or "").strip() and not self.attachments:
            raise ValueError("text 与 attachments 不可同时为空")
        # ③ 文案上限：2000 字 / 4000 字节（UTF-8）
        if len(self.text or "") > MOMENT_TEXT_CHAR_LIMIT:
            raise ValueError(f"文案超限：{len(self.text or '')} 字 > 上限 {MOMENT_TEXT_CHAR_LIMIT} 字")
        text_bytes = len((self.text or "").encode("utf-8"))
        if text_bytes > MOMENT_TEXT_BYTE_LIMIT:
            raise ValueError(f"文案超限：{text_bytes} 字节 > 上限 {MOMENT_TEXT_BYTE_LIMIT} 字节")
        # ④ 附件三选一不可混用（官方报 invalid attachments msgtype）
        msgtypes = {a.msgtype for a in self.attachments}
        if len(msgtypes) > 1:
            raise ValueError(f"附件类型混用不可提交（官方只支持 image/video/link 三选一）：{sorted(msgtypes)}")
        if "image" in msgtypes and len(self.attachments) > MOMENT_IMAGE_LIMIT:
            raise ValueError(f"图片附件超限：{len(self.attachments)} > 上限 {MOMENT_IMAGE_LIMIT}")
        if "video" in msgtypes and len(self.attachments) != 1:
            raise ValueError("视频附件只能 1 个")
        if "link" in msgtypes and len(self.attachments) != MOMENT_LINK_LIMIT:
            raise ValueError("链接附件只能 1 个")
        # ⑤ link 必填 title + url + media_id（社区实证 41006：缺 media_id 被拒绝）
        for a in self.attachments:
            if a.msgtype == "link" and not (a.title and a.url and a.media_id):
                raise ValueError("链接附件必须提供标题、URL 与封面 media_id")
        # ⑥ 素材 3 天过期双保险（前端已拦截；后端仍强校验）
        now = _time.time()
        for a in self.attachments:
            if a.created_at is not None and now - int(a.created_at) > MOMENT_MEDIA_TTL_SECONDS:
                raise ValueError("素材已过期，请重新上传（media_id 仅 3 天有效）")
        return self


class MomentUploadRequest(BaseModel):
    """素材上传请求（moment_design §1.5 方案 A：base64 JSON，无 python-multipart 依赖）。

    - media_type 仅 image / video（朋友圈只支持图片、视频）
    - content_base64：去前缀后的纯 base64（DataURL 前缀由前端剥离）
    - 大小 5B~10MB 的强校验在路由端完成（base64 解码后按字节数判定）
    """

    media_type: Literal["image", "video"] = Field(..., description="素材类型（朋友圈仅图片/视频）")
    filename: str = Field(..., min_length=1, max_length=128, description="文件名（含扩展名）")
    content_type: Optional[str] = Field(
        default=None, max_length=128, description="MIME 类型（缺省按扩展名推断）"
    )
    content_base64: str = Field(
        ..., min_length=1, max_length=MOMENT_UPLOAD_BASE64_LIMIT,
        description="文件内容 base64（前端 FileReader.readAsDataURL 去前缀）",
    )


class MomentUploadResponse(BaseModel):
    """素材上传结果（media_id 3 天有效，创建任务前需在有效期内提交）。"""

    media_id: str
    media_type: str
    created_at: Optional[int] = None
    expires_hint: str = Field(default="", description="有效期提示文案")


class MomentTaskItem(BaseModel):
    """朋友圈任务列表项（本地任务表为主数据源；行级 = 创建人可见域 ∪ 门店命中）。

    详情数据进主列表（feat/moment-alert-dashboard，看板分析用）：
    - published/unpublished/touched/publish_rate：与详情页三要素同源
      （回执表 publish_status 聚合 + 送达明细行数，批量聚合防 N+1）
    - store_names/store_dept_ids：任务门店（执行成员归属门店集合，wecom_moment_task_store）
    """

    id: int
    task_name: str
    status: str = Field(description="submitting/created/confirming/done/partial/failed")
    jobid: Optional[str] = None
    moment_id: Optional[str] = None
    fail_errcode: Optional[int] = None
    fail_errmsg: Optional[str] = None
    text_summary: str = Field(default="", description="文案摘要（前 50 字）")
    sender_count: int = 0
    attachment_type: Optional[str] = None
    visible_scope: str = Field(default="", description="可见范围摘要（公开 / 部分可见·N 个标签）")
    suspicious_empty: bool = Field(
        default=False, description="叠加告警态：本地有任务但企微对账查不到（不自动置完成）"
    )
    creator_name: str = ""
    last_receipt_time: Optional[datetime] = None
    create_time: datetime
    published_members: int = Field(default=0, description="已发表成员数（回执 publish_status=1）")
    unpublished_members: int = Field(default=0, description="未发表成员数（回执成员数 − 已发表）")
    touched_customers: int = Field(default=0, description="送达客户人次（送达明细行数，与详情页同口径）")
    publish_rate: Optional[float] = Field(
        default=None, description="发表率 %（=已发表/回执成员数，四舍五入 1 位；无回执为 None）"
    )
    store_names: List[str] = Field(default_factory=list, description="任务门店名列表（无门店成员为空）")
    store_dept_ids: List[int] = Field(default_factory=list, description="任务门店本地部门 id 列表")
    has_alert: bool = Field(
        default=False,
        description="命中预警标记：任务级 publish_low 或 任务数据日期×任务门店命中门店级三规则",
    )


class MomentListSummary(BaseModel):
    """主列表看板汇总（对整个筛选结果集聚合，非仅当前页）。

    门店日报聚合字段（feat/moment-store-daily，2026-12-01）：
    - 汇总窗口 = create_time 筛选区间；未传创建时间筛选时缺省近 7 天 [T-7, T-1]
    - 送达率/触达变化数据源 = wecom_moment_store_daily（门店×日，08:50 拉取），
      按可见门店行级过滤；触达变化剔除 0 值日、前均值≥100 才输出（参考 warn_calc 口径）
    """

    total: int = 0
    published_members: int = Field(default=0, description="已发表成员人次合计")
    unpublished_members: int = Field(default=0, description="未发表成员人次合计")
    touched_customers: int = Field(default=0, description="送达客户人次合计")
    publish_rate: Optional[float] = Field(
        default=None, description="平均发表率 %（Σ已发表/Σ回执成员人次，无回执为 None）"
    )
    deliver_rate: Optional[float] = Field(
        default=None, description="汇总窗口送达率 %（Σ送达/Σ可见，门店日报口径，窗口无可见为 None）"
    )
    reach_change_pct: Optional[float] = Field(
        default=None, description="日均可见 vs 前等长窗口日均可见 变化 %（剔除 0 值日；前均值≥100 才输出）"
    )
    alert_count: int = Field(default=0, description="窗口内命中预警记录数（任务级+门店级，按可见域过滤）")
    alert_breakdown: Dict[str, int] = Field(
        default_factory=dict,
        description="窗口内预警按规则分解 {rule_code: count}（汇总卡展示「送达率偏低 2 · 触达骤降 1」）",
    )
    window_start: Optional[date] = Field(default=None, description="门店日报汇总窗口起始日")
    window_end: Optional[date] = Field(default=None, description="门店日报汇总窗口截止日")


class MomentTaskListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[MomentTaskItem]
    summary: Optional[MomentListSummary] = Field(
        default=None, description="看板汇总（整个筛选结果集聚合）"
    )


class MomentAlertItem(BaseModel):
    """朋友圈预警记录项（逐店逐日触达骤降/大增 + 逐任务发表率偏低）。"""

    id: int
    rule_code: str = Field(description="publish_low/reach_drop/reach_spike")
    rule_name: str
    alert_date: date
    store_dept_id: int = Field(description="门店本地部门 id（任务级规则=0）")
    store_name: str = ""
    moment_task_id: int = Field(description="关联任务 id（门店级规则=0）")
    task_name: str = ""
    hit_value: int
    baseline_value: Optional[int] = None
    detail: str = ""
    status: int = Field(description="0 待处置 / 1 已处理 / 2 已忽略 / 3 已认领（V1.05 四态）")
    handled_by: Optional[str] = Field(default=None, description="处置人（后台用户名）")
    handled_at: Optional[datetime] = None
    handle_note: Optional[str] = Field(default=None, description="处置说明（忽略必填原因）")
    create_time: datetime


class MomentAlertSummary(BaseModel):
    """预警区块汇总（整个筛选结果集聚合）。"""

    total: int = Field(default=0, description="预警记录总数（筛选集）")
    pending: int = Field(default=0, description="未处理数（筛选集）")
    by_rule: Dict[str, int] = Field(default_factory=dict, description="各规则预警数")


class MomentAlertListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[MomentAlertItem]
    summary: MomentAlertSummary


class MomentAlertEvaluateRequest(BaseModel):
    """手动评估请求：缺省评估 [T-2, T-1]（同定时任务）。"""

    alert_date: Optional[date] = Field(default=None, description="指定数据日期（缺省 [T-2, T-1]）")


class MomentAlertEvaluateResponse(BaseModel):
    """手动评估回显（口径同定时任务，去重后仅新增计数）。"""

    dates: List[str] = Field(description="本次评估的数据日期")
    created: int = Field(description="新增预警记录数")
    message: str = ""


class MomentAlertAckResponse(BaseModel):
    id: int
    status: int = Field(description="终态：0 待处置 / 1 已处理 / 2 已忽略 / 3 已认领")
    message: str = ""


class MomentAlertAckRequest(BaseModel):
    """朋友圈预警处置请求（V1.05 四态；不传 body = resolve，兼容旧客户端）。"""

    action: str = Field(default="resolve", pattern="^(claim|resolve|ignore)$",
                        description="claim 认领 / resolve 处理完成 / ignore 忽略")
    note: Optional[str] = Field(default=None, max_length=255, description="处置说明（ignore 必填）")


class MomentMemberStatusItem(BaseModel):
    """成员发表状态（回执表 wecom_moment_receipt 聚合行；publish_status 两态 0/1）。"""

    member_userid: str
    member_name: str = ""
    publish_status: int = Field(default=0, description="官方原始码：0 未发表 / 1 已发表")
    touch_count: int = Field(default=0, description="该成员送达客户数（明细行数）")
    sync_time: Optional[datetime] = None


class MomentTaskStats(BaseModel):
    """回执三要素（PRD §3.4.3：已发表成员数 / 送达客户数 / 未发表成员数）。"""

    total_members: int = 0
    published_members: int = 0
    unpublished_members: int = 0
    touched_customers: int = 0


class MomentTaskDetail(BaseModel):
    """朋友圈任务详情：配置 + 三要素 + 成员状态表 + invalid_* 警示。"""

    id: int
    task_name: str
    jobid: Optional[str] = None
    moment_id: Optional[str] = None
    status: str
    fail_errcode: Optional[int] = None
    fail_errmsg: Optional[str] = None
    text: Optional[str] = None
    attachments: List[dict] = Field(default_factory=list)
    attachment_type: Optional[str] = None
    sender_userids: List[str] = Field(default_factory=list)
    visible_tag_list: List[str] = Field(default_factory=list)
    visible_type: Optional[int] = Field(default=None, description="企微对账回填：0 部分可见 / 1 公开")
    create_type: Optional[int] = Field(default=None, description="企微对账回填：0 企业 / 1 个人")
    wecom_create_time: Optional[datetime] = None
    invalid_sender_list: Optional[List[str]] = Field(
        default=None,
        description="无效执行成员列表（官方 invalid_sender_list.user_list 拍平，§10.3.2；空=None）",
    )
    invalid_external_contact_list: Optional[List[str]] = Field(
        default=None,
        description="无效可见标签列表（官方 invalid_external_contact_list.tag_list 拍平，§10.3.2；空=None）",
    )
    suspicious_empty: bool = False
    creator_name: str = ""
    last_receipt_time: Optional[datetime] = None
    create_time: datetime
    stats: MomentTaskStats = Field(default_factory=MomentTaskStats)
    members: List[MomentMemberStatusItem] = Field(default_factory=list)
    alerts: List[MomentAlertItem] = Field(
        default_factory=list,
        description="该任务关联的预警记录（任务级规则 publish_low/deliver_rate_low 命中此任务时展示，§5.3 抽屉）",
    )


class MomentSendResultItem(BaseModel):
    """送达客户明细行（wecom_moment_send_detail；客户名本地批量解析）。"""

    member_userid: str
    member_name: str = ""
    external_userid: Optional[str] = None
    customer_name: Optional[str] = None
    sync_time: Optional[datetime] = None


class MomentSendResultListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[MomentSendResultItem]


class MomentTaskCreateResponse(BaseModel):
    """创建结果：返回 jobid（异步任务 id，非 moment_id）+ 状态 submitting。"""

    id: int
    task_name: str
    jobid: Optional[str] = None
    status: str
    fail_errcode: Optional[int] = None
    fail_errmsg: Optional[str] = None
    sender_count: int = 0
    creator_name: str = ""
    create_time: datetime
    message: str = ""


class MomentRefreshResponse(BaseModel):
    """手动刷新结果（submitting 走阶段 A；created/confirming/partial 走阶段 B）。"""

    id: int
    status: str
    message: str = ""


class MomentSyncListRequest(BaseModel):
    """列表对账请求（get_moment_list；缺省近 30 天，跨度 ≤30 天）。"""

    start_time: Optional[int] = Field(default=None, description="起始 unix 秒（缺省=30 天前）")
    end_time: Optional[int] = Field(default=None, description="截止 unix 秒（缺省=当前）")
    import_missing: bool = Field(
        default=False,
        description="是否导入企微侧有而本地无的历史发表（同步按钮传 true，后台定时同步默认 true）",
    )


class MomentSyncListResponse(BaseModel):
    """对账结果（fetched/matched/missing/imported/suspicious_empty 计数 + 提示）。"""

    fetched: int = Field(default=0, description="企微侧拉取的发表记录数")
    matched: int = Field(default=0, description="本地任务按 moment_id 匹配并回填数")
    missing: int = Field(default=0, description="企微侧有而本地无的记录数（非本系统创建）")
    imported: int = Field(default=0, description="本次导入本地任务表的历史发表数")
    suspicious_empty: int = Field(default=0, description="本地有而企微查不到的任务数（显式告警）")
    message: str = ""


# ---------------------------------------------------------------------------
# P1 轻量操作预警（2026-11-30：预警处理状态流转，/oper-log/alerts/{id} PATCH）
class OperLogAlertStatusUpdate(BaseModel):
    """操作预警处置状态变更（V1.05 四态）：pending/claimed/done(=已处理)/ignored。"""

    status: str = Field(..., pattern="^(pending|claimed|done|ignored)$", description="目标处理状态")
    note: Optional[str] = Field(default=None, max_length=255, description="处置说明（ignored 必填）")


# ---------------------------------------------------------------------------
# 朋友圈门店日报看板（feat/moment-store-daily，2026-11-30；GET /stats/store-moment-daily）
# ---------------------------------------------------------------------------
class MomentStoreDailySummary(BaseModel):
    """区间汇总：12 指标合计 + 等长环比（口径对齐 store-daily）。"""

    personal_cnt: int = 0
    corp_cnt: int = Field(default=0, description="企业发表条数(曝光)（口径B：成员×任务对数）")
    sender_cnt: int = 0
    visible_cnt: int = 0
    corp_visible: int = 0
    personal_visible: int = 0
    delivered_cnt: int = 0
    undelivered_cnt: int = 0
    comment_cnt: int = 0
    like_cnt: int = 0
    deliver_rate: float = Field(default=0.0, description="区间送达率 %（Σ送达/Σ可见）")
    prev_deliver_rate: Optional[float] = Field(default=None, description="前等长区间送达率 %（环比；区间无数据=None）")
    prev_visible_cnt: Optional[int] = Field(default=None, description="前等长区间可见人次合计")
    reach_change_pct: Optional[float] = Field(
        default=None,
        description="日均可见 vs 前等长区间日均可见 变化 %（两侧均值均剔除 0 值日；前均值≥100 才输出，参考口径）",
    )
    today_data_ready: bool = Field(default=False, description="end_date 当日数据是否已落库")


class MomentStoreDailyTrendPoint(BaseModel):
    """逐日趋势点：可见/送达双线 + 送达率折线。"""

    stat_date: date
    visible_cnt: int = 0
    delivered_cnt: int = 0
    deliver_rate: float = 0.0
    corp_cnt: int = 0
    personal_cnt: int = 0


class MomentStoreDailyItem(BaseModel):
    """门店×日明细行（含派生送达率与命中预警规则标记）。"""

    stat_date: date
    store_dept_id: int
    store_name: str = ""
    personal_cnt: int = 0
    corp_cnt: int = 0
    sender_cnt: int = 0
    visible_cnt: int = 0
    corp_visible: int = 0
    personal_visible: int = 0
    delivered_cnt: int = 0
    undelivered_cnt: int = 0
    comment_cnt: int = 0
    like_cnt: int = 0
    deliver_rate: float = Field(default=0.0, description="送达率 %（可见>0 才有值，否则 None）")
    alert_rules: List[str] = Field(default_factory=list, description="当日该店命中的预警 rule_code 列表")


class MomentStoreDailyResponse(BaseModel):
    """门店日报看板响应：summary + trend + 分页明细 + 命中预警（供高亮/定位）。"""

    start_date: date
    end_date: date
    summary: MomentStoreDailySummary
    trend: List[MomentStoreDailyTrendPoint]
    items: List[MomentStoreDailyItem]
    total: int = Field(default=0, description="明细总行数（分页用）")
    page: int = 1
    page_size: int = 20
    warnings: List[MomentAlertItem] = Field(default_factory=list, description="区间内命中预警记录")


class MomentStoreDailySyncRequest(BaseModel):
    """手动补拉请求：缺省拉昨日（T-1）；指定日期重跑覆盖幂等。

    注意：字段名不可为 ``date``（类体内赋值先于注解求值，会遮蔽 datetime.date
    导致 pydantic 注解解析失败）；对外 JSON 键用 alias="date"（PRD §7.3 口径）。
    """

    model_config = ConfigDict(populate_by_name=True)

    stat_date: Optional[date] = Field(
        default=None, alias="date", description="数据日期（缺省昨日）",
    )


class MomentStoreDailySyncResponse(BaseModel):
    """手动补拉回显：台账 id/状态/落库行数 + 预警评估新增数。"""

    task_id: int = Field(description="台账 wecom_moment_store_daily_task.id")
    stat_date: date
    status: str = Field(description="success/partial/failed")
    rows: int = Field(default=0, description="落库行数（落库行数佐证）")
    alerts_created: int = Field(default=0, description="评估新增预警数")
    message: str = ""


# ---------------------------------------------------------------------------
# 预警看板（feat/alert-board-v2，Agent B；契约 docs/ALERT_BOARD_CONTRACT.md §3）
# ---------------------------------------------------------------------------
from typing import Any as _Any  # noqa: E402  文件末尾追加，避免改动既有 import 行


class AlertBoardDrill(BaseModel):
    """卡片下钻目标（modal=弹层明细；否则前端按 page+params 跳转既有页）。"""

    modal: bool = True
    page: str = Field(description="operlog / stats / moments / lossdetail")
    params: Dict[str, _Any] = Field(
        default_factory=dict, description="前端拼成 query string 的参数"
    )


class AlertBoardCard(BaseModel):
    """卡片墙单卡（字段名严格对齐契约 §3.1）。"""

    rule_key: str
    rule_name: str
    domain: str = Field(description="customer / operation / moment")
    domain_label: str
    dimension: str = Field(description="member / company / store")
    dimension_label: str
    threshold: int
    compare: str
    threshold_text: str
    level: str = Field(description="high / mid / low")
    level_label: str
    pending_count: int = 0
    claimed_count: int = 0
    today_new: int = 0
    latest_hit_date: Optional[date] = None
    max_hit_value: Optional[int] = None
    description: str = ""
    drill: AlertBoardDrill


class AlertBoardSummary(BaseModel):
    """卡片墙顶部汇总（只统计未处置）。"""

    total_pending: int = 0
    high: int = 0
    mid: int = 0
    low: int = 0
    today_new: int = 0
    latest_hit_date: Optional[date] = None


class AlertBoardCardsResponse(BaseModel):
    summary: AlertBoardSummary
    cards: List[AlertBoardCard]


class AlertBoardRecordItem(BaseModel):
    """弹层明细行（三表归一化；status 一律输出统一态）。"""

    id: int
    source: str = Field(description="w8 / alertcenter / moment")
    rule_key: str
    rule_name: str
    level: str
    hit_date: Optional[date] = None
    dimension_key: str = ""
    dimension_name: str = ""
    store_name: str = ""
    hit_value: int = 0
    threshold: int = 0
    detail: Dict[str, _Any] = Field(default_factory=dict)
    detail_text: str = ""
    status: str = Field(description="pending / claimed / resolved / ignored")
    handled_by: Optional[str] = None
    handled_at: Optional[datetime] = None
    handle_note: Optional[str] = None


class AlertBoardRecordsResponse(BaseModel):
    total: int = 0
    page: int = 1
    page_size: int = 20
    items: List[AlertBoardRecordItem] = Field(default_factory=list)


class AlertBoardOperTypeItem(BaseModel):
    """操作类型码项（前端缓存中文名，禁止再出现「类型 N」）。"""

    code: int
    name: str
    alerted: bool = Field(default=False, description="该类型是否会触发预警")


class AlertBoardOperTypesResponse(BaseModel):
    items: List[AlertBoardOperTypeItem] = Field(default_factory=list)
