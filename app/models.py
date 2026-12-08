# -*- coding: utf-8 -*-
"""ORM 模型：对齐《数据库设计》§2.1 wecom_access_config + 补充审计表。

轮换策略：新增启用记录（status=1），旧记录 status=0 灰度保留，写审计。
审计表 wecom_config_audit 为报告 §2.2.3「操作审计表」在本切片的最小落地。
"""
from datetime import date, datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

# SQLite 仅有 INTEGER PRIMARY KEY 支持自增，BigInteger 需变体处理；MySQL 侧仍为 BIGINT
BigIntPK = BigInteger().with_variant(Integer, "sqlite")

# 时间戳列 server_default 统一口径（MySQL + Alembic 迁移安全）：
# - MySQL 下 func.now() 会被编译为非法 DDL `DEFAULT now()`（报 ERROR 1067）；
#   必须使用 text("CURRENT_TIMESTAMP")，SQLite/MySQL 双向均编译为合法 `DEFAULT CURRENT_TIMESTAMP`。
# - onupdate=func.now() 是客户端表达式（非 DDL），保留不动。
NOW = text("CURRENT_TIMESTAMP")


class WeComAccessConfig(Base):
    """企微接入配置表：集中存 corpid / 两套 secret 密文 / agentid，可轮换。"""

    __tablename__ = "wecom_access_config"
    __table_args__ = (
        UniqueConstraint("config_name", name="uk_config_name"),
        Index("idx_status", "status"),
        {"comment": "企微接入配置（secret 密文存储）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    config_name: Mapped[str] = mapped_column(String(64), nullable=False, comment="配置名称")
    corp_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="企业 corpid")
    # 密文 4 元组 JSON（ciphertext + enc_dek + key_version + nonce），见 app/crypto.py
    contact_secret_enc: Mapped[str] = mapped_column(Text, nullable=False, comment="客户联系 secret 密文元组")
    app_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True, comment="自建应用 secret 密文元组")
    agent_id: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="自建应用 agentid")
    # W10 回调 URL 形态凭据（T4 启用；存量库由 _ensure_added_columns 增量补列）
    callback_token_enc: Mapped[str | None] = mapped_column(Text, nullable=True, comment="回调 Token 密文元组")
    callback_aes_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True, comment="回调 EncodingAESKey 密文元组")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 启用 / 0 停用（灰度保留）")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注")

    # 审计字段（统一规范）
    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComConfigAudit(Base):
    """配置变更 / 密钥轮换 / 连通性测试审计表。

    敏感动作（密钥轮换、配置变更）为强制审计项，不可关闭（报告 §2.2.3）。
    """

    __tablename__ = "wecom_config_audit"
    __table_args__ = (
        Index("idx_audit_create_time", "create_time"),
        Index("idx_audit_action", "action"),
        {"comment": "企微接入配置审计"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    # 动作类型：save 保存配置 / rotate 密钥轮换 / disable 轮换后旧记录停用 / test 连通性测试
    action: Mapped[str] = mapped_column(String(32), nullable=False, comment="动作类型")
    # secret 范围：contact / app / all（save 与 test 通常为 all）
    secret_type: Mapped[str] = mapped_column(String(16), nullable=False, default="all", comment="涉及 secret 类型")
    operator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="操作人")
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="来源 IP")
    result: Mapped[str] = mapped_column(String(16), nullable=False, default="success", comment="success / failed")
    # 备注仅存脱敏摘要，禁止写入任何 secret 明文或密文
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注（脱敏）")
    old_config_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="轮换前配置 id")
    new_config_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="轮换后配置 id")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="操作时间"
    )


# ---------------------------------------------------------------------------
# W1 通讯录同步 + 门店映射（数据库设计 §2.2 / §2.3 / §2.15）
# 建表沿用 create_all 增量机制：新表自动创建，存量表（wecom_access_config 等）不受影响。
# ---------------------------------------------------------------------------
class WeComDepartment(Base):
    """企微部门表：部门树同步到本地，同时承载「门店」维度。

    - is_store / store_name 为本地维护字段（门店映射口径见数据库设计 §4.2），
      同步时只更新企微侧字段，绝不覆盖本地门店标记
    - parent_id 为本地父部门 id（None 表示根），wecom_parent_id 为企微侧父部门 id
    - 快照对比：企微侧已删除的部门 status 置 0（软失效，保留历史）
    """

    __tablename__ = "wecom_department"
    __table_args__ = (
        UniqueConstraint("wecom_dept_id", name="uk_wecom_dept_id"),
        Index("idx_parent_id", "parent_id"),
        {"comment": "企微部门（含门店映射）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    wecom_dept_id: Mapped[int] = mapped_column(nullable=False, comment="企微部门 id（企微侧唯一）")
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="部门名称")
    parent_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="本地父部门 id（NULL 为根）")
    wecom_parent_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="企微父部门 id")
    order_no: Mapped[int] = mapped_column(nullable=False, default=0, comment="排序")
    is_store: Mapped[int] = mapped_column(nullable=False, default=0, comment="是否门店节点 0/1（本地维护）")
    store_name: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="门店名称（本地维护，可手工改）")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 有效 / 0 失效（企微侧删除）")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMember(Base):
    """企微成员表：同步为本地员工，支撑数据归属与可见域。

    - 企微 status：1 已激活 / 2 已禁用 / 4 未激活 / 5 退出企业；
      本地 status 归一为 1 在职 / 0 离职（退出企业或禁用）
    - mobile 为敏感字段，接口层脱敏展示（数据库设计 §4.6）
    """

    __tablename__ = "wecom_member"
    __table_args__ = (
        UniqueConstraint("wecom_userid", name="uk_wecom_userid"),
        Index("idx_department_id", "department_id"),
        {"comment": "企微成员"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    wecom_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="企微成员 userid（企微侧唯一）")
    name: Mapped[str] = mapped_column(String(128), nullable=False, default="", comment="成员姓名")
    avatar: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="头像 URL")
    mobile: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="手机号（接口层脱敏）")
    department_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="主部门（冗余，指向 wecom_department.id）")
    position: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="职位")
    is_leader: Mapped[int] = mapped_column(nullable=False, default=0, comment="是否部门负责人 0/1")
    bind_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="绑定后台登录用户（system_users.id）")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 在职 / 0 离职")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMemberDept(Base):
    """成员-部门多对多关系表（企微成员可属于多个部门）。"""

    __tablename__ = "wecom_member_dept"
    __table_args__ = (
        UniqueConstraint("member_id", "department_id", name="uk_member_dept"),
        Index("idx_md_department_id", "department_id"),
        {"comment": "成员-部门关系（多对多）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    member_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="关联 wecom_member.id")
    department_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="关联 wecom_department.id")


class WeComSyncTask(Base):
    """同步任务表：每次同步运行一条记录（数据库设计 §2.15）。

    状态机：running → success / partial / failed
    """

    __tablename__ = "wecom_sync_task"
    __table_args__ = (
        Index("idx_task_type", "task_type"),
        Index("idx_task_status", "status"),
        Index("idx_start_time", "start_time"),
        {"comment": "同步任务记录"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    task_type: Mapped[str] = mapped_column(String(32), nullable=False, comment="contact 通讯录 / customer 客户 / group 客户群 / tag 标签 / stat 统计")
    trigger_type: Mapped[str] = mapped_column(String(16), nullable=False, default="manual", comment="cron 定时 / manual 手动 / event 回调")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running", comment="running / success / partial / failed")
    total: Mapped[int] = mapped_column(nullable=False, default=0, comment="总对象数")
    success: Mapped[int] = mapped_column(nullable=False, default=0, comment="成功数")
    fail: Mapped[int] = mapped_column(nullable=False, default=0, comment="失败数")
    start_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="开始时间")
    end_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="结束时间")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注（脱敏，不含 token/secret）")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComSyncLog(Base):
    """同步日志表（对象级）：每个同步对象的动作与结果，可追溯（数据库设计 §2.15）。"""

    __tablename__ = "wecom_sync_log"
    __table_args__ = (
        Index("idx_sync_task_id", "sync_task_id"),
        Index("idx_log_object_key", "object_key"),
        Index("idx_log_status", "status"),
        {"comment": "同步对象级日志"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    sync_task_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="关联 wecom_sync_task.id")
    object_type: Mapped[str] = mapped_column(String(32), nullable=False, comment="对象类型 department / member / customer / group / tag / stat")
    object_key: Mapped[str] = mapped_column(String(64), nullable=False, comment="对象键（wecom_dept_id / wecom_userid 等）")
    action: Mapped[str] = mapped_column(String(16), nullable=False, comment="insert / update / delete / skip")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 成功 / 0 失败")
    error_code: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="企微错误码")
    error_msg: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="错误信息（脱敏）")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="同步时间")


# ---------------------------------------------------------------------------
# W2 登录鉴权 + RBAC：system_user / system_session / system_auth_log
# 鉴权方案：不透明 Token + 服务端会话（评估报告 R4：可即时吊销）
# 会话表存 token 的 SHA-256 摘要（不落明文，防拖库后伪造会话）
# ---------------------------------------------------------------------------
class SystemUser(Base):
    """后台登录用户：用户名唯一，PBKDF2 密码哈希，六角色编码（PRD §2.1）。"""

    __tablename__ = "system_user"
    __table_args__ = (
        UniqueConstraint("username", name="uk_username"),
        Index("idx_su_role", "role"),
        {"comment": "后台登录用户"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, comment="登录用户名（唯一）")
    # 格式 pbkdf2$<iterations>$<salt_hex>$<hash_hex>，见 app/security.py
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False, comment="PBKDF2-SHA256 密码哈希")
    role: Mapped[str] = mapped_column(String(32), nullable=False, comment="角色编码 admin/ops_manager/store_leader/ops_specialist/viewer/wecom_member")
    wecom_userid: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="关联企微成员 userid（可空）")
    # W3：本部门根（存企微部门 id wecom_dept_id，可空）；DEPT/SUB 档位可见域计算用，
    # 纯后台账号（未绑定 wecom_userid）的部门归属由此字段提供；用户管理 API 可维护
    dept_scope: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="本部门根企微部门 id（DEPT/SUB 可见域计算用，可空）")
    # 角色权限配置（PRD §2.3 用户级覆盖规则 / §3.9 U-05）：账号级数据范围
    # ROLE / SELF / DEPT / SUB / ALL。写入时恒写显式值；读取时 NULL 视同 ROLE（存量行与防御）
    data_scope_override: Mapped[str | None] = mapped_column(
        String(8), nullable=True, comment="账号级数据范围 ROLE/SELF/DEPT/SUB/ALL（NULL=ROLE 继承角色档位）"
    )
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 启用 / 0 停用")
    failed_login_count: Mapped[int] = mapped_column(nullable=False, default=0, comment="连续登录失败次数（锁定计数）")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="锁定截止时间（连续失败 5 次锁 15 分钟）")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class SystemSession(Base):
    """服务端会话：不透明 token 的 SHA-256 摘要 + 过期时间 + 吊销标记。

    - 会话 TTL 默认 8h（env SCRM_SESSION_TTL_SECONDS 可配），校验时剩余不足半程滑动续期
    - 吊销（logout / 改密 / 管理员踢下线）置 revoked=1，立即失效
    """

    __tablename__ = "system_session"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uk_token_hash"),
        Index("idx_ss_user_id", "user_id"),
        {"comment": "登录会话（不透明 token 摘要存储）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    # token = secrets.token_urlsafe(32)；token_hash = sha256(token) 十六进制（64 字符）
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, comment="token SHA-256 摘要（不存明文）")
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="关联 system_user.id")
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="过期时间")
    revoked: Mapped[int] = mapped_column(nullable=False, default=0, comment="1 已吊销 / 0 有效")
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="创建会话的来源 IP")
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="创建会话的 User-Agent")

    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )


class SystemAuthLog(Base):
    """鉴权审计：登录成功/失败、锁定、登出、改密（PRD §5.2 操作审计的最小落地）。

    绝不记录密码明文与 token；remark 仅存脱敏摘要。
    W3/W4 追加动作：user_create / user_update / user_reset_password / sensitive_view。
    """

    __tablename__ = "system_auth_log"
    __table_args__ = (
        Index("idx_sal_username", "username"),
        Index("idx_sal_create_time", "create_time"),
        {"comment": "鉴权操作审计"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, comment="尝试登录的用户名")
    # login 登录 / logout 登出 / password_change 修改密码
    # W3：user_create / user_update / user_reset_password（用户管理）
    # W4：sensitive_view（敏感字段明文查看）
    action: Mapped[str] = mapped_column(String(32), nullable=False, comment="动作类型")
    # 角色权限配置（PRD §3.10）：role_create / role_update / role_delete
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 成功 / 0 失败")
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="来源 IP")
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="User-Agent")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注（脱敏）")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="操作时间"
    )


# ---------------------------------------------------------------------------
# W4 客户同步 + 客户列表/详情（数据库设计 §2.4 / §2.5 / §2.7）
# 安全（评估报告 §2.1.2）：unionid 库内 AES-GCM 列级加密 + HMAC 盲索引，
# 不存明文；接口层默认脱敏，admin 查看明文走审计（PRD §2.3）
# ---------------------------------------------------------------------------
class WeComCustomer(Base):
    """客户主表：企微同步的客户主数据，按 external_userid 去重（数据库设计 §2.4）。

    - 本地不手工新建客户；status=0 表示全部跟进关系已解除（软失效，保留历史）
    - unionid 列级加密（密文元组 JSON 存 TEXT）+ 盲索引（等值查询/去重校验），
      库内无明文（对设计文档 §2.4 明文 unionid 的安全修订，见评估报告 §2.1.2）
    - local_remark 为本地运营备注（不写回企微，编辑能力属后续 W 包）
    """

    __tablename__ = "wecom_customer"
    __table_args__ = (
        UniqueConstraint("external_userid", name="uk_external_userid"),
        Index("idx_customer_add_way", "add_way"),
        Index("idx_customer_sync_time", "sync_time"),
        Index("idx_customer_status", "status"),
        Index("idx_customer_unionid_blind", "unionid_blind"),
        {"comment": "企微客户主表（external_userid 去重；unionid 加密存储）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    external_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="企微外部联系人 id（去重键）")
    name: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="客户昵称")
    avatar: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="头像 URL")
    type: Mapped[int | None] = mapped_column(nullable=True, comment="1 微信用户 / 2 企业微信用户")
    gender: Mapped[int | None] = mapped_column(nullable=True, comment="0 未知 / 1 男 / 2 女")
    # W4 安全修订：unionid 不存明文——密文元组 + 盲索引双列
    unionid_enc: Mapped[str | None] = mapped_column(Text, nullable=True, comment="unionid 密文元组（AES-GCM 列级加密）")
    unionid_blind: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="unionid HMAC-SHA256 盲索引（等值查询）")
    corp_name: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="客户企业简称")
    corp_full_name: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="客户企业全称")
    add_way: Mapped[int | None] = mapped_column(nullable=True, comment="最新添加来源（add_way 枚举联调固化）")
    local_remark: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="本地运营备注（不写回企微，W5 可编辑，≤500 字）")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 有效 / 0 已失效（全部跟进关系解除）")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComCustomerFollow(Base):
    """客户-跟进成员关系表（多对多，数据库设计 §2.5）。

    - 唯一键 (wecom_userid, external_userid)；快照对比：上次存在本次缺失 → status=0（解除，保留历史）
    - tag_ids 为 JSON 数组字符串（批量接口仅返回 tag_id，标签名解析依赖 W5 标签库同步，
      本阶段存 id、展示层降级）
    - member_id 冗余指向 wecom_member.id（同步时成员未入库则自动建占位行），行级数据权限按此过滤
    """

    __tablename__ = "wecom_customer_follow"
    __table_args__ = (
        UniqueConstraint("wecom_userid", "external_userid", name="uk_userid_external"),
        # (customer_id, status) 复合索引：客户可见性 EXISTS / 跟进明细的主访问路径。
        # 单独的 idx_cf_status 选择性极差（status=1 ≈ 全表），W4 P1 性能修复
        Index("idx_cf_customer_status", "customer_id", "status"),
        Index("idx_cf_member_id", "member_id"),
        Index("idx_cf_external_userid", "external_userid"),
        Index("idx_cf_add_time", "add_time"),
        Index("idx_cf_status", "status"),
        # 覆盖索引（迁移 0006，2026-11-26 列表慢查询修复，实测见 docs/perf_list_query_2026-11-26.md）：
        # (status, customer_id, add_time) —— 看板客户总数 count(distinct customer_id) 与客户列表
        #   排序子查询 min(add_time) group by customer_id 的纯索引路径（原走 idx_cf_status 逐行回表）
        # (member_id, status, customer_id) —— 行级可见域半连接的纯索引路径（以 member_id 前导，
        #   兼容原 idx_cf_member_id 用途）
        Index("idx_cf_status_customer_add", "status", "customer_id", "add_time"),
        Index("idx_cf_member_status_customer", "member_id", "status", "customer_id"),
        {"comment": "客户-跟进成员关系（多对多，软解除）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    customer_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="关联 wecom_customer.id")
    external_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="冗余客户 external_userid")
    member_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="关联 wecom_member.id（未入库时同步建占位行）")
    wecom_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="跟进成员 userid")
    follow_state: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="跟进状态（企微 state，枚举联调固化）")
    add_way: Mapped[int | None] = mapped_column(nullable=True, comment="该关系下的添加来源")
    add_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="该关系添加时间")
    wecom_remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="企微侧备注（externalcontact 返回）")
    oper_userid: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="操作者 userid")
    # JSON 数组字符串，如 ["etXXX","etYYY"]；名称解析 W5 后补全
    tag_ids: Mapped[str | None] = mapped_column(Text, nullable=True, comment="该关系的企微标签 id 列表（JSON）")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 有效 / 0 已解除")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComFollowLossEvent(Base):
    """跟进关系解除事件流水（方案 C，2026-11-30）。

    - 背景：wecom_customer_follow.status 是「当前状态」而非事件——重新添加会覆盖回 1，
      历史解除证据丢失；官方 92132 只有聚合数、92994 不返回删除时间，客户级流失明细
      只能靠本地快照差异，因此解除时追加事件行（不覆盖、可追溯、可累加）。
    - 写入点：release_stale_follows（全量/增量/事件三路径共用的唯一 1→0 落库点），
      同事务追加，幂等由 uk_userid_external_loss_time 防呆（同任务重入不会重复）。
    - 11-25 17:14 起的存量 status=0 行由迁移 0009 一次性回填；更早历史官方无明细接口，
      无法补回。
    """

    __tablename__ = "wecom_follow_loss_event"
    __table_args__ = (
        UniqueConstraint("wecom_userid", "external_userid", "loss_time", name="uk_fle_uid_euid_loss_time"),
        Index("idx_fle_loss_time", "loss_time"),
        Index("idx_fle_member_id", "member_id"),
        Index("idx_fle_external_userid", "external_userid"),
        Index("idx_fle_loss_type", "loss_type"),
        {"comment": "跟进关系解除事件流水（1→0 追加，不覆盖）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    customer_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="解除时快照 wecom_customer.id")
    external_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="客户 external_userid")
    member_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="解除时快照 wecom_member.id（行级权限按此过滤）")
    wecom_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="解除前的跟进成员 userid")
    follow_state: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="解除时快照跟进状态")
    add_way: Mapped[int | None] = mapped_column(nullable=True, comment="解除时快照添加来源")
    add_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="解除时快照关系添加时间")
    loss_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="解除发现时间（增量同步发现 1→0 的时刻）")
    sync_task_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="发现解除的同步任务 id")
    # 解除原因分类（0025，2026-12-07）：落库时一律 unknown，由 app/loss_classify
    # 增量/回填判定——oper_type=2 删除日志昵称匹配 → employee_delete；客户当前被
    # 其他成员以 add_way∈{201,202} 持有 → transfer；否则 unknown。
    # 客户删除/拉黑员工侧企微无客户级标识，不做伪标识（见 migrations/versions/0025）。
    loss_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unknown", server_default="unknown",
        comment="解除原因：transfer / employee_delete / unknown",
    )
    match_confidence: Mapped[str | None] = mapped_column(
        String(16), nullable=True, comment="判定置信度：high / medium / low"
    )
    match_detail: Mapped[str | None] = mapped_column(
        String(255), nullable=True, comment="判定依据摘要"
    )

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComCorpTag(Base):
    """企业标签库（数据库设计 §2.7，W5）：get_corp_tag_list 全量同步落库。

    - tag_id 唯一（企微侧标签 id）；tag_type：1 企业标签 / 3 规则组标签
      （规则组标签照常落库，展示层标注；本地新建仅允许 type=1，PRD C-05）
    - 快照软删：本次同步未出现 → status=0（企微侧已删除；标签体量小保留历史）
    - 标签名解析：wecom_customer_tag.tag_id → 本表 tag_name（未同步标签库时
      展示层回退 tag_id，兼容口径）
    """

    __tablename__ = "wecom_corp_tag"
    __table_args__ = (
        UniqueConstraint("tag_id", name="uk_tag_id"),
        Index("idx_corp_tag_group_id", "group_id"),
        Index("idx_corp_tag_type", "tag_type"),
        Index("idx_corp_tag_status", "status"),
        {"comment": "企业标签库（tag_id 唯一；规则组标签 type=3 仅展示）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    tag_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="企微标签 id（去重键）")
    tag_name: Mapped[str] = mapped_column(String(64), nullable=False, comment="标签名")
    group_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="标签组 id（未分组 NULL）")
    group_name: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="标签组名")
    tag_type: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 企业标签 / 3 规则组标签")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 有效 / 0 企微侧已删除（软删）")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComCustomerTag(Base):
    """客户-标签关联表（数据库设计 §2.7）：客户级标签聚合（各跟进关系 tag_ids 的并集）。

    标签名解析依赖 W5 企业标签库（wecom_corp_tag）同步；本阶段只存 tag_id。
    """

    __tablename__ = "wecom_customer_tag"
    __table_args__ = (
        UniqueConstraint("customer_id", "tag_id", name="uk_customer_tag"),
        Index("idx_ct_tag_id", "tag_id"),
        {"comment": "客户-标签关联（tag_id 维度）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    customer_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="关联 wecom_customer.id")
    tag_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="企微标签 id")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近同步时间")


class WeComCustomerRuleTag(Base):
    """客户标签名称落库表（W41/W43）：存 92114 type=2 个人标签与 type=3 规则组标签的 tag_name。

    规则组标签库接口不可调用，名称只能从客户详情读取；个人标签（type=2）同样
    只出现在客户详情里，与规则组标签同一次读取即可带出，共用本表（tag_type 区分，
    group_name 存个人标签分组名）。企业标签走企业标签库（type=1 不落本表）。
    列表/详情读本表。客户增量、全量、初始化每轮按额度补齐（SCRM_RULE_TAG_SYNC_BUDGET），
    打开详情时若超过 TTL（SCRM_RULE_TAG_TTL_DAYS，默认 7 天）再拉这一个客户。
    空结果不插行，但写 state（tag_count=0），避免无标签客户被反复刷新。
    """

    __tablename__ = "wecom_customer_rule_tag"
    __table_args__ = (
        Index("idx_crt_external", "external_userid"),
        {
            "comment": "客户标签名称（92114 type=2 个人 / type=3 规则组 tag_name）",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    external_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="外部联系人 userid")
    follow_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="跟进成员（企业成员）userid")
    group_name: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="个人标签分组名（tag_type=2）；规则组标签为空")
    tag_name: Mapped[str] = mapped_column(String(128), nullable=False, comment="标签名称（92114 tags[].tag_name）")
    tag_type: Mapped[int] = mapped_column(nullable=False, default=3, comment="2 个人标签 / 3 规则组标签")
    fetched_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="最近拉取时间")


class WeComCustomerRuleTagState(Base):
    """规则组标签拉取状态表（W41）：每客户一行，记录最近一次 92114 拉取时间。

    独立于标签行表的原因：无标签客户标签行恒为空，若无 state 行会被
    「缺失即过期」判定反复刷新；本表以 fetched_at 单行承载 TTL 判定。
    """

    __tablename__ = "wecom_customer_rule_tag_state"
    __table_args__ = (
        Index("idx_crts_fetched", "fetched_at"),
        {
            "comment": "客户规则组标签拉取状态（TTL 判定）",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )

    external_userid: Mapped[str] = mapped_column(String(64), primary_key=True, comment="外部联系人 userid")
    fetched_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="最近拉取时间")
    tag_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, comment=">=0 最近一次成功拉取的规则组标签数；-1 最近一次拉取失败（走失败短 TTL）")


class WeComRuleTagName(Base):
    """规则组标签 id → 名称。全客户共用，一种标签只拉一次客户详情。"""

    __tablename__ = "wecom_rule_tag_name"
    __table_args__ = (
        {
            "comment": "规则组标签名称目录（st 标签 id → 92114 type=3 tag_name）",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )

    tag_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="规则组标签 id（st…）")
    tag_name: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="规则组标签名称；空表示尚未取到")
    sample_external_userid: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="一个带有该标签的客户，供补名称时拉详情"
    )
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近一次尝试取名称的时间")


class WeComRuleTagScan(Base):
    """规则组标签 id 全库扫描进度。扫过之后增量只看新写入的客户。"""

    __tablename__ = "wecom_rule_tag_scan"
    __table_args__ = (
        {"comment": "规则组标签 id 扫描标记", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, comment="固定为 1")
    scanned_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近一次扫完跟进关系标签 id 的时间")


# ---------------------------------------------------------------------------
# W6 客户群同步 + 群列表/详情（数据库设计 §2.6 客户群/群成员）
# 行级数据权限：群主 owner_member_id ∈ 可见成员集合（apply_follow_member_scope
# 注入字面量集合，配 (owner_member_id, status) 复合索引——W4 P1 性能教训）
# 安全：外部成员 unionid 沿用 W4 列级加密 + 盲索引，库内无明文
# ---------------------------------------------------------------------------
class WeComGroupChat(Base):
    """客户群主表：groupchat/list（按群主分批 + cursor 分页）+ groupchat/get 详情
    落库，chat_id 唯一。

    - 快照对比：群主在白名单内但本次 list 未出现 → status=0（解散，软失效保留历史）
    - owner_member_id 冗余指向 wecom_member.id（群主未入库时同步建占位行），
      行级数据权限按此过滤（群可见 ⟺ 群主 ∈ 可见成员集合）
    """

    __tablename__ = "wecom_group_chat"
    __table_args__ = (
        UniqueConstraint("chat_id", name="uk_chat_id"),
        # (owner_member_id, status) 复合索引：行级可见域 IN 字面量集合的主访问路径
        # （W4 P1：单列 owner 索引配 status 过滤会退化为大量回表，复合索引一次命中）
        Index("idx_gc_owner_member_status", "owner_member_id", "status"),
        Index("idx_gc_owner_userid", "owner"),
        Index("idx_gc_status", "status"),
        Index("idx_gc_create_time", "create_time"),
        {"comment": "客户群主表（chat_id 唯一；行级按群主 owner_member_id 过滤）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    chat_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="客户群 id（企微侧唯一）")
    name: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="群名称")
    owner: Mapped[str] = mapped_column(String(64), nullable=False, comment="群主 userid（企微侧）")
    owner_member_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, comment="群主本地成员 id（wecom_member.id，未入库时同步建占位行）"
    )
    member_count: Mapped[int] = mapped_column(nullable=False, default=0, comment="当前成员数（含群主）")
    notice: Mapped[str | None] = mapped_column(Text, nullable=True, comment="群公告")
    create_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="群创建时间")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 正常 / 0 已解散（快照软失效）")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time_audit: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComGroupMember(Base):
    """客户群成员表（群-成员关系）：groupchat/get 的 member_list 落库，
    (chat_id, member_userid) 唯一。

    - member_type：1 企业成员（userid 为企微账号）/ 2 外部联系人（userid 为 external_userid）
    - 外部成员 unionid 列级加密 + 盲索引（同 W4 客户主表口径，库内无明文）
    - 快照对比：本次 member_list 未出现的有效成员 → status=0（退群/被移出，软失效）
    """

    __tablename__ = "wecom_group_member"
    __table_args__ = (
        UniqueConstraint("chat_id", "member_userid", name="uk_chat_member"),
        Index("idx_gm_chat_id", "chat_id"),
        Index("idx_gm_member_userid", "member_userid"),
        Index("idx_gm_status", "status"),
        {"comment": "客户群成员（chat_id+member_userid 唯一；外部成员 unionid 加密存储）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    chat_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="关联客户群 chat_id")
    member_userid: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="成员 userid（内部=企微账号 / 外部=external_userid）"
    )
    member_type: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 企业成员 / 2 外部联系人")
    unionid_enc: Mapped[str | None] = mapped_column(Text, nullable=True, comment="外部成员 unionid 密文元组（AES-GCM 列级加密）")
    unionid_blind: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="unionid HMAC-SHA256 盲索引（等值查询）")
    join_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="入群时间")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 在群 / 0 已退群/被移出（快照软失效）")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComGroupTag(Base):
    """客户群本地标签（G-01：企微群接口不返回标签，本地维护）。

    - 整体替换语义：PUT /groups/{chat_id}/tags 先删后插，行即该群标签全集
    - 数据来源为本地人工维护（口径同门店映射/客户打标的本地维护模式），
      同步引擎不写入本表、不覆盖
    """

    __tablename__ = "wecom_group_tag"
    __table_args__ = (
        UniqueConstraint("chat_id", "tag_name", name="uk_group_tag"),
        Index("idx_group_tag_chat", "chat_id"),
        {"comment": "客户群本地标签（chat_id+tag_name 唯一；本地维护，同步不覆盖）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    chat_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="客户群 chat_id")
    tag_name: Mapped[str] = mapped_column(String(32), nullable=False, comment="标签名（展示级，不做字典约束）")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )


class WeComMsgTask(Base):
    """群发任务主表：add_msg_template 创建的任务记录。

    - msgid：企微返回的群发任务 id（成功后唯一；失败任务 msgid 为 NULL）
    - status 状态机：draft→created（待成员确认）→confirming（确认中）
      →done（全员已发送）/partial（部分或全部失败）/canceled（确认前本地取消）/failed（企微创建失败）
    - target_* JSON 圈选快照：single 指定客户（external_userids）/ group 按客户群（chat_ids）
    - 频控预检：当月接收条数估算超限 → 409 风险提示，force 确认后创建并 risk_noted=1
    """

    __tablename__ = "wecom_msg_task"
    __table_args__ = (
        UniqueConstraint("msgid", name="uk_msg_msgid"),
        Index("idx_msg_status", "status"),
        Index("idx_msg_create_time", "create_time"),
        Index("idx_msg_creator", "creator_userid"),
        {"comment": "批量群发任务（msgid 企微任务 id；状态机由回执轮询推进）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    task_name: Mapped[str] = mapped_column(String(128), nullable=False, comment="任务名称")
    msgid: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="企微群发任务 id（创建成功后回填）")
    chat_type: Mapped[str] = mapped_column(String(16), nullable=False, comment="single 单聊 / group 群聊")
    target_type: Mapped[str] = mapped_column(String(16), nullable=False, comment="圈选方式：all 全部 / tag 标签 / specify 指定")
    tag_filter: Mapped[str | None] = mapped_column(Text, nullable=True, comment="标签圈选 JSON：[[tag_id,...],...] 组内 OR 组间 AND")
    external_userids: Mapped[str | None] = mapped_column(Text, nullable=True, comment="single+specify 圈选客户 external_userid JSON 数组")
    chat_ids: Mapped[str | None] = mapped_column(Text, nullable=True, comment="group 圈选客户群 chat_id JSON 数组")
    sender_userids: Mapped[str] = mapped_column(Text, nullable=False, comment="发送成员 userid JSON 数组")
    allow_select: Mapped[bool] = mapped_column(nullable=False, default=True, comment="是否允许成员自行选择客户发送")
    text_content: Mapped[str | None] = mapped_column(Text, nullable=True, comment="文本内容（≤4000 字节）")
    attachments: Mapped[str | None] = mapped_column(Text, nullable=True, comment="附件 JSON 数组（image/link/miniprogram/video/file，≤9 个）")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="created", comment="created/confirming/done/partial/canceled/failed"
    )
    fail_errcode: Mapped[int | None] = mapped_column(nullable=True, comment="创建失败企微 errcode")
    fail_errmsg: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="创建失败企微 errmsg")
    target_count: Mapped[int] = mapped_column(nullable=False, default=0, comment="圈选目标数（客户数或群数，行级过滤后）")
    risk_noted: Mapped[bool] = mapped_column(nullable=False, default=False, comment="频控超限风险已确认（force 创建）")
    creator_userid: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="创建人企微成员 userid（纯后台账号为 NULL）"
    )
    cancel_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="取消时间（确认前本地取消）")
    last_receipt_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近回执拉取时间")
    last_poll_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近轮询时间")
    poll_count: Mapped[int] = mapped_column(nullable=False, default=0, comment="累计轮询次数")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMsgReceipt(Base):
    """群发任务成员级回执表：get_groupmsg_task 的 detail_list 落库。

    - (msg_task_id, member_userid) 唯一：一个成员对一任务一条回执
    - send_status 企微语义：0 待发送 / 1 已发送 / 2 因客户不是好友失败 / 3 因客户已经收到失败 / 4 因客户已收到其他消息失败
    - 状态机推进依据：total/sent/pending 由本表聚合计算
    """

    __tablename__ = "wecom_msg_receipt"
    __table_args__ = (
        UniqueConstraint("msg_task_id", "member_userid", name="uk_msgtask_member"),
        Index("idx_mr_msg_task_id", "msg_task_id"),
        Index("idx_mr_member_userid", "member_userid"),
        Index("idx_mr_send_status", "send_status"),
        {"comment": "群发任务成员级回执（msg_task_id+member_userid 唯一）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    msg_task_id: Mapped[int] = mapped_column(BigIntPK, nullable=False, comment="关联群发任务 id")
    msgid: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="企微群发任务 id（冗余，便于排查）")
    member_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="发送成员 userid")
    send_status: Mapped[int] = mapped_column(nullable=False, default=0, comment="0 待发送 / 1 已发送 / 2-4 各类失败")
    fail_reason: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="成员发送失败原因（企微返回）")
    send_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="成员实际发送时间")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="回执同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMsgSendDetail(Base):
    """群发触达明细表：get_groupmsg_send_result 的 send_list 落库。

    - target_key 非空列：single=external_userid / group=chat_id（规避 SQLite NULL 唯一性陷阱）
    - (msg_task_id, member_userid, target_key) 唯一：成员×目标一触达一行
    - send_state 企微原始码：0 待发送 / 1 已发送 / 2 非好友失败 / 3 已收到过 / 4 已收到其他消息失败
    """

    __tablename__ = "wecom_msg_send_detail"
    __table_args__ = (
        UniqueConstraint("msg_task_id", "member_userid", "target_key", name="uk_msgdetail_target"),
        Index("idx_ms_msg_task_id", "msg_task_id"),
        Index("idx_ms_member_userid", "member_userid"),
        Index("idx_ms_send_state", "send_state"),
        {"comment": "群发触达明细（msg_task_id+member_userid+target_key 唯一）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    msg_task_id: Mapped[int] = mapped_column(BigIntPK, nullable=False, comment="关联群发任务 id")
    msgid: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="企微群发任务 id（冗余）")
    member_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="发送成员 userid")
    external_userid: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="触达客户 external_userid（single）")
    chat_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="触达客户群 chat_id（group）")
    target_key: Mapped[str] = mapped_column(String(64), nullable=False, comment="目标键：single=external_userid / group=chat_id")
    send_state: Mapped[int] = mapped_column(nullable=False, default=0, comment="0 待发送 / 1 已发送 / 2-4 失败态")
    send_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="触达时间")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="回执同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComStatDaily(Base):
    """客户行为日统计表（数据库设计 §2.12）：get_user_behavior_data 按成员日粒度落库。

    - (stat_date, member_userid) 唯一：幂等可重入（重复拉取覆盖当日）
    - store_dept_id 冗余本地门店部门 id（同步时按「成员→部门树上溯 is_store=1」解析），
      门店/公司维度直接 GROUP BY，查询期不 join 部门树
    - 本地持久化即「不受企微 180 天保留限制」的解决方案：趋势查询上限 180 天（本地有就查本地）
    - reply_percentage / avg_reply_time 官方仅定义单日公式（92132），未定义多天聚合口径且不返回
      分子分母；区间值本地取「成员日」简单平均（routers/stats.py），avg_reply_time 原样存储无换算
    """

    __tablename__ = "wecom_stat_daily"
    __table_args__ = (
        UniqueConstraint("stat_date", "member_userid", name="uk_stat_date_member"),
        Index("idx_sd_store_date", "store_dept_id", "stat_date"),
        Index("idx_sd_stat_date", "stat_date"),
        Index("idx_sd_member_userid", "member_userid"),
        # 成员排行路径（member_userid IN + stat_date 区间）：成员前导、日期在索引内过滤
        Index("idx_sd_member_date", "member_userid", "stat_date"),
        # 覆盖索引（迁移 0018，慢查询收口）：overview/trend/member-rank 的
        # 日期 range + 成员/门店过滤 + 全部聚合列均在索引内，消除 65 万行回表
        Index(
            "idx_sd_cover",
            "stat_date",
            "member_userid",
            "store_dept_id",
            "new_contact_cnt",
            "negative_feedback_cnt",
            "chat_cnt",
            "message_cnt",
            "reply_percentage",
            "avg_reply_time",
        ),
        {"comment": "客户行为日统计（成员日粒度；门店经冗余列聚合）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    stat_date: Mapped[date] = mapped_column(Date, nullable=False, comment="统计日期")
    member_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="企微成员 userid")
    store_dept_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, comment="归属门店本地部门 id（部门树上溯 is_store=1，无则 NULL）"
    )
    new_contact_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="新增客户数")
    negative_feedback_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="客户删除/拉黑次数")
    chat_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="聊天总数")
    message_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="消息总数")
    reply_percentage: Mapped[float | None] = mapped_column(
        Numeric(6, 2), nullable=True, comment="平均回复率（%）"
    )
    avg_reply_time: Mapped[int | None] = mapped_column(nullable=True, comment="平均首次回复时长（分钟，企微 92132 原值）")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComGroupStatDaily(Base):
    """客户群数据日统计表（92133，group_stat_design §3.1）：按群主日粒度落库。

    - (stat_date, owner_userid) 唯一：幂等可重入（重复拉取覆盖当日，T-1 口径）
    - store_dept_id 冗余本地门店部门 id（同步时按「群主→部门树上溯 is_store=1」
      解析，复用 W8 解析器），门店/公司维度直接 GROUP BY，查询期不 join 部门树
    - 本地持久化即「不受企微 180 天保留限制」的解决方案（92133 侧仅保留 180 天）
    - 某群主当日无群数据时企微不返回该群主行——空行是正常现象，不落 0 行
      （避免污染「有数据群主数」统计）
    - 字段口径（12-02 对线上 68 万相邻日行对实测，勿只看官方文档「截至当天」措辞）：
      * new_chat_cnt / new_member_cnt / msg_total / chat_has_msg / member_has_msg = **当日值**
        （逐日升降各半），区间聚合 = 按日 SUM（活跃群取日均）
      * chat_total / member_total = **截至当天的累计值**（基本单调），区间聚合 = 期末快照（取末日 / max）
      官方 92133 文档对 msg_total / chat_has_msg 也写「截至当天」，但接口实际按日返回，以实测为准。
    """

    __tablename__ = "wecom_group_stat_daily"
    __table_args__ = (
        UniqueConstraint("stat_date", "owner_userid", name="uk_gsd_date_owner"),
        Index("idx_gsd_store_date", "store_dept_id", "stat_date"),
        Index("idx_gsd_date", "stat_date"),
        Index("idx_gsd_owner", "owner_userid"),
        {"comment": "客户群数据日统计（92133 按群主日粒度；门店经冗余列聚合）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    stat_date: Mapped[date] = mapped_column(Date, nullable=False, comment="统计日期（T-1 口径）")
    owner_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="群主企微 userid")
    store_dept_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, comment="群主归属门店本地部门 id（部门树上溯 is_store=1，无则 NULL）"
    )
    new_chat_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="新增客户群数量")
    chat_total: Mapped[int] = mapped_column(nullable=False, default=0, comment="截至当天客户群总数（期末快照）")
    chat_has_msg: Mapped[int] = mapped_column(nullable=False, default=0, comment="截至当天有发过消息的群数量")
    new_member_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="客户群新增群人数")
    member_total: Mapped[int] = mapped_column(nullable=False, default=0, comment="截至当天群总人数")
    member_has_msg: Mapped[int] = mapped_column(nullable=False, default=0, comment="截至当天有发过消息的群成员数")
    msg_total: Mapped[int] = mapped_column(nullable=False, default=0, comment="截至当天群消息总数")
    migrate_trainee_chat_cnt: Mapped[int] = mapped_column(
        nullable=False, default=0, comment="新增迁移群数（仅教培行业返回，非教培恒 0；前端不展示）"
    )

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComAlertRule(Base):
    """预警规则表（数据库设计 §2.13，PRD S-04）。

    - metric：negative_feedback（拉黑/删除）/ new_contact（新增）
    - dimension：store（门店聚合）/ member（成员粒度）
    - compare：>= / <=
    - stat_period：day（当日）/ n_days（近 N 日窗口聚合）
    - scope：JSON 生效范围（维度对应的门店部门 id / 成员 userid 列表，空=全部）
    - notify_targets：JSON 通知对象（后台用户名列表，'*' 表示全员）
    - 通知渠道：本包仅站内（预警记录即通知列表）；企微消息/邮件留接口位（NOTIFY_CHANNELS）
    """

    __tablename__ = "wecom_alert_rule"
    __table_args__ = (
        Index("idx_ar_status", "status"),
        Index("idx_ar_dimension", "dimension"),
        {"comment": "预警规则（指标+维度+阈值+周期+范围+通知对象）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    rule_name: Mapped[str] = mapped_column(String(64), nullable=False, comment="规则名称")
    metric: Mapped[str] = mapped_column(String(32), nullable=False, comment="指标：negative_feedback / new_contact")
    dimension: Mapped[str] = mapped_column(String(16), nullable=False, comment="维度：store / member")
    threshold: Mapped[int] = mapped_column(nullable=False, comment="阈值")
    compare: Mapped[str] = mapped_column(String(4), nullable=False, default=">=", comment="比较方向 >= / <=")
    stat_period: Mapped[str] = mapped_column(String(8), nullable=False, default="day", comment="统计周期：day / n_days")
    stat_period_n: Mapped[int | None] = mapped_column(nullable=True, comment="近 N 日（stat_period=n_days 时必填）")
    scope: Mapped[str | None] = mapped_column(Text, nullable=True, comment="生效范围 JSON（门店部门 id / 成员 userid 列表，空=全部）")
    notify_targets: Mapped[str | None] = mapped_column(Text, nullable=True, comment="通知对象 JSON（后台用户名列表，'*'=全员）")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 启用 / 0 停用（停用不评估）")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComAlertRecord(Base):
    """预警记录表（数据库设计 §2.13，PRD S-05）：命中即通知（站内=本列表+未读=未处理）。

    - uk_rule_date_key (alert_rule_id, hit_date, dimension_key) 唯一：
      **同规则同周期不重复推送**（去重键；dimension_key 非空列规避 SQLite NULL 唯一性陷阱，
      口径同 W7 target_key）
    - rule_snapshot：命中时的规则快照 JSON（规则被改/删后记录仍可读，追溯）
    - status：0 未处理（=未读）/ 1 已处理
    - 命中周期（period_key）：day 规则 = hit_date 当日；n_days 规则 = 命中时刻的近 N 日窗口，
      去重键以 hit_date 为准——同一 hit_date 内多次评估只一条，跨日再评估生成新记录
    """

    __tablename__ = "wecom_alert_record"
    __table_args__ = (
        UniqueConstraint("alert_rule_id", "hit_date", "dimension_key", name="uk_rule_date_key"),
        Index("idx_arec_rule_id", "alert_rule_id"),
        Index("idx_arec_status", "status"),
        Index("idx_arec_hit_date", "hit_date"),
        {"comment": "预警记录（同规则同周期去重；站内通知=本列表）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    alert_rule_id: Mapped[int] = mapped_column(BigIntPK, nullable=False, comment="关联预警规则 id")
    rule_name: Mapped[str] = mapped_column(String(64), nullable=False, comment="规则名快照")
    rule_snapshot: Mapped[str | None] = mapped_column(Text, nullable=True, comment="命中时规则快照 JSON（指标/阈值/周期/范围/通知对象）")
    hit_value: Mapped[int] = mapped_column(nullable=False, comment="命中值（聚合指标值）")
    hit_date: Mapped[date] = mapped_column(Date, nullable=False, comment="命中日期（去重键之一）")
    dimension_key: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="命中的门店部门 id / 成员 userid（非空列，去重键之一）"
    )
    period_key: Mapped[str] = mapped_column(String(32), nullable=False, default="day", comment="命中周期标识（day / n_days:N）")
    # V1.05 处置四态（映射见 app/alert_disposition.py）：0 pending / 1 resolved / 2 ignored / 3 claimed
    status: Mapped[int] = mapped_column(nullable=False, default=0, comment="0 待处置 / 1 已处理 / 2 已忽略 / 3 已认领")
    handle_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="处理时间")
    handle_user: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="处理人（后台用户名）")
    handle_note: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="处置说明（忽略必填原因，0015）")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="触发时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


# ---------------------------------------------------------------------------
# W9 客户分配/转移 + 获客自动化（数据库设计 §2.14 / §2.9）
# ---------------------------------------------------------------------------
class WeComTransferRecord(Base):
    """客户转移记录表（数据库设计 §2.14）：每次「客户/群」继承动作一行，逐项留痕。

    - transfer_type：customer（客户继承，在职/离职共用） / group（客户群转移）
    - external_userid / chat_id：两类记录二选一填写（另一列空串占位，
      规避 SQLite NULL 查询陷阱，口径同 W8 dimension_key）
    - status：pending（企微受理中，未确认）/ done（成功）/ failed（失败）
      —— transfer 逐客户 errcode 0/81051 → done，其余 → failed；
      groupchat/transfer 不在 failed_chat_list → done
    - err_code / err_msg：企微逐项返回的错误码与脱敏错误信息（偏离数据库设计
      原始字段集，理由：逐客户 errcode 必须落库展示才能支撑「逐项结果如实」
      的验收口径与审计追溯）
    - 行级数据权限：from_userid / to_userid ∈ 可见成员（routers/transfers.py 注入）
    """

    __tablename__ = "wecom_transfer_record"
    __table_args__ = (
        Index("idx_tr_type", "transfer_type"),
        Index("idx_tr_status", "status"),
        Index("idx_tr_from_userid", "from_userid"),
        Index("idx_tr_to_userid", "to_userid"),
        Index("idx_tr_external_userid", "external_userid"),
        Index("idx_tr_chat_id", "chat_id"),
        Index("idx_tr_sync_time", "sync_time"),
        {"comment": "客户/客户群转移记录（逐项留痕，行级按转移双方成员）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    transfer_type: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="customer 客户继承 / group 客户群转移"
    )
    external_userid: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", comment="客户 external_userid（transfer_type=customer 时填写）"
    )
    chat_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", comment="客户群 chat_id（transfer_type=group 时填写）"
    )
    from_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="原成员 userid（移交方）")
    to_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="接替成员 userid / 新群主 userid")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", comment="pending 受理中 / done 成功 / failed 失败"
    )
    err_code: Mapped[int | None] = mapped_column(nullable=True, comment="企微逐项 errcode（成功为 0 或 NULL）")
    err_msg: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="企微逐项错误信息（脱敏）")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="企微返回结果时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComContactWay(Base):
    """渠道活码（联系我）本地表（数据库设计 §2.9）：企微 add_contact_way 成功后落库回显。

    - config_id：企微侧活码配置 id（唯一键；本地不生成，以企微为准）
    - member_userids：使用成员 userid 列表（JSON）
    - auto_tag_ids：扫码自动打标签的企业标签 id 列表（JSON，可选扩展字段）
    - qr_code_url：二维码图片链接（前端 <img> 直显，企微返回后回显）
    - status：1 有效 / 0 已删除（软删保留历史，删除动作已同步企微）
    """

    __tablename__ = "wecom_contact_way"
    __table_args__ = (
        UniqueConstraint("config_id", name="uk_config_id"),
        Index("idx_cw_status", "status"),
        Index("idx_cw_state", "state"),
        {"comment": "渠道活码（联系我；企微 config_id 唯一，二维码回显）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    config_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="企微活码配置 id（唯一）")
    way_name: Mapped[str] = mapped_column(String(64), nullable=False, comment="活码名称（本地 remark 字段承载）")
    way_type: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 单人 / 2 多人")
    scene: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 单聊 / 2 群聊")
    member_userids: Mapped[str | None] = mapped_column(Text, nullable=True, comment="使用成员 userid 列表（JSON）")
    auto_tag: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="自动打标签说明（可选）")
    auto_tag_ids: Mapped[str | None] = mapped_column(Text, nullable=True, comment="扫码自动打标签的企业标签 id 列表（JSON）")
    state: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="渠道标记（企微 state，统计回流用）")
    skip_verify: Mapped[int] = mapped_column(nullable=False, default=1, comment="添加好友免验证 0/1")
    qr_code_url: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="二维码图片链接（企微返回回显）")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 有效 / 0 已删除（软删）")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


# ---------------------------------------------------------------------------
# W10 MySQL 迁移：数据库连接配置（w10_design.md §3.1）
# ---------------------------------------------------------------------------
class WeComDbConfig(Base):
    """数据库连接配置表：MySQL/SQLite 连接参数集中管理，密码信封加密零明文。

    - 全局唯一启用（status=1），切换为「保存 + 重启生效」（v1 不做热切换）
    - 配置表始终维护在本地 SQLite 元数据库中，与业务库解耦
    - password_enc 为 EnvelopeCipher 密文 4 元组 JSON，响应只给 ****
    """

    __tablename__ = "system_db_config"
    __table_args__ = (
        UniqueConstraint("config_name", name="uk_db_config_name"),
        Index("idx_dbcfg_status", "status"),
        {"comment": "数据库连接配置（密码密文存储，重启生效）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    config_name: Mapped[str] = mapped_column(String(64), nullable=False, comment="配置名称")
    db_type: Mapped[str] = mapped_column(String(16), nullable=False, default="mysql", comment="数据库类型（MySQL-only；历史 sqlite 行已废弃）")
    host: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="主机")
    port: Mapped[int | None] = mapped_column(nullable=True, comment="端口")
    database_name: Mapped[str] = mapped_column(String(64), nullable=False, comment="库名")
    username: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="账号")
    password_enc: Mapped[str | None] = mapped_column(Text, nullable=True, comment="密码信封密文元组（零明文）")
    pool_size: Mapped[int] = mapped_column(nullable=False, default=10, comment="连接池大小")
    status: Mapped[int] = mapped_column(nullable=False, default=0, comment="1 启用（重启生效）/ 0 备用；全局唯一启用")
    last_test_ok: Mapped[int | None] = mapped_column(nullable=True, comment="最近测试连接结果 1/0")
    last_test_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近测试时间")
    last_test_msg: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="最近测试信息（脱敏）")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


# ---------------------------------------------------------------------------
# W10 初始化任务（w10_design.md §3.2）：60 万客户规模化初始化（分片 + 断点续跑）
# ---------------------------------------------------------------------------
class WeComCustomerInitTask(Base):
    """客户初始化主任务：分片账 + 客户/关系级统计 + 进度冗余列。

    - 总账仍写 wecom_sync_task（task_type=customer_init）保持统一入口与轮询习惯
    - 进度 = finished_shards / total_shards（分片粒度，避免 60 万对象计数写放大）
    - 状态机：pending → running → completed / failed / canceled / paused
    - failed_shards == 0 → completed；> 0 → failed（remark 标注可恢复，resume 只重跑非 done 分片）
    """

    __tablename__ = "wecom_customer_init_task"
    __table_args__ = (
        Index("idx_cinit_status", "status"),
        {"comment": "客户初始化主任务（分片断点续跑）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    sync_task_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="关联 wecom_sync_task.id（总账统一入口）")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending",
                                        comment="pending / running / paused / completed / failed / canceled")
    total_shards: Mapped[int] = mapped_column(nullable=False, default=0, comment="总分片数")
    finished_shards: Mapped[int] = mapped_column(nullable=False, default=0, comment="已终态分片数（done+failed）")
    failed_shards: Mapped[int] = mapped_column(nullable=False, default=0, comment="失败分片数")
    total_members: Mapped[int] = mapped_column(nullable=False, default=0, comment="白名单成员总数")
    customer_inserted: Mapped[int] = mapped_column(nullable=False, default=0, comment="客户主表新增数")
    customer_updated: Mapped[int] = mapped_column(nullable=False, default=0, comment="客户主表更新数")
    customer_skipped: Mapped[int] = mapped_column(nullable=False, default=0, comment="客户主表无变化数")
    follow_inserted: Mapped[int] = mapped_column(nullable=False, default=0, comment="跟进关系新增数")
    follow_updated: Mapped[int] = mapped_column(nullable=False, default=0, comment="跟进关系更新数")
    follow_released: Mapped[int] = mapped_column(nullable=False, default=0, comment="跟进关系解除数（初始化通常为 0）")
    progress: Mapped[int] = mapped_column(nullable=False, default=0, comment="进度百分比 0-100（冗余，查询免聚合）")
    start_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="开始时间")
    end_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="结束时间")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注（脱敏）")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComCustomerInitShard(Base):
    """客户初始化分片账：一行 = 一个 ≤100 成员批次（独立事务边界）。

    - 断点续跑语义：shard 独立 commit，失败标 failed 不回滚其它分片、不整装重来
    - attempt 记录重试次数（SCRM_INIT_SHARD_RETRY 默认 2，指数退避复用 retry.py 口径）
    - 进程崩溃恢复：启动/恢复时将残留 running 分片置回 pending
    """

    __tablename__ = "wecom_customer_init_shard"
    __table_args__ = (
        UniqueConstraint("init_task_id", "shard_index", name="uk_init_shard"),
        Index("idx_shard_status", "status"),
        {"comment": "客户初始化分片（≤100 成员/片，独立事务）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    init_task_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="关联 wecom_customer_init_task.id")
    shard_index: Mapped[int] = mapped_column(nullable=False, comment="分片序号（0 起）")
    member_userids: Mapped[str] = mapped_column(Text, nullable=False, comment="成员 userid JSON 数组（≤100）")
    member_count: Mapped[int] = mapped_column(nullable=False, default=0, comment="成员数")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending",
                                        comment="pending / running / done / failed")
    attempt: Mapped[int] = mapped_column(nullable=False, default=0, comment="已尝试次数（含失败重试）")
    error_code: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="失败错误码（脱敏）")
    error_msg: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="失败信息（脱敏）")
    started_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近一次开始时间")
    finished_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="终态时间")


# ---------------------------------------------------------------------------
# W10 T4：事件增量（w10_design.md §3.3 wecom_event 落表）
# ---------------------------------------------------------------------------
class WeComEvent(Base):
    """企微事件落表（change_external_contact 等变更事件统一收敛，消费侧形态无关）。

    - dedup_key 唯一约束防重放：有 MsgId 用 MsgId，否则 change_type:external_userid:
      wecom_userid:create_time 复合派生键 SHA1；唯一键冲突 = 重复投递，静默 skip
    - status 状态机：pending → processed / failed / skipped（failed 可 replay 置回 pending）
    - raw_body 为解密后原始报文（回调报文含 external_userid 非敏感，可明文落库，
      设计 §3.3 口径；无 unionid）
    """

    __tablename__ = "wecom_event"
    __table_args__ = (
        UniqueConstraint("dedup_key", name="uk_event_dedup"),
        Index("idx_event_status", "status"),
        Index("idx_event_type", "event_type"),
        Index("idx_event_create", "create_time"),
        {"comment": "企微事件落表（回调/长连接统一收敛）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False,
                                        comment="callback_url / long_connection")
    event_type: Mapped[str] = mapped_column(String(64), nullable=False,
                                            comment="change_type：add_external_contact / del_follow_user / ...")
    dedup_key: Mapped[str] = mapped_column(String(128), nullable=False,
                                           comment="MsgId 或派生复合键 SHA1（防重放唯一约束）")
    external_userid: Mapped[str | None] = mapped_column(String(64), nullable=True,
                                                        comment="客户 external_userid")
    wecom_userid: Mapped[str | None] = mapped_column(String(64), nullable=True,
                                                     comment="跟进成员 userid")
    raw_body: Mapped[str] = mapped_column(Text, nullable=False,
                                          comment="解密后原始报文（回调报文非敏感，无 unionid）")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending",
                                        comment="pending / processed / failed / skipped")
    retry_count: Mapped[int] = mapped_column(nullable=False, default=0,
                                             comment="处理重试计数（detail 拉取失败回 pending 时累加）")
    error_msg: Mapped[str | None] = mapped_column(String(255), nullable=True,
                                                  comment="失败信息（脱敏）")
    process_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True,
                                                          comment="最近一次处理时间")

    # 审计字段（统一规范）
    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="wecom",
                                         comment="创建人（事件落表固定 wecom）")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="wecom",
                                         comment="更新人（消费器固定 consumer）")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(),
        comment="更新时间",
    )


# ---------------------------------------------------------------------------
# W11 会话内容存档（chatarchive_backend_tasks.md §2.5 / 方案 §4）
# - 6 张新表：凭证多版本配置 / 存档员工 / 消息 / 游标 / 日统计 / 死信
# - 索引统一 uk_ca_*/idx_ca_* 前缀（兼容 SQLite 索引名全局命名空间，避撞名）
# - secret / 私钥 / 正文明文均以 EnvelopeCipher 密文元组落库（本地 AES-GCM），
#   与企微协议解密（app/crypto_archive.py 的 RSA/AES-CBC）严格分离
# ---------------------------------------------------------------------------
class WeComChatArchiveConfig(Base):
    """会话存档独立凭证 + RSA 多版本私钥配置（方案 §4.1）。

    - 会话存档 secret 与客户联系/自建应用 secret 严格隔离，token scope 恒为 chatarchive
    - 同一 config_name 下按 publickey_ver 多版本共存：新公钥 → 新行 status=1，
      旧行 status=0 灰度保留（轮换时旧私钥仍可用于解密历史消息）
    - rsa_public_key 为 PEM 明文（公钥非敏感）；archive_secret_enc / rsa_private_key_enc
      为 EnvelopeCipher 密文元组（库内零明文）
    """

    __tablename__ = "wecom_chat_archive_config"
    __table_args__ = (
        UniqueConstraint("config_name", "publickey_ver", name="uk_ca_config_name_ver"),
        Index("idx_ca_cfg_status", "status"),
        {"comment": "会话存档凭证与 RSA 私钥多版本配置（secret/私钥密文存储）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    config_name: Mapped[str] = mapped_column(String(64), nullable=False, comment="配置名称")
    publickey_ver: Mapped[int] = mapped_column(nullable=False, comment="公钥版本号（企微返回 publickey_ver，用于选对应私钥）")
    archive_secret_enc: Mapped[str] = mapped_column(Text, nullable=False, comment="会话存档 secret 密文元组")
    rsa_public_key: Mapped[str] = mapped_column(Text, nullable=False, comment="RSA 公钥 PEM（明文，上传企微后台）")
    rsa_private_key_enc: Mapped[str] = mapped_column(Text, nullable=False, comment="RSA 私钥 PEM 密文元组")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 启用 / 0 灰度保留（旧版本私钥）")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注")

    # 审计字段（统一规范）
    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComChatArchiveMember(Base):
    """存档员工白名单（方案 §4.2）。

    - member_id 指向 wecom_member.id（本地成员），wecom_userid 冗余便于联查
    - scope：all 全部 / customer 仅客户 / internal 仅内部（本期保留枚举，行级统一按 status=1）
    - 行级数据权限：会话消息可见 ⟺ (sender OR receiver) ∈ 可见成员 ∩ 本表 status=1 员工
    """

    __tablename__ = "wecom_chat_archive_member"
    __table_args__ = (
        UniqueConstraint("member_id", name="uk_ca_member"),
        Index("idx_ca_member_userid", "wecom_userid"),
        {"comment": "会话存档员工白名单（行级权限交集）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    member_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="关联 wecom_member.id")
    wecom_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="企微成员 userid（冗余）")
    scope: Mapped[str] = mapped_column(String(16), nullable=False, default="all", comment="all 全部 / customer 仅客户 / internal 仅内部")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 启用 / 0 停用")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注")

    # 审计字段（统一规范）
    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComChatArchiveMsg(Base):
    """会话存档消息主表（方案 §4.3）。

    - msgid 唯一（去重键，页级 commit + upsert 幂等）
    - content_enc：整段 content JSON 的 EnvelopeCipher 密文（本地 AES-GCM）
    - content_hash = blind_index(msgid)：仅用于等值去重校验（用户裁决口径，
      非正文模糊搜索——正文模糊搜索明确 P2）
    - sender_type / receiver_type：1 内部 / 2 外部；冗余 sender_member_id /
      sender_customer_id / receiver_member_id / receiver_customer_id 支撑行级过滤与联查
    - receiver_id：单聊 = tolist[0]；群聊占位空串 ""（规避 SQLite NULL 唯一性陷阱，
      口径同 W8 dimension_key）
    - 行级：群聊本期按发送者 sender_member_id 归属（tolist 为 JSON，群接收成员维度留 P2）
    """

    __tablename__ = "wecom_chat_archive_msg"
    __table_args__ = (
        UniqueConstraint("msgid", name="uk_ca_msgid"),
        Index("idx_ca_sender_member_time", "sender_member_id", "msg_time"),
        Index("idx_ca_receiver_member_time", "receiver_member_id", "msg_time"),
        Index("idx_ca_sender_customer_time", "sender_customer_id", "msg_time"),
        Index("idx_ca_receiver_customer_time", "receiver_customer_id", "msg_time"),
        Index("idx_ca_room_time", "room_id", "msg_time"),
        Index("idx_ca_msg_type_time", "msg_type", "msg_time"),
        {"comment": "会话存档消息（msgid 唯一；正文 AES-GCM 加密；行级按发送者归属）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    msgid: Mapped[str] = mapped_column(String(64), nullable=False, comment="企微消息唯一标识（去重键）")
    publickey_ver: Mapped[int] = mapped_column(nullable=False, comment="公钥版本号（按此选私钥解密）")
    action: Mapped[str] = mapped_column(String(16), nullable=False, comment="send 发送 / recall 撤回 / switch 切换")
    msg_type: Mapped[str] = mapped_column(String(16), nullable=False, comment="text/image/voice/video/file/link 等")
    msg_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="消息时间（msgtime 毫秒时间戳转换）")
    sender_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="发送者 userid（内部）或 external_userid（外部）")
    sender_type: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 内部成员 / 2 外部联系人")
    sender_member_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="发送者本地成员 id（内部时）")
    sender_customer_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="发送者本地客户 id（外部时）")
    receiver_type: Mapped[str] = mapped_column(String(16), nullable=False, comment="single 单聊 / group 群聊")
    receiver_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="接收方 userid；群聊占位空串")
    receiver_member_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="接收方本地成员 id（内部时）")
    receiver_customer_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="接收方本地客户 id（外部时）")
    room_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="群聊 roomid")
    tolist: Mapped[str | None] = mapped_column(Text, nullable=True, comment="接收人列表 JSON（群聊 tolist）")
    content_enc: Mapped[str | None] = mapped_column(Text, nullable=True, comment="正文 content JSON 密文元组（本地 AES-GCM）")
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="msgid 盲索引（HMAC，等值去重校验）")
    sdkfileid: Mapped[str | None] = mapped_column(String(256), nullable=True, comment="媒体文件 sdkfileid（媒体类型）")
    media_url: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="本地加密媒体相对路径")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 有效 / 0 无效")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="落库同步时间")

    # 审计字段（统一规范）
    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComChatArchiveCursor(Base):
    """会话存档拉取游标（方案 §4.4）。

    - 单行游标：seq 记录「已成功落库的下一条待拉 seq」，页级与消息同事务提交
      （崩溃续拉不丢页）
    - 如需分片可后续加 shard_key（本期单游标）
    """

    __tablename__ = "wecom_chat_archive_cursor"
    __table_args__ = (
        {"comment": "会话存档拉取游标（单行，seq 页级提交）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, comment="下一条待拉取消息序号（seq）")
    last_pull_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近一次拉取时间")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注")

    # 审计字段（统一规范）
    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComChatArchiveStatDaily(Base):
    """会话存档日统计（方案 §4.5）。

    - 与会话存档实拉消息独立，不与 wecom_stat_daily（企微官方 message_cnt）合并（方案 §8.4）
    - (member_userid, stat_date) 唯一：覆盖式 upsert 幂等
    - store_dept_id 复用 stats.py 的 _resolve_store_dept 门店上溯口径
    """

    __tablename__ = "wecom_chat_archive_stat_daily"
    __table_args__ = (
        UniqueConstraint("member_userid", "stat_date", name="uk_ca_stat_member_date"),
        Index("idx_ca_stat_store_date", "store_dept_id", "stat_date"),
        {"comment": "会话存档日统计（成员日粒度，覆盖式 upsert）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    stat_date: Mapped[date] = mapped_column(Date, nullable=False, comment="统计日期")
    member_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="企微成员 userid")
    store_dept_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="归属门店本地部门 id（无则 NULL）")
    msg_total: Mapped[int] = mapped_column(nullable=False, default=0, comment="消息总数")
    chat_total: Mapped[int] = mapped_column(nullable=False, default=0, comment="会话总数（单聊+群聊）")
    text_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="文本消息数")
    image_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="图片消息数")
    voice_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="语音消息数")
    video_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="视频消息数")
    file_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="文件消息数")
    link_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="链接消息数")

    # 审计字段（统一规范）
    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComChatArchiveDeadletter(Base):
    """会话存档死信表（方案 §4.6）。

    - 单条消息解密/解析/媒体拉取失败落死信，游标仍推进（防毒消息卡死链路）
    - fail_reason 枚举（共享约定）：private_key_missing / decrypt_failed /
      parse_failed / media_fetch_failed
    - raw_payload 为原始密文/报文摘要，脱敏不入日志（响应只给 fail_reason 等非敏感字段）
    """

    __tablename__ = "wecom_chat_archive_deadletter"
    __table_args__ = (
        Index("idx_ca_dl_seq", "seq"),
        Index("idx_ca_dl_resolved", "resolved", "create_time"),
        {"comment": "会话存档死信（单条失败落库，游标仍推进）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="消息序号（seq）")
    msgid: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="企微消息唯一标识（可空）")
    publickey_ver: Mapped[int | None] = mapped_column(nullable=True, comment="公钥版本号（可空）")
    fail_reason: Mapped[str] = mapped_column(String(255), nullable=False, comment="private_key_missing / decrypt_failed / parse_failed / media_fetch_failed")
    retry_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="重试次数")
    resolved: Mapped[int] = mapped_column(nullable=False, default=0, comment="0 未处理 / 1 已重放 / 2 人工忽略")
    raw_payload: Mapped[str | None] = mapped_column(Text, nullable=True, comment="原始密文/报文摘要（脱敏，不入日志）")

    # 审计字段（统一规范）
    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


# ---------------------------------------------------------------------------
# 角色权限配置（PRD §3.10 R-01～R-04；设计文档 role_perm_design §3.1）
# 「角色 → 权限点」映射由代码常量搬到库内；数据可见域档位作为角色独立属性一并维护。
# 全库零外键现状保持：system_role_perm.role_code 与 system_user.role 均为逻辑关联，
# 引用完整性由 app/role_service.py + 路由层保证。
# ---------------------------------------------------------------------------
class SystemRole(Base):
    """角色表：内置六角色 + 自定义角色。

    - code 创建后不可改，格式 ^[a-z][a-z0-9_]{1,31}$，软删后不可复用（uk_role_code 不区分软删）
    - builtin=1 的内置角色不可删除；admin 任何情况下不可停用
    """

    __tablename__ = "system_role"
    __table_args__ = (
        UniqueConstraint("code", name="uk_role_code"),
        {"comment": "角色（内置六角色 + 自定义角色，权限点可配置）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False, comment="角色编码（唯一，创建后不可改）")
    name: Mapped[str] = mapped_column(String(64), nullable=False, comment="角色名称")
    data_scope: Mapped[str] = mapped_column(
        String(8), nullable=False, default="SELF", server_default="SELF",
        comment="角色数据可见域档位 SELF/DEPT/SUB/ALL",
    )
    builtin: Mapped[int] = mapped_column(nullable=False, default=0, comment="1 内置角色 / 0 自定义角色")
    status: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 启用 / 0 停用")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class SystemRolePerm(Base):
    """角色-权限点关系表：保存权限点采用「先删后插」整表替换（单事务）。

    不带审计字段，与 wecom_member_dept 先例一致。
    """

    __tablename__ = "system_role_perm"
    __table_args__ = (
        UniqueConstraint("role_code", "perm", name="uk_role_perm"),
        {"comment": "角色-权限点关系（逻辑关联 system_role.code）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    role_code: Mapped[str] = mapped_column(String(32), nullable=False, comment="角色编码（逻辑关联 system_role.code）")
    perm: Mapped[str] = mapped_column(String(64), nullable=False, comment="权限点编码，如 wecom:customer:read")


# ---------------------------------------------------------------------------
# 朋友圈（PRD §3.4 P-01/P-02/P-03；moment_design §3）：与群发三表完全对称
# - 三表零外键、统一审计 6 字段、JSON 列一律 Text + json.dumps(ensure_ascii=False)
# - status 状态机：submitting → created → confirming → done/partial；submitting → failed
#   （add_moment_task 只提交异步任务返回 jobid，须轮询 get_moment_task_result 拿 moment_id）
# ---------------------------------------------------------------------------
class WeComMomentTask(Base):
    """朋友圈任务主表：add_moment_task 创建的任务记录（moment_design §3.1）。

    - jobid：add_moment_task 返回的**异步创建任务 id**（24h 有效），阶段 A 轮询凭据
      （数据库设计 §2.11 的「moment_id 由 add_moment_task 返回」为误写，以官方 95094 为准）
    - moment_id：get_moment_task_result 返回的朋友圈 id（status=3 时可得），阶段 B 凭据
    - status 状态机：submitting（已提交，等待企微创建结果）→ created（企微已创建，
      待成员发表）→ confirming（部分成员已发表）→ done（全员已发表）/ partial
      （24h 窗口到期仍有未发表）；failed（企微创建失败/jobid 超时）
    - attachments 只存 msgtype + media_id/title/url + created_at 快照，绝不存文件内容/base64
    """

    __tablename__ = "wecom_moment_task"
    __table_args__ = (
        UniqueConstraint("moment_id", name="uk_moment_id"),
        UniqueConstraint("jobid", name="uk_moment_jobid"),
        Index("idx_moment_status", "status"),
        Index("idx_moment_create_time", "create_time"),
        Index("idx_moment_creator", "creator"),
        Index("idx_moment_job_status", "job_status"),
        {"comment": "朋友圈任务（jobid 异步任务 id / moment_id 朋友圈 id；状态机由回执轮询推进）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    task_name: Mapped[str] = mapped_column(String(128), nullable=False, comment="任务名称（前端必填，留空取文案前 20 字）")
    jobid: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="add_moment_task 返回的异步创建任务 id（24h 有效）")
    moment_id: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="get_moment_task_result 返回的朋友圈 id（status=3 后回填）")
    job_status: Mapped[int | None] = mapped_column(nullable=True, comment="官方 get_moment_task_result.status：1 开始 / 2 创建中 / 3 已完成")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="submitting",
        comment="submitting/created/confirming/done/partial/failed",
    )
    text_content: Mapped[str | None] = mapped_column(Text, nullable=True, comment="文案（≤2000 字 / ≤4000 字节）")
    attachments: Mapped[str | None] = mapped_column(Text, nullable=True, comment="附件 JSON 数组（msgtype+media_id/title/url+created_at，不存文件内容）")
    attachment_type: Mapped[str | None] = mapped_column(String(16), nullable=True, comment="image/video/link/NULL（三选一约束的冗余快照）")
    sender_userids: Mapped[str] = mapped_column(Text, nullable=False, comment="执行成员 userid JSON 数组（visible_range.sender_list.user_list）")
    sender_department_ids: Mapped[str | None] = mapped_column(Text, nullable=True, comment="官方 department_list 快照（本期不入参，预留）")
    visible_tag_list: Mapped[str | None] = mapped_column(Text, nullable=True, comment="可见客户标签 id JSON 数组（external_contact_list.tag_list，仅 type=1 企业标签）")
    visible_type: Mapped[int | None] = mapped_column(nullable=True, comment="企微对账回填：0 部分可见 / 1 公开")
    create_type: Mapped[int | None] = mapped_column(nullable=True, comment="企微对账回填：0 企业 / 1 个人")
    wecom_create_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="企微对账回填的 create_time（unix 秒转 datetime）")
    invalid_sender_list: Mapped[str | None] = mapped_column(Text, nullable=True, comment="result.invalid_sender_list JSON 快照（详情页警示）")
    invalid_external_contact_list: Mapped[str | None] = mapped_column(Text, nullable=True, comment="result.invalid_external_contact_list JSON 快照")
    # 对账叠加告警标记（§10.1.5/§10.7 #2：suspicious_empty 的持久化载体，
    # 对账唯一写入方——命中写 'suspicious_empty'、匹配置 NULL；不改 status）
    reconcile_flag: Mapped[str | None] = mapped_column(String(16), nullable=True, comment="对账告警标记：suspicious_empty=本地有而企微查到（不自动置完成）；NULL=无告警")
    fail_errcode: Mapped[int | None] = mapped_column(nullable=True, comment="失败企微 errcode")
    fail_errmsg: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="失败企微 errmsg（脱敏）")
    sender_count: Mapped[int] = mapped_column(nullable=False, default=0, comment="执行成员数（列表冗余，免解析 JSON）")
    creator_userid: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="创建人企微成员 userid（纯后台账号 NULL）")
    last_receipt_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近回执拉取时间")
    last_poll_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近轮询时间")
    poll_count: Mapped[int] = mapped_column(nullable=False, default=0, comment="累计轮询次数")
    delivered_cnt_total: Mapped[int] = mapped_column(
        nullable=False, default=0,
        comment="送达客户人次冗余计数（send_detail 行数；poller 定时重算+单任务刷新，总览聚合读此列免实时 COUNT）",
    )

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人（行级可见域过滤唯一依据）")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMomentReceipt(Base):
    """朋友圈任务成员级回执表：get_moment_task 的 task_list 落库（moment_design §3.2）。

    - (moment_task_id, member_userid) 唯一：一个成员对一任务一条回执
    - publish_status 存官方原始码：0 未发表 / 1 已发表（**不用**群发 0-4 五态）
    """

    __tablename__ = "wecom_moment_receipt"
    __table_args__ = (
        # 索引名带 momr 前缀：SQLite 索引名库级全局唯一，设计文档 §3.2 的 idx_mr_*
        # 与既有 wecom_msg_receipt 的 idx_mr_member_userid 撞名（MySQL 按表内唯一无碍，
        # SQLite create_all 直接失败）——以 idx_momr_* 区分，功能等价
        UniqueConstraint("moment_task_id", "member_userid", name="uk_moment_task_member"),
        Index("idx_momr_task_id", "moment_task_id"),
        Index("idx_momr_publish_status", "publish_status"),
        Index("idx_momr_member_userid", "member_userid"),
        {"comment": "朋友圈任务成员级回执（moment_task_id+member_userid 唯一）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    moment_task_id: Mapped[int] = mapped_column(BigIntPK, nullable=False, comment="关联朋友圈任务 id")
    moment_id: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="企微朋友圈 id（冗余，便于排查）")
    member_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="执行成员 userid（task_list[].userid）")
    publish_status: Mapped[int] = mapped_column(nullable=False, default=0, comment="官方原始码：0 未发表 / 1 已发表")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="回执同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


# ---------------------------------------------------------------------------
# 成员操作日志（企微 100178 security/member_oper_log，OPER_LOG_tech_2026-11-27.md §3）
# 模块自包含原则（用户裁决）：独立成员快照表，不与 wecom_member 等业务表建立任何
# 读写关系；零外键（与全库一致）；看板聚合只查日汇总表。
# ---------------------------------------------------------------------------
class WeComMemberOperLog(Base):
    """成员操作日志明细表：T-1 全量拉取，detail_hash 幂等 upsert。

    - detail_hash = md5(userid|time|oper_type|payload 排序 JSON)：重复拉取
      （定时/补拉/重跑）同一条操作日志 hash 一致 → upsert 覆盖而非新增
    - oper_date 冗余日期列（=oper_time.date）：日汇总重算与区间过滤直接命中索引
    - payload 原始 JSON 落库（op_type 枚举映射首次真实拉取后校准，映射前可回溯）
    """

    __tablename__ = "wecom_member_oper_log"
    __table_args__ = (
        UniqueConstraint("detail_hash", name="uk_ol_detail_hash"),
        Index("idx_ol_time", "oper_time"),
        Index("idx_ol_date_type", "oper_date", "oper_type"),
        Index("idx_ol_user_date", "userid", "oper_date"),
        {"comment": "成员操作日志明细（100178，detail_hash 幂等）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    oper_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="操作时间（行内 time 秒级时间戳）")
    oper_date: Mapped[date] = mapped_column(Date, nullable=False, comment="操作日期（冗余列 = oper_time.date）")
    userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="操作成员 userid")
    oper_type: Mapped[int] = mapped_column(nullable=False, comment="操作类型码（枚举映射接入后校准）")
    detail_hash: Mapped[str] = mapped_column(String(32), nullable=False, comment="幂等键 md5(userid|time|oper_type|payload排序JSON)")
    payload: Mapped[str] = mapped_column(Text, nullable=False, comment="原始 payload JSON（键排序序列化）")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMemberOperLogDaily(Base):
    """成员操作日志日汇总表（看板聚合唯一数据源，OPER_LOG_tech §3.2）。

    - (oper_date, userid, oper_type) 唯一；同步引擎按日 DELETE + INSERT 重算
    - 体量 = 成员 × 类型 × 天，看板聚合毫秒级，明细表仅补拉追溯用
    """

    __tablename__ = "wecom_member_oper_log_daily"
    __table_args__ = (
        UniqueConstraint("oper_date", "userid", "oper_type", name="uk_old_date_user_type"),
        Index("idx_old_date", "oper_date"),
        {"comment": "成员操作日志日汇总（看板聚合唯一数据源）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    oper_date: Mapped[date] = mapped_column(Date, nullable=False, comment="操作日期")
    userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="操作成员 userid")
    oper_type: Mapped[int] = mapped_column(nullable=False, comment="操作类型码")
    cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="当日该成员该类型次数")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMemberOperLogMember(Base):
    """成员操作日志·独立成员快照表（用户裁决：模块自包含，不与 wecom_member 挂钩）。

    - 每日同步前经 ContactsClient（department/list + user/simplelist）全量刷新
    - 刷新失败仅 warning 不阻断同步任务；明细姓名展示 LEFT JOIN 本表取数
    - 历史行保留不物理删（离职成员明细仍可显示原 userid 对应的最后快照）
    """

    __tablename__ = "wecom_member_oper_log_member"
    __table_args__ = (
        UniqueConstraint("userid", name="uk_olm_userid"),
        {"comment": "成员操作日志·独立成员快照（模块自包含）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="成员 userid")
    name: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="成员姓名")
    dept_names: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="所属部门名（顿号拼接，快照口径）")
    sync_date: Mapped[date | None] = mapped_column(Date, nullable=True, comment="最近快照刷新日期")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComOperLogAlert(Base):
    """成员操作日志预警表（按 P1 预警中心口径预设计，OPER_LOG_tech §3.4）。

    - 同日同规则同成员去重（UK：oper_date+rule_code+userid）；明细进 detail JSON
    - 全公司口径 userid 存哨兵值 __company__（评审遗留项已定死）
    - status：pending / done（M2 预警中心页面处理状态机）
    - 2026-12-04（feat/alert-board-v2）：rule_code 由旧 R2/R3 改为 4 条新规则
      R_DEL_MEMBER / R_DEL_COMPANY / R_NEW_DEVICE / R_DEVICE_LOCK；
      旧 R2/R3 存量记录（203 条）保留留档，新引擎不再刷新。
    """

    __tablename__ = "wecom_oper_log_alert"
    __table_args__ = (
        UniqueConstraint("oper_date", "rule_code", "userid", name="uk_ola_date_rule_user"),
        Index("idx_ola_date_status", "oper_date", "status"),
        {"comment": "成员操作日志预警（2026-12-04 起 4 条规则，同日同规则同成员去重）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    oper_date: Mapped[date] = mapped_column(Date, nullable=False, comment="预警归属日期（T-1）")
    rule_code: Mapped[str] = mapped_column(String(16), nullable=False, comment="规则码（R_DEL_MEMBER 单员工删除客户 / R_DEL_COMPANY 全司删除客户 / R_NEW_DEVICE 新设备登录 / R_DEVICE_LOCK 锁定设备；存量含旧 R2/R3）")
    userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="成员 userid（全公司口径存哨兵 __company__）")
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="mid", comment="预警级别（high/mid）")
    detail: Mapped[str] = mapped_column(Text, nullable=False, comment="预警明细 JSON（触发项列表）")
    # V1.05 处置四态（映射见 app/alert_disposition.py）：pending/claimed/done(=resolved)/ignored
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", comment="处理状态（pending/claimed/done/ignored）")
    handled_by: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="处置人（后台用户名，0015）")
    handled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近处置时间（0015）")
    handle_note: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="处置说明（忽略必填原因，0015）")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMomentSendDetail(Base):
    """朋友圈送达客户明细表：get_moment_send_result 的 customer_list 落库（moment_design §3.3）。

    - member_userid 由 get_moment_send_result 的 userid 请求参数补上
      （官方 customer_list 元素只有 external_userid，无此字段）
    - external_userid 官方示例有尾随空格 → 落库前 .strip()
    - target_key 非空列 = external_userid（规避 SQLite NULL 唯一性陷阱，同 wecom_msg_send_detail）
    - (moment_task_id, member_userid, target_key) 唯一：成员×客户一送达一行
    """

    __tablename__ = "wecom_moment_send_detail"
    __table_args__ = (
        UniqueConstraint("moment_task_id", "member_userid", "target_key", name="uk_moment_detail_target"),
        Index("idx_msd_task_id", "moment_task_id"),
        Index("idx_msd_member_userid", "member_userid"),
        Index("idx_msd_task_member", "moment_task_id", "member_userid"),
        {"comment": "朋友圈送达客户明细（moment_task_id+member_userid+target_key 唯一）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    moment_task_id: Mapped[int] = mapped_column(BigIntPK, nullable=False, comment="关联朋友圈任务 id")
    moment_id: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="企微朋友圈 id（冗余）")
    member_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="执行成员 userid（由请求参数补上）")
    external_userid: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="送达客户 external_userid（官方字段名，落库前 strip）")
    target_key: Mapped[str] = mapped_column(String(64), nullable=False, comment="非空目标键 = external_userid（规避 SQLite NULL 唯一性陷阱）")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMomentVisibleDetail(Base):
    """朋友圈可见客户明细表：get_moment_customer_list 的 customer_list 落库。

    - 与 wecom_moment_send_detail 同构（moment_task_id+member_userid+target_key 唯一）；
      官方可见明细约保留 30 天，落库后日报「可见客户数」从本地聚合（0 API），
      历史趋势永久积累
    - 仅企业发表有本地任务行可挂（个人发表内存聚合不落库，moment_display 口径）
    - interaction 行存在 = 该 (task, member) 对已完整同步过（visible/send/comments
      三接口均已拉取落库），日报与 poller 据此幂等跳过
    """

    __tablename__ = "wecom_moment_visible_detail"
    __table_args__ = (
        UniqueConstraint("moment_task_id", "member_userid", "target_key", name="uk_mvd_task_member_target"),
        Index("idx_mvd_task_id", "moment_task_id"),
        Index("idx_mvd_member_userid", "member_userid"),
        Index("idx_mvd_task_member", "moment_task_id", "member_userid"),
        {"comment": "朋友圈可见客户明细（moment_task_id+member_userid+target_key 唯一）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    moment_task_id: Mapped[int] = mapped_column(BigIntPK, nullable=False, comment="关联朋友圈任务 id")
    moment_id: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="企微朋友圈 id（冗余）")
    member_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="发表成员 userid（请求参数）")
    external_userid: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="可见客户 external_userid（官方字段名，落库前 strip）")
    target_key: Mapped[str] = mapped_column(String(64), nullable=False, comment="非空目标键 = external_userid（规避 SQLite NULL 唯一性陷阱）")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMomentInteraction(Base):
    """朋友圈互动 pair 级汇总：get_moment_comments 的 comment_list/like_list 计数落库。

    - (moment_task_id, member_userid) 唯一：一对一行（评论/点赞数无明细落库需求，
      日报只消费 pair 级计数）
    - 兼作「该 pair 已完整同步」标记：行存在 = visible/send/comments 三接口均已
      拉取过（日报补拉与 poller 落库据此幂等跳过，防重复调 API）
    """

    __tablename__ = "wecom_moment_interaction"
    __table_args__ = (
        UniqueConstraint("moment_task_id", "member_userid", name="uk_mint_task_member"),
        Index("idx_mint_task_id", "moment_task_id"),
        {"comment": "朋友圈互动 pair 级汇总（兼作 pair 已同步标记）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    moment_task_id: Mapped[int] = mapped_column(BigIntPK, nullable=False, comment="关联朋友圈任务 id")
    moment_id: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="企微朋友圈 id（冗余）")
    member_userid: Mapped[str] = mapped_column(String(64), nullable=False, comment="发表成员 userid")
    comment_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="评论客户数（len(comment_list)）")
    like_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="点赞客户数（len(like_list)）")
    sync_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="同步时间")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


# ---------------------------------------------------------------------------
# 朋友圈门店关联 + 预警记录（feat/moment-alert-dashboard，2026-11-30）
# - 门店口径：任务门店 = 执行成员沿部门树上溯最近 is_store=1 节点（与 stats/groups
#   的 _member_store_depts 上溯口径同源），执行成员可归属多门店 → 每门店一行
# - 预警口径：参考 WorkBuddy「朋友圈日报每日刷新」定时任务 warn_calc.py 的三条
#   简单可解释规则（送达率偏低/触达骤降/触达大增），本地数据代理：
#   发表率偏低（任务级）+ 门店当日送达客户人次骤降/大增（对照前 7 个有数据日均值的倍率）
# ---------------------------------------------------------------------------
class WeComMomentTaskStore(Base):
    """朋友圈任务 ↔ 门店关联表：任务门店 = 执行成员归属门店集合（行级数据权限与筛选的唯一依据）。

    - 写入点：创建任务时按 sender_userids 解析（moments 路由）+ 启动引导回填存量
      （app/moment_alerts.py bootstrap，幂等：只补无门店行的任务）
    - 行级权限：任一执行成员命中可见门店的任务可见（EXISTS 本表 store_dept_id IN 可见门店），
      与「创建人可见域」取并集（口径 2026-11-30 用户裁决）
    - 门店名不冗余存储，列表由路由批量解析（wecom_department.store_name 优先回退 name）
    """

    __tablename__ = "wecom_moment_task_store"
    __table_args__ = (
        UniqueConstraint("moment_task_id", "store_dept_id", name="uk_mts_task_store"),
        Index("idx_mts_store", "store_dept_id"),
        {"comment": "朋友圈任务门店关联（执行成员归属门店集合；行级权限/筛选唯一依据）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    moment_task_id: Mapped[int] = mapped_column(BigIntPK, nullable=False, comment="朋友圈任务 id")
    store_dept_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, comment="门店本地部门 id（wecom_department.id，is_store=1）"
    )

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMomentAlert(Base):
    """朋友圈预警记录：逐店逐日触达骤降/大增 + 逐任务发表率偏低。

    - 去重键 (rule_code, alert_date, store_dept_id, moment_task_id)：同一规则同日
      同维度只一条（先查后插 + 唯一约束兜底，口径同 W8 预警引擎；门店级规则
      moment_task_id=0、任务级规则 store_dept_id=0 哨兵，规避 MySQL NULL 唯一性）
    - rule_code：publish_low（任务发表率偏低）/ reach_drop（门店触达骤降）/
      reach_spike（门店触达大增）
    - store_name 评估时快照（门店改名/调整后记录仍可读）
    - 阈值 env 可调（SCRM_MOMENT_ALERT_*），评估入口 app/moment_alerts.py
    """

    __tablename__ = "wecom_moment_alert"
    __table_args__ = (
        UniqueConstraint(
            "rule_code", "alert_date", "store_dept_id", "moment_task_id",
            name="uk_malert_rule_date_store_task",
        ),
        Index("idx_malert_date", "alert_date"),
        Index("idx_malert_store", "store_dept_id"),
        Index("idx_malert_status", "status"),
        {"comment": "朋友圈预警记录（逐店逐日骤降/大增 + 逐任务发表率偏低）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    rule_code: Mapped[str] = mapped_column(String(32), nullable=False, comment="publish_low/reach_drop/reach_spike")
    rule_name: Mapped[str] = mapped_column(String(64), nullable=False, comment="规则名快照（评估时规则文案）")
    alert_date: Mapped[date] = mapped_column(Date, nullable=False, comment="预警数据日期（任务数据日期/触达日期）")
    store_dept_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, comment="门店本地部门 id（任务级规则=0 哨兵）"
    )
    store_name: Mapped[str] = mapped_column(String(128), nullable=False, default="", comment="门店名快照（任务级规则=空）")
    moment_task_id: Mapped[int] = mapped_column(
        BigIntPK, nullable=False, default=0, comment="关联任务 id（门店级规则=0 哨兵）"
    )
    task_name: Mapped[str] = mapped_column(String(128), nullable=False, default="", comment="任务名快照（门店级规则=空）")
    hit_value: Mapped[int] = mapped_column(nullable=False, default=0, comment="命中值（任务=已发表成员数 / 门店=当日送达客户人次）")
    baseline_value: Mapped[int] = mapped_column(nullable=True, comment="基准值（任务=执行成员数 / 门店=前 7 个有数据日均值，四舍五入）")
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="", comment="预警说明（可解释文案，口径同参考任务 warn_calc）")
    # V1.05 处置四态（映射见 app/alert_disposition.py）：0 pending / 1 resolved / 2 ignored / 3 claimed
    status: Mapped[int] = mapped_column(nullable=False, default=0, comment="处理状态：0 待处置 / 1 已处理 / 2 已忽略 / 3 已认领")
    handled_by: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="处置人（后台用户名，0015）")
    handled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近处置时间（0015）")
    handle_note: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="处置说明（忽略必填原因，0015）")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMomentStoreDaily(Base):
    """朋友圈门店日报：门店×日聚合（feat/moment-store-daily，2026-11-30）。

    - 数据源：企微展示数据五阶段拉取（list→task→reach→agg，口径照参考任务
      moment_pipeline.py；仅门店×日聚合，不存成员×朋友圈明细，无 PII）
    - 唯一约束 (stat_date, store_dept_id)：重跑同日只覆盖不新增（upsert 幂等）
    - corp_cnt 口径B = 成员×任务 对数（每个发表成员对每条企业任务计 1，≠任务条数）
    - 未归属门店成员不落表（同步台账 remark 记 unassigned 计数，2026-11-30 用户裁决）
    - 送达率/触达变化为派生列，实时算不入库（口径同参考任务）
    """

    __tablename__ = "wecom_moment_store_daily"
    __table_args__ = (
        UniqueConstraint("stat_date", "store_dept_id", name="uk_msd_date_store"),
        Index("idx_msd_store_date", "store_dept_id", "stat_date"),
        {"comment": "朋友圈门店日报（门店×日聚合，五阶段展示数据拉取产物）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    stat_date: Mapped[date] = mapped_column(Date, nullable=False, comment="统计日（T-1 数据日期）")
    store_dept_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, comment="门店本地部门 id（wecom_department.id，is_store=1）"
    )
    personal_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="个人发表条数（create_type=1 对数）")
    corp_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="企业发表条数(曝光)（口径B：成员×任务对数）")
    sender_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="发表员工数（去重 userid）")
    visible_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="客户可见人次（企业+个人）")
    corp_visible: Mapped[int] = mapped_column(nullable=False, default=0, comment="企业发表客户可见人次")
    personal_visible: Mapped[int] = mapped_column(nullable=False, default=0, comment="个人发表客户可见人次")
    delivered_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="客户送达人次")
    undelivered_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="客户未送达人次（Σ max(0, 可见−送达)）")
    comment_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="评论数")
    like_cnt: Mapped[int] = mapped_column(nullable=False, default=0, comment="点赞数")
    api_calls: Mapped[int] = mapped_column(nullable=False, default=0, comment="本行拉取消耗的 API 调用次数")
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="sync", comment="来源：sync 定时/手动补拉 / backfill 启动补拉"
    )

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComMomentStoreDailyTask(Base):
    """朋友圈门店日报同步台账：与 wecom_sync_task 同构（任务 success ≠ 有数据 → 落库行数佐证）。

    - 每次拉取（定时 08:50 / 手动补拉）登记一行：stat_date + 状态 + 计数 + 耗时
    - remark 记观测计数：rows（落库行数）、unassigned（无门店归属成员 reach 对数）、
      missing_personal/missing_corp（reach 缺失任务数，参考任务 meta 同口径）、api_calls
    - 一日可多行（重跑/补拉各一行），以最新 success 行为准看数据
    """

    __tablename__ = "wecom_moment_store_daily_task"
    __table_args__ = (
        Index("idx_msdt_date", "stat_date"),
        Index("idx_msdt_status", "status"),
        {"comment": "朋友圈门店日报同步台账（拉取计数/耗时/失败阶段，落库行数佐证）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    stat_date: Mapped[date] = mapped_column(Date, nullable=False, comment="拉取的数据日期（T-1）")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="running",
        comment="running/failed/partial/success（口径同 wecom_sync_task）",
    )
    total: Mapped[int] = mapped_column(nullable=False, default=0, comment="reach 目标（成员×任务）对数")
    success: Mapped[int] = mapped_column(nullable=False, default=0, comment="成功拉取的对数")
    fail: Mapped[int] = mapped_column(nullable=False, default=0, comment="失败的对数（失败对计 0 继续不中断）")
    start_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=NOW, comment="开始时间")
    end_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="结束时间")
    remark: Mapped[str] = mapped_column(Text, nullable=False, default="", comment="观测计数 rows/unassigned/missing_*/api_calls")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComKpiSnapshot(Base):
    """跨表聚合 KPI 时序快照（V1.0 工作台，feat/v1-dashboard-audit）。

    - 口径必须复用 app/routers/stats.py 既有聚合逻辑（一份口径一份数，禁另写）
    - 唯一约束 (metric, stat_date, store_dept_id)：每日固化 upsert 覆盖不新增
    - store_dept_id=0 表示全司；否则为门店本地部门 id（wecom_department.id，is_store=1）
    - 固化「实时算、历史无法回溯」的计数类 KPI（如去重客户数/去重群数）；
      派生类（回复率等）仍实时算不入库
    """

    __tablename__ = "wecom_kpi_snapshot"
    __table_args__ = (
        UniqueConstraint("metric", "stat_date", "store_dept_id", name="uk_snap_metric_date_store"),
        Index("idx_snap_date", "stat_date"),
        Index("idx_snap_store_date", "store_dept_id", "stat_date"),
        {"comment": "跨表聚合 KPI 时序快照（每日固化，口径复用 stats.py）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    metric: Mapped[str] = mapped_column(String(64), nullable=False, comment="指标编码")
    stat_date: Mapped[date] = mapped_column(Date, nullable=False, comment="统计日期（T-1 数据日期）")
    store_dept_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, comment="门店本地部门 id（is_store=1），0=全司"
    )
    value: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, comment="指标值（计数类）")

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="system", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


class WeComAuditLog(Base):
    """系统内部账号操作审计（V1.0，feat/v1-dashboard-audit）。

    - 区别于 wecom_member_oper_log（企微成员外部操作日志）与 system_auth_log
      （鉴权侧审计）：本表审「谁看了/导出了/触发了什么」，属数据访问侧审计
    - 仿 SystemAuthLog 只追加、不带 creator/updater/deleted
    - action：view 敏感页加载 / export 导出 / deny 越权访问被拒 / trigger 手动触发
    """

    __tablename__ = "wecom_audit_log"
    __table_args__ = (
        Index("idx_audit_user_time", "user_id", "create_time"),
        Index("idx_audit_action_time", "action", "create_time"),
        {"comment": "系统内部账号操作审计（区别于企微成员操作日志 wecom_member_oper_log）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="操作人 system_user.id")
    username: Mapped[str] = mapped_column(String(64), nullable=False, comment="操作人用户名快照（避免 join）")
    action: Mapped[str] = mapped_column(String(32), nullable=False, comment="动作类型：view/export/deny/trigger")
    target: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="目标：页面 id 或数据集编码")
    scope: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="可见范围/查询参数摘要（脱敏）")
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="来源 IP")
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="User-Agent")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="备注（脱敏）")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="操作时间"
    )


class WeComReportSubscription(Base):
    """报表订阅（V1.2-3 FR-REPORT-001）：定时邮件报表任务，一行一个订阅。

    - report_type 本期仅 daily_kpi（T-1 全司 KPI 日报，口径复用 kpi_snapshot
      5 项 + 离职继承待分配总量）
    - schedule_type：daily 每日 / weekly 每周一；schedule_hour/minute 本地时区
    - 幂等：run_due_subscriptions 以 last_run_time < 当日 schedule 时刻判定，
      15 分钟扫描 job 重复触发不重发
    - last_run_time/status/msg：最近一次发送结果（含「SMTP 未配置」类失败原因）
    """

    __tablename__ = "wecom_report_subscription"
    __table_args__ = (
        UniqueConstraint("name", name="uk_report_sub_name"),
        {"comment": "报表订阅（定时邮件报表任务；15 分钟扫描 job 幂等发送）"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, comment="订阅名称")
    report_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="daily_kpi",
        comment="报表类型（本期仅 daily_kpi）",
    )
    schedule_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="daily",
        comment="daily 每日 / weekly 每周一",
    )
    schedule_hour: Mapped[int] = mapped_column(nullable=False, default=9, comment="发送时刻-时（本地时区）")
    schedule_minute: Mapped[int] = mapped_column(nullable=False, default=0, comment="发送时刻-分")
    recipients: Mapped[str] = mapped_column(Text, nullable=False, comment="收件邮箱列表（逗号/分号分隔）")
    enabled: Mapped[int] = mapped_column(nullable=False, default=1, comment="1 启用 / 0 停用")
    last_run_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近发送时间")
    last_run_status: Mapped[str | None] = mapped_column(
        String(16), nullable=True, comment="最近发送状态 success/failed"
    )
    last_run_msg: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="最近发送结果说明")
    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="记录创建时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="记录更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")


# ---------------------------------------------------------------------------
# 异步导出任务中心（feat/async-export-center，2026-12-08）
# ---------------------------------------------------------------------------
class WeComExportTask(Base):
    """导出任务表：一行 = 一次「前端提交筛选条件 → 后端异步加工 → 生成文件」的导出。

    背景：改造前全部导出走「前端循环分页拉取（每页 100）+ 前端内存 concat +
    前端拼 CSV/Excel + Blob 下载」，客户 62 万行需 6200 次串行请求且全量驻留
    浏览器内存，页面必然卡死。本表把「整理/加工/文件生成」整体搬到后端异步执行，
    前端只提交参数、轮询进度、点击下载。

    状态机：pending → running → success / failed
      - pending  已入队，等待执行槽位（并发闸门 SCRM_EXPORT_MAX_CONCURRENT）
      - running  执行中（processed 随游标分批推进）
      - success  文件已落盘，可下载（file_path 非空）
      - failed   异常/取消，error_msg 存原因（脱敏），前端展示失败提示
      - expired  文件已被过期清理（默认 24h），仍可看历史记录但不可下载

    安全口径：
    - params 只存**筛选条件**，绝不存任何客户明细；即使任务失败/过期，库里也无数据泄露面
    - 行级可见域**不落库快照**：后台执行时按 user_id 重新解析（app/data_scope），
      权限被回收后任务立即按新可见域执行，杜绝「提交后越权导出」
    - 文件落本地磁盘（SCRM_EXPORT_DIR），下载走 FileResponse 流式响应，不驻留内存
    """

    __tablename__ = "wecom_export_task"
    __table_args__ = (
        Index("idx_export_user_time", "user_id", "create_time"),
        Index("idx_export_status", "status"),
        Index("idx_export_expire", "expire_time"),
        Index("idx_export_create_time", "create_time"),
        Index("idx_export_username", "username"),
        {"comment": "异步导出任务（前端只传筛选条件，后端加工并生成文件）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="提交人 system_user.id")
    username: Mapped[str] = mapped_column(String(64), nullable=False, comment="提交人用户名快照")
    export_type: Mapped[str] = mapped_column(
        String(32), nullable=False,
        comment="导出类型：customers 客户 / loss_detail 流失明细 / member_rank 成员排行 / "
                "group_owner_rank 群主排行 / oper_log 操作明细 / moment_store_daily 朋友圈门店日报",
    )
    params: Mapped[str] = mapped_column(Text, nullable=False, default="{}", comment="筛选条件 JSON（不含任何明细数据）")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending",
        comment="pending 待执行 / running 执行中 / success 完成 / failed 失败 / expired 文件已过期清理",
    )
    total: Mapped[int] = mapped_column(nullable=False, default=0, comment="待导出总行数（提交时预估，执行中可修正）")
    processed: Mapped[int] = mapped_column(nullable=False, default=0, comment="已处理行数（进度 = processed/total）")
    file_path: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="落盘文件绝对路径（成功才有）")
    file_name: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="下载文件名（含中文，Content-Disposition 用）")
    file_size: Mapped[int] = mapped_column(nullable=False, default=0, comment="文件字节数")
    error_msg: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="失败原因（脱敏，供前端提示）")
    start_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="开始执行时间")
    end_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="终态时间")
    expire_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="文件过期时间（默认生成后 24h）")
    duration_ms: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True,
        comment="耗时（毫秒）：end_time - start_time，冗余存储便于日志页排序统计",
    )
    result_summary: Mapped[str | None] = mapped_column(
        String(255), nullable=True,
        comment="结果摘要：成功=行数+文件大小；失败=原因（导出日志页展示）",
    )
    client_ip: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="提交来源 IP（审计溯源）"
    )

    creator: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="创建人")
    create_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, comment="提交时间"
    )
    updater: Mapped[str] = mapped_column(String(64), nullable=False, default="admin", comment="更新人")
    update_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=NOW, onupdate=func.now(), comment="更新时间"
    )
    deleted: Mapped[int] = mapped_column(nullable=False, default=0, comment="逻辑删除 0/1")
