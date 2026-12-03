# 角色权限配置 + 账号级数据范围 增量设计

| 项 | 内容 |
|---|---|
| 日期 | 2026-11-25 |
| 作者 | 架构师 高见远 |
| 范围 | PRD v4.3 §3.9（U-01～U-05）、§3.10（R-01～R-04）、§2.3 用户级覆盖规则 |
| 基线 | PRD `企微SCRM产品需求文档PRD.md`；交互与视觉唯一基准 `企微SCRM交互原型.html`（用户管理 / 角色权限配置两页及弹窗） |
| 性质 | 增量设计，对已部署 UAT 的 `wecom-admin` 做改造；不引入新依赖，不改既有接口响应结构（只新增字段） |

阅读约定：文中「角色档位」指角色的数据可见域，「账号级档位」指账号上的覆盖设置，「有效配置档位」指二者合成后用于鉴权的档位，「实际生效档位」指再经「无部门归属按 SELF 兜底」后的档位。

---

## 1. 实现方案与框架选型

### 1.1 结论

完全沿用现有技术栈，不引入任何新框架、新依赖：

| 层 | 选型 | 理由 |
|---|---|---|
| 后端 | FastAPI 0.115 + SQLAlchemy 2.0 同步引擎（现状） | 本需求是「把两份硬编码常量搬到库里 + 一条读取链路」，纯 CRUD 与鉴权改造，现有栈完全够用；UAT 已部署，换栈没有任何收益 |
| 存储 | 新增 2 张表 + `system_user` 1 列 | 角色数量级为个位到十位，权限点 30 个，关系表行数 = 角色数 × 权限点数，无需 JSON 列、无需缓存中间件 |
| 升级 | Alembic 0003（MySQL）+ `db.py` 幂等补表补列（SQLite）+ 启动期幂等 seeding | 与 W10/W11 已确立的双轨机制一致，不新造机制 |
| 前端 | `index.html` 新增一个 `page-*` section + `admin.js` 追加渲染函数 + `admin.css` 追加原型 `role-*` 规则 | 原生 JS 单页多 section 是现状约束；原型已经是这个写法 |
| 测试 | 脚本式套件，默认 SQLite，`SCRM_TEST_DATABASE_URL` 可注入 MySQL | 与 `tests/` 现有风格一致 |

### 1.2 核心技术难点与对策

| 难点 | 对策 |
|---|---|
| 内置角色的权限点「首启落库、被清空后不得回退默认」 | seeding 与运行时读取都以 **`system_role` 行是否存在** 为唯一判据：行不存在才写默认；行存在则权限点以 `system_role_perm` 为准，哪怕是空集。绝不以「权限行数为 0」判断是否需要回填 |
| 鉴权链路从读常量改为读库，不能拖慢每个请求 | 进程内 TTL 缓存（默认 30s），按角色编码缓存「角色 bundle（名称 + 档位 + 权限点集）」；命中时零查询。所有写入口统一调用 `invalidate_rbac_cache()` |
| 有效可见域的输入维度变多（账号覆盖 + 角色档位 + 部门归属） | 计算入口收敛到两个函数：`role_service.resolve_login_grants()` 算「权限点 + 有效配置档位」，`data_scope.get_visible_scope()` 算可见成员/部门集合。缓存 key 用有效配置档位而不是角色编码 |
| admin 自锁 | 三道防线：接口层校验（保存 admin 权限时四个管理入口权限点必须保留）、读取层强制并集（admin 的管理入口权限点在任何情况下强制生效）、角色层硬规则（admin 不可删、不可停用） |
| 存量库升级不能把服务搞挂 | MySQL 启动期检测不到 `system_role` 表时，只告警不阻断，运行时回退代码常量，行为与改造前完全一致 |

### 1.3 架构模式

维持现状：路由（routers）→ 服务函数（`role_service` / `data_scope`）→ ORM 模型（models）。不新增分层。

依赖方向（严禁形成环）：

```
routers/* ──> role_service ──> rbac（常量 + LoginUser）
    |              |
    +------------> data_scope ──> rbac（仅 LoginUser 类型）
```

`rbac.require_auth` 需要调用 `role_service`，采用函数内延迟导入（项目既有惯例，见 `app/db.py` 对 `app.crypto` 的处理）。

---

## 2. 文件清单及相对路径

### 2.1 新增

| 文件 | 说明 |
|---|---|
| `migrations/versions/0003_role_perm.py` | MySQL 迁移：建 `system_role`、`system_role_perm`，给 `system_user` 加 `data_scope_override` 列；只做 schema，不做数据 |
| `app/role_service.py` | 角色数据的唯一读写入口：内置角色 seeding、角色 bundle 读取与缓存、缓存失效、有效档位合成、角色可分配性校验 |
| `app/routers/roles.py` | 角色权限配置 API（前缀 `/api/v1/auth/roles`）：列表、权限点目录、详情、创建、更新、删除 |
| `tests/test_role_perm.py` | 本需求的自测脚本（seeding 幂等、库内读取、覆盖与兜底、自锁、删除保护、审计、403） |

### 2.2 修改

| 文件 | 说明 |
|---|---|
| `app/models.py` | 新增 `SystemRole`、`SystemRolePerm` 两个模型；`SystemUser` 新增 `data_scope_override` 列 |
| `app/db.py` | `_ensure_added_columns()` 的补列清单增加 `("system_user", "data_scope_override", "VARCHAR(8)")`；两张新表由 `create_all` 自动建立，无需额外代码 |
| `app/rbac.py` | 新增权限点常量 `PERM_ROLE_READ` / `PERM_ROLE_WRITE` 并入 `ALL_PERMS`；新增 `PERM_GROUPS`（权限点目录，供前端矩阵渲染）与 `ADMIN_LOCK_PERMS`（admin 管理入口权限集）；`LoginUser` 新增 `data_scope_override` 字段；`require_auth` 改为经 `role_service` 取权限点与有效配置档位；`perms_of_role` / `data_scope_of` / `role_name_of` 保留但降级为「默认值与兜底」用途 |
| `app/data_scope.py` | 可见域缓存 key 中的 `login.role` 换成 `login.data_scope`；`_compute_scope` 对 DEPT/SUB 无部门归属的情况由「退化为 NONE」改为「按 SELF 兜底」（仍无绑定成员时保持 NONE）；新增 `preview_effective_scopes()` 供用户列表展示实际生效档位 |
| `app/routers/auth.py` | `login` 与 `_user_info` 改为经 `role_service` 取权限点与有效配置档位 |
| `app/routers/users.py` | 用户创建/更新支持 `data_scope_override`；`role` 改为校验库内角色存在且启用；列表返回账号级档位与实际生效档位；新增 `GET /role-options`；写审计补「数据范围 原值→新值」；写后失效缓存 |
| `app/schemas.py` | `UserInfo` / `UserItem` 新增字段；`UserCreateRequest` / `UserUpdateRequest` 新增 `data_scope_override`，`role` 由六值 Literal 改为带格式校验的字符串；新增角色相关 schema |
| `app/main.py` | `init_tables()` 之后、`ensure_default_admin()` 之前调用 `role_service.seed_builtin_roles()`；注册 `roles.router` |
| `static/index.html` | 新增 `page-roles` section 与 `m-role` 弹窗；`page-users` 增「数据范围」列、用户弹窗增「数据范围」下拉与联动提示；更新 `admin.css` / `admin.js` 版本号 |
| `static/js/admin.js` | 新增角色权限配置页的全部渲染与交互函数；用户管理页角色下拉改为从接口取、新增数据范围列与 `scopeHint()` 联动；菜单加入「角色权限配置」 |
| `static/css/admin.css` | 追加原型的 `role-layout` 系列、`perm-*` 系列规则与 `.tag.mini`（原样搬运） |
| `tests/test_w3_qa.py` | 「非法角色」断言适配：未知角色仍返回 422，但 `detail` 由列表变为字符串，断言改为只检查状态码与不回显角色值 |
| `README.md` | 补充角色权限配置与账号级数据范围的说明、接口表、环境变量 |

不改动：`run.py`、`run_event_worker.py`、`app/security.py`、`app/sync/*`、`static/login.html`、`migrations/versions/0001*`、`0002*`。

---

## 3. 数据结构和接口

### 3.1 数据模型

#### 3.1.1 `system_role`（角色表）

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| id | BIGINT PK 自增（SQLite 变体 INTEGER） | | `BigIntPK` |
| code | VARCHAR(32) NOT NULL | 唯一 `uk_role_code` | 角色编码，创建后不可改；格式 `^[a-z][a-z0-9_]{1,31}$` |
| name | VARCHAR(64) NOT NULL | | 角色名称 |
| data_scope | VARCHAR(8) NOT NULL DEFAULT 'SELF' | | 角色数据可见域档位 SELF/DEPT/SUB/ALL |
| builtin | INT NOT NULL DEFAULT 0 | | 1 内置角色 / 0 自定义角色 |
| status | INT NOT NULL DEFAULT 1 | | 1 启用 / 0 停用 |
| remark | VARCHAR(255) NULL | | 备注 |
| creator / create_time / updater / update_time / deleted | 统一审计字段 | | 与其他表一致 |

不设外键、不设额外索引（与全库「零外键」现状一致，表数据量为个位到十位行）。

#### 3.1.2 `system_role_perm`（角色-权限点关系表）

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| id | BIGINT PK 自增 | | |
| role_code | VARCHAR(32) NOT NULL | 唯一 `uk_role_perm(role_code, perm)` | 关联 `system_role.code`（逻辑关联） |
| perm | VARCHAR(64) NOT NULL | | 权限点编码，如 `wecom:customer:read` |

保存权限点采用「先删后插」整表替换（单事务）。不带审计字段，与 `wecom_member_dept` 先例一致。

#### 3.1.3 `system_user` 新列

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| data_scope_override | VARCHAR(8) NULL | | 账号级数据范围：ROLE / SELF / DEPT / SUB / ALL。写入时恒写显式值；读取时 NULL 视同 ROLE（存量行与防御） |

#### 3.1.4 关键决策：`SystemUser.role` 仍存角色编码字符串，`system_role_perm` 以 `role_code` 关联

评估过改外键（`system_user.role_id`）的方案，结论是不采用：

- `SystemUser.role` 被 `require_auth`、`_guard_last_admin`、用户列表筛选、`ensure_default_admin`、多个测试脚本直接按字符串读写（含硬编码 `"admin"` 比较）。改外键需要同时迁移存量数据、改写所有比较点，且 alembic 迁移里要做数据搬移。
- 全库现有 34 张表没有一个外键，改外键会打破既有约定。
- 角色编码创建后不可改、内置角色不可删、被引用的自定义角色不可删，字符串编码作为关联键的稳定性已足够。

代价：引用完整性由服务层保证（删除前校验引用、分配前校验角色存在），这与现有代码的处理方式一致。

#### 3.1.5 角色停用语义

PRD R-01 只要求列表展示「状态」，未定义停用后的行为。本设计定义：

- 停用的角色不可再分配给账号（新建/编辑用户选它返回 422）。
- **被账号引用的角色不可停用**（返回 409，文案同删除），`admin` 角色任何情况下不可停用。这样「停用」不会让在线账号的权限突然消失，语义唯一。
- 防御口径：若库内出现「已停用但仍被引用」的角色（正常路径不可达，仅手工改库可致），该角色的有效权限点按空集、有效档位按 SELF 处理。

#### 3.1.6 ER 图

```mermaid
erDiagram
    SYSTEM_ROLE ||--o{ SYSTEM_ROLE_PERM : "role_code = code（逻辑关联）"
    SYSTEM_ROLE ||--o{ SYSTEM_USER : "user.role = code（逻辑关联）"

    SYSTEM_ROLE {
        bigint id PK
        varchar_32 code UK "编码，创建后不可改"
        varchar_64 name "名称"
        varchar_8 data_scope "SELF/DEPT/SUB/ALL"
        int builtin "1 内置"
        int status "1 启用"
        varchar_255 remark
        int deleted
    }
    SYSTEM_ROLE_PERM {
        bigint id PK
        varchar_32 role_code
        varchar_64 perm
    }
    SYSTEM_USER {
        bigint id PK
        varchar_64 username UK
        varchar_32 role "角色编码"
        varchar_8 data_scope_override "新增：ROLE/SELF/DEPT/SUB/ALL，NULL=ROLE"
        bigint dept_scope
        varchar_64 wecom_userid
        int status
        int deleted
    }
```

### 3.2 计算入口（函数签名与放置位置）

全部放在新模块 `app/role_service.py`。

```python
# 缓存开关：SCRM_RBAC_CACHE_TTL_SECONDS，默认 30，0 表示禁用
RBAC_CACHE_TTL_SECONDS: int

@dataclass(frozen=True)
class RoleBundle:
    """一个角色在库内的完整授权快照。"""
    code: str
    name: str
    data_scope: str                 # 角色档位 SELF/DEPT/SUB/ALL
    perms: FrozenSet[str]           # 库内权限点（已过滤掉不在 ALL_PERMS 的编码）
    builtin: bool
    active: bool

def seed_builtin_roles() -> int:
    """启动期幂等落库内置六角色及其默认权限点，返回本次新建的角色数。
    行已存在则完全不动（不覆盖名称、档位、权限点）。表不存在只告警并返回 0。"""

def get_role_bundle(db: Session, role_code: str) -> RoleBundle:
    """鉴权链路的唯一读取入口（带 TTL 缓存）。
    库内行存在：以库为准（权限点为空也是空）。
    库内行不存在或表不存在：内置角色回退 rbac.ROLE_PERMS / DATA_SCOPES / ROLE_NAMES，
    其余编码返回空权限点 + SELF。"""

def resolve_scope_level(data_scope_override: Optional[str], role_scope: str) -> str:
    """有效配置档位：账号级档位非 ROLE 则取之，否则取角色档位。纯函数。"""

def resolve_login_grants(db: Session, user: SystemUser) -> tuple[RoleBundle, str]:
    """返回 (角色 bundle, 有效配置档位)。require_auth / login / me 共用。"""

def role_is_assignable(db: Session, role_code: str) -> Optional[str]:
    """角色可否分配给账号：可用返回 None，否则返回错误文案（不存在 / 已停用）。"""

def role_table_ready() -> bool:
    """system_role 表是否已建立。首次为真后缓存；为假时每次重新探测（供角色接口返回 503 用）。"""

def count_role_users(db: Session, role_code: str) -> int:
    """引用该角色的未删除账号数（含停用账号）。"""

def invalidate_rbac_cache() -> None:
    """清空角色 bundle 缓存，并连带调用 data_scope.invalidate_scope_cache()。"""
```

`require_auth` 中的替换（示意）：

```python
bundle, effective_level = role_service.resolve_login_grants(db, user)
return LoginUser(
    user_id=user.id, username=user.username,
    role=user.role, role_name=bundle.name,
    data_scope=effective_level,                       # 有效配置档位，data_scope 据此计算
    data_scope_override=(user.data_scope_override or "ROLE"),
    perms=bundle.perms if bundle.active else frozenset(),
    ...
)
```

### 3.3 缓存设计

| 缓存 | key | 结果 | 失效点 |
|---|---|---|---|
| 角色 bundle 缓存（新增，`role_service`） | `role_code` | `RoleBundle` | 角色创建/更新/删除后；seeding 写入后 |
| 可见域缓存（既有，`data_scope.get_visible_scope`） | `(user_id, login.data_scope, login.dept_scope, login.wecom_userid)` | `VisibleScope` | 通讯录同步后（既有）；用户新建/更新后（新增） |

key 完备性说明：

- 角色 bundle 的全部内容（名称、档位、权限点、启用状态）都只取决于该角色行及其权限行，所以 `role_code` 单维即完备。前提是所有对这两张表的写入都必须走 `invalidate_rbac_cache()`。
- 可见域结果的输入只有四项：档位、绑定成员、部门根、组织数据。前三项都在 key 里；组织数据变更由同步 runner 的既有失效覆盖。原 key 中的 `login.role` 替换为 `login.data_scope`，因为角色档位或账号覆盖变化时有效档位随之变化，新旧结果落在不同 key 上，旧值不会被误用。

**多 worker 部署的已知局限**：两份缓存都是进程内缓存，写操作只清掉当前 worker 的副本，其他 worker 最长在 TTL（默认 30s）内仍用旧值。UAT 与 `run.py` 默认是单进程，保存后即时生效。如需多 worker 下严格即时，设置 `SCRM_RBAC_CACHE_TTL_SECONDS=0` 关闭缓存（每个请求多 2 次主键/唯一索引查询），或后续引入共享缓存，本期不做。

### 3.4 接口清单

#### 3.4.1 角色权限配置（前缀 `/api/v1/auth/roles`，`app/routers/roles.py`）

| 方法 | 路径 | 权限点 | 请求 | 响应 | 错误 |
|---|---|---|---|---|---|
| GET | `/` | `system:role:read` | 无参数 | `RoleListResponse{items: RoleItem[]}` | |
| GET | `/perms` | `system:role:read` | 无 | `PermCatalogResponse{total: int, groups: [{group: str, perms: [{code: str, name: str}]}]}` | |
| GET | `/{code}` | `system:role:read` | | `RoleDetail`（RoleItem + `perms: List[str]`） | 404 `角色 xxx 不存在` |
| POST | `/` | `system:role:write` | `RoleCreateRequest` | `RoleDetail` | 409 `角色编码 xxx 已存在`；422 格式错误 |
| PUT | `/{code}` | `system:role:write` | `RoleUpdateRequest`（字段未出现=不改） | `RoleDetail` | 400 admin 管理入口权限；404 |
| DELETE | `/{code}` | `system:role:write` | | `MessageResponse` | 400 `内置角色不可删除`；409 `该角色仍有 N 个账号引用，无法删除，请先调整这些账号的角色` |

路径顺序注意：`/perms` 必须注册在 `/{code}` 之前，避免被当成角色编码。

表缺失的保护：六个端点入口统一经过 `role_service.role_table_ready()`（首次成功后缓存结果，未就绪时每次重新探测）。`system_role` 表不存在时返回 503，文案 `角色数据表未初始化，请先执行数据库迁移`，而不是抛出 SQL 异常变成 500。该函数同样列入 `app/role_service.py`。

Schema 定义：

```python
ROLE_CODE_PATTERN = r"^[a-z][a-z0-9_]{1,31}$"
SCOPE_LEVEL = Literal["SELF", "DEPT", "SUB", "ALL"]
SCOPE_OVERRIDE = Literal["ROLE", "SELF", "DEPT", "SUB", "ALL"]

class RoleItem(BaseModel):
    code: str
    name: str
    data_scope: str                 # 角色档位
    perm_count: int                 # 权限点数量
    builtin: bool
    status: int                     # 1 启用 / 0 停用
    user_count: int                 # 引用账号数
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
    total: int
    groups: List[PermGroup]

class RoleDetail(RoleItem):
    perms: List[str]

class RoleCreateRequest(BaseModel):
    code: str = Field(..., pattern=ROLE_CODE_PATTERN)
    name: str = Field(..., min_length=2, max_length=32)
    data_scope: SCOPE_LEVEL = "SELF"
    remark: Optional[str] = Field(default=None, max_length=255)
    perms: List[str] = Field(default_factory=list)      # 可选，默认空集

class RoleUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=32)
    data_scope: Optional[SCOPE_LEVEL] = None
    perms: Optional[List[str]] = None                   # 出现即整表替换，[] 表示清空
    status: Optional[int] = Field(default=None, ge=0, le=1)
    remark: Optional[str] = Field(default=None, max_length=255)
```

`RoleItem` 与 `RoleDetail` 不需要分页，角色总数为个位到十位，一次全量返回。排序：内置角色在前（按 seeding 顺序 admin、ops_manager、store_leader、ops_specialist、viewer、wecom_member），自定义角色按 id 升序，SQL 用 `order_by(builtin.desc, id.asc())`。

#### 3.4.2 用户管理接口的变化（前缀 `/api/v1/auth/users`，`app/routers/users.py`）

| 方法 | 路径 | 权限点 | 变化 |
|---|---|---|---|
| GET | `/` | `system:user:read` | `UserItem` 新增 `data_scope_override`、`data_scope_effective`；`role` 筛选支持自定义角色编码 |
| GET | `/role-options` | `system:user:read` | **新增**。返回 `{items: [{code, name, data_scope}]}`，仅启用且未删除的角色。供用户管理页的角色筛选与弹窗下拉使用（只有 `system:user:read` 而无 `system:role:read` 的账号也能分配角色） |
| POST | `/` | `system:user:write` | 请求新增 `data_scope_override`（默认 ROLE）；`role` 改为库内校验 |
| PUT | `/{user_id}` | `system:user:write` | 请求新增 `data_scope_override`：未出现=不改；出现且为 null=恢复为 ROLE；出现具体档位=覆盖。审计补数据范围变化 |
| POST | `/{user_id}/reset-password` | `system:user:write` | 无变化 |

`/role-options` 同样必须注册在 `/{user_id}` 相关路由之前。

校验规则：

- `role`：格式不合法（不匹配 `ROLE_CODE_PATTERN`）由 pydantic 返回 422；格式合法但库内不存在或已停用，返回 422，文案 `角色不存在或已停用`（文案不含编码值，保持既有「不回显」口径）。
- `data_scope_override`：不在五值内由 pydantic 返回 422。
- 覆盖为 DEPT/SUB 而账号既未绑定企微成员也未设置部门根：**保存成功**，不做拒绝；响应里 `data_scope_effective` 为 SELF，前端据此提示「未绑定企微账号且未设置部门根，DEPT 将按本人生效」。
- 修改角色或数据范围后，如果操作对象是操作者自己，下一次请求即按新值生效（`require_auth` 每次请求重新计算，会话里不存权限）。

#### 3.4.3 既有接口响应体的变化点（逐一列出）

| 接口 | 字段 | 变化 | 兼容性 |
|---|---|---|---|
| `POST /api/v1/auth/login` | `perms[]` | 来源由代码常量改为库内角色权限点 | 默认配置下取值不变；admin 多出 `system:role:read`、`system:role:write` 两项 |
| `POST /api/v1/auth/login` → `user` | `data_scope` | 由「角色档位」变为「有效配置档位」 | 账号级为 ROLE 时取值不变 |
| `POST /api/v1/auth/login` → `user` | `data_scope_override` | 新增，ROLE/SELF/DEPT/SUB/ALL | 新增字段 |
| `POST /api/v1/auth/login` → `user` | `data_scope_effective` | 新增，经兜底后的实际档位 | 新增字段 |
| `POST /api/v1/auth/login` → `user` | `role_name` | 来源改为库内角色名称；自定义角色显示其名称 | 内置角色取值不变 |
| `GET /api/v1/auth/me` → `user` | 同上四项 | 同上 | 同上 |
| `GET /api/v1/auth/me` | `perms[]` | 同 login | 同上 |
| `GET /api/v1/auth/users` → `items[]` | `data_scope` | 由角色档位变为有效配置档位 | 账号级为 ROLE 时取值不变 |
| `GET /api/v1/auth/users` → `items[]` | `data_scope_override`、`data_scope_effective` | 新增 | 新增字段 |
| `GET /api/v1/auth/users` → `items[]` | `role`、`role_name` | 可能出现自定义角色 | 原字段类型由六值枚举放宽为字符串 |
| `POST /api/v1/auth/users`、`PUT /{id}` | 返回体同 `UserItem` | 同上 | 同上 |

既有测试 `tests/test_w3_qa.py` 对新建用户 `data_scope` 的六角色档位断言，在默认 ROLE 下取值不变，无需修改。

---

## 4. 程序调用流程

### 4.1 登录鉴权：取有效权限点与有效可见域

```mermaid
sequenceDiagram
    autonumber
    participant C as 浏览器
    participant A as routers/auth.login
    participant R as role_service
    participant DB as MySQL / SQLite
    participant Q as rbac.require_auth
    participant S as data_scope
    participant B as 业务路由

    C->>A: POST /api/v1/auth/login
    A->>DB: 查 system_user（用户名 + 密码校验）
    A->>R: resolve_login_grants(db, user)
    R->>R: get_role_bundle(db, user.role)
    alt 缓存未命中
        R->>DB: system_role WHERE code = ?
        R->>DB: system_role_perm WHERE role_code = ?
        R-->>R: 写入缓存(TTL 30s)
    end
    R->>R: resolve_scope_level(user.data_scope_override, bundle.data_scope)
    R-->>A: (bundle, 有效配置档位)
    A-->>C: token + user{data_scope, data_scope_override, data_scope_effective} + perms

    C->>Q: GET /api/v1/wecom/customers (Bearer token)
    Q->>DB: 校验 system_session / system_user.status
    Q->>R: resolve_login_grants(db, user)
    R-->>Q: (bundle, 有效配置档位)
    Q->>Q: 构造 LoginUser(perms=bundle.perms, data_scope=有效配置档位)
    Q->>Q: require_perm("wecom:customer:read") 校验
    Q->>B: 注入 LoginUser
    B->>S: get_visible_scope(login, db)
    alt 可见域缓存未命中
        S->>DB: 成员归属部门 / 部门根 / 子孙部门 / 成员集合
        S-->>S: 写入缓存
    end
    S-->>B: VisibleScope
    B->>DB: apply_follow_member_scope(stmt, scope, ...) 行级过滤
    B-->>C: 列表数据
```

### 4.2 保存角色权限点

```mermaid
sequenceDiagram
    autonumber
    participant C as admin.js saveRolePerms
    participant RT as routers/roles.update_role
    participant DB as MySQL / SQLite
    participant R as role_service

    C->>C: 收集 #perm-box 中 checked 的 data-perm
    C->>RT: PUT /api/v1/auth/roles/{code} {perms: [...], data_scope: "SUB"}
    RT->>RT: require_perm("system:role:write")
    RT->>DB: 查 system_role（不存在 → 404）
    RT->>RT: 校验 perms ⊆ ALL_PERMS（否则 422，文案含未知编码）
    alt code == "admin"
        RT->>RT: ADMIN_LOCK_PERMS ⊆ perms，否则 400
    end
    RT->>DB: 查 system_role_perm（旧集合，供审计）
    RT->>DB: DELETE system_role_perm WHERE role_code = ?
    RT->>DB: INSERT 新权限点行
    alt data_scope 出现且变化
        RT->>DB: UPDATE system_role.data_scope
    end
    RT->>DB: INSERT system_auth_log（action=role_update，原值→新值）
    RT->>DB: COMMIT
    RT->>R: invalidate_rbac_cache()
    R->>R: 清角色缓存 + data_scope.invalidate_scope_cache()
    RT-->>C: RoleDetail
    alt 被改角色 == ME.user.role
        C->>C: 提示「本人权限已变更」后刷新页面
    end
    Note over C,R: 该角色下账号的下一个请求即按新权限点与新档位判定，<br/>缓存已在服务端清空，无需重新登录
```

### 4.3 修改账号数据范围

```mermaid
sequenceDiagram
    autonumber
    participant C as admin.js（用户弹窗）
    participant U as routers/users.update_user
    participant DB as MySQL / SQLite
    participant R as role_service
    participant Q as rbac.require_auth
    participant S as data_scope

    C->>C: 切换 #u-scope → scopeHint()
    C->>C: hint = ROLE ? 角色默认：SUB : 覆盖角色默认 SUB
    C->>U: PUT /api/v1/auth/users/{id} {data_scope_override: "ALL"}
    U->>U: require_perm("system:user:write")
    U->>DB: 查 system_user（不存在 → 404）
    U->>R: get_role_bundle(db, user.role)
    U->>U: 原有效档位 = resolve_scope_level(旧值, 角色档位)
    U->>U: 新有效档位 = resolve_scope_level("ALL", 角色档位)
    alt 覆盖为 DEPT/SUB 且无成员绑定、无部门根
        U->>U: 标记兜底，data_scope_effective = SELF
    end
    U->>DB: UPDATE system_user.data_scope_override
    U->>DB: INSERT system_auth_log（user_update：数据范围 ROLE→ALL，原有效 DEPT→新有效 ALL）
    U->>DB: COMMIT
    U->>R: invalidate_rbac_cache()
    U-->>C: UserItem{data_scope, data_scope_override, data_scope_effective}
    C->>C: 若 data_scope_effective != data_scope，提示「将按本人生效」
    Note over Q,S: 目标账号下一个请求：require_auth 得到新有效档位，<br/>get_visible_scope 以新档位计算（缓存 key 不同，不会命中旧值）
```

---

## 5. 任务列表

任务数 5 个，T01 为基础设施。T04 只依赖接口契约（以本文档第 3.4 节为准），在 T02 完成后即可与 T03 并行。

| 编号 | 任务 | 依赖 | 涉及文件 |
|---|---|---|---|
| T01 | 数据层与存量库升级 | 无 | `app/models.py`、`app/db.py`、`app/rbac.py`（仅常量部分）、`migrations/versions/0003_role_perm.py`、`app/role_service.py`（仅 `seed_builtin_roles`） |
| T02 | 鉴权链路改造与缓存 | T01 | `app/role_service.py`、`app/rbac.py`、`app/data_scope.py`、`app/routers/auth.py`、`app/main.py`（启动 seeding） |
| T03 | 角色与用户接口 | T02 | `app/schemas.py`、`app/routers/roles.py`、`app/routers/users.py`、`app/main.py`（注册路由） |
| T04 | 前端两页改造 | T02（接口契约见第 3.4 节） | `static/index.html`、`static/js/admin.js`、`static/css/admin.css` |
| T05 | 自测、既有用例适配与回归 | T03、T04 | `tests/test_role_perm.py`、`tests/test_w3_qa.py`、`README.md` |

```mermaid
graph LR
    T01[T01 数据层与升级] --> T02[T02 鉴权链路与缓存]
    T02 --> T03[T03 角色与用户接口]
    T02 --> T04[T04 前端两页改造]
    T03 --> T05[T05 自测与回归]
    T04 --> T05
```

### T01 数据层与存量库升级

改动：

- `app/models.py`：新增 `SystemRole`、`SystemRolePerm`；`SystemUser` 增加 `data_scope_override`。
- `app/db.py`：补列清单加 `("system_user", "data_scope_override", "VARCHAR(8)")`。
- `app/rbac.py`：新增 `PERM_ROLE_READ = "system:role:read"`、`PERM_ROLE_WRITE = "system:role:write"` 并入 `ALL_PERMS`；新增 `PERM_GROUPS`（9 个分组，30 个权限点，分组名与中文标签取自原型 `PERMCAT`）与 `ADMIN_LOCK_PERMS`；`ROLE_PERMS[admin] = ALL_PERMS` 不变，因此 admin 自动获得两个新权限点。
- `migrations/versions/0003_role_perm.py`：`down_revision = "0002"`，`upgrade` 建两张表、加一列；`downgrade` 删列、删表。沿用 0002 的写法（`sa.BigInteger()`、`server_default=sa.text('CURRENT_TIMESTAMP')`、带中文 comment），不用 `BigIntPK` 变体。
- `app/role_service.py`：`seed_builtin_roles()`。

验收标准：

1. 全新 SQLite 库启动后，`system_role` 有 6 行内置角色，`system_role_perm` 行数等于六个角色默认权限点数之和，`system_user` 表有 `data_scope_override` 列。
2. 再次启动，`system_role` 仍 6 行、权限行数不变（幂等）。
3. 手工把 `ops_manager` 的权限行全部删除并改其档位为 ALL，重启后仍为空集与 ALL（不回退默认）。
4. 存量 SQLite 库（无新列无新表）启动后自动补齐，既有数据不变。
5. MySQL 空库执行 `alembic upgrade head` 后三处结构存在；`alembic downgrade 0002` 可干净回退；`alembic upgrade head` 再次执行成功。
6. `set(perm code in PERM_GROUPS) == ALL_PERMS`。
7. `import app.models`、`import app.rbac`、`from app import role_service` 无循环导入；`role_service` 顶部不导入 `data_scope` 与任何 router。

### T02 鉴权链路改造与缓存

改动：

- `app/role_service.py`：`RoleBundle`、`get_role_bundle`、`resolve_scope_level`、`resolve_login_grants`、`role_is_assignable`、`count_role_users`、`invalidate_rbac_cache` 及缓存实现。
- `app/rbac.py`：`LoginUser` 增加 `data_scope_override: str = "ROLE"`；`require_auth` 改用 `role_service`（函数内延迟导入）。
- `app/data_scope.py`：缓存 key 改为 `(user_id, login.data_scope, login.dept_scope, login.wecom_userid)`；`_compute_scope` 的 DEPT/SUB 无根部门分支改为 SELF 兜底；新增 `preview_effective_scopes()`；模块 docstring 同步更新。
- `app/routers/auth.py`：`login` 的 `perms` 与 `_user_info` 的 `data_scope` 改用 `role_service`。
- `app/main.py`：`create_app` 中 `init_tables()` 之后调用 `seed_builtin_roles()`。

`_compute_scope` 的改动点（示意）：

```python
# DEPT / SUB：无根部门 → 按最小档 SELF 兜底（PRD §3.9.5 / §3.10.4）
if level in ("DEPT", "SUB") and not root_ids:
    level = "SELF"
if level == "SELF":
    if member is None:
        return VisibleScope(level="NONE", ...)      # 仍未绑定成员：无任何数据可见
    return VisibleScope(level="SELF", ...)
```

`admin` 的强制保护放在 `get_role_bundle`：当 `code == ROLE_ADMIN 且 builtin` 时，返回的 `perms` 恒包含 `ADMIN_LOCK_PERMS`。

验收标准：

1. 默认配置下，六角色账号登录返回的 `perms` 与改造前逐项一致（admin 多出两个新权限点）；`data_scope` 取值与改造前一致。
2. 在角色配置页保存后，目标角色账号的**下一个请求**即按新权限点判定（被移除的权限点 → 403），无需重新登录。
3. 修改角色档位后，该角色下未覆盖账号的列表数据范围立即变化；缓存 TTL 内亦然。
4. `invalidate_rbac_cache()` 后缓存字典为空；`SCRM_RBAC_CACHE_TTL_SECONDS=0` 时每次请求直查库且结果正确。
5. MySQL 库删掉 `system_role` 表后启动：服务正常启动，日志出现一条告警，所有既有接口行为与改造前一致。
6. `tests/test_w3_scope.py`、`tests/test_w2_auth.py`、`tests/test_w2_qa.py`、`tests/test_w3_qa.py`、`tests/qa_w11_round2_regression.py` 全部通过（此时用户接口尚未改动，既有断言不应有任何变化）。
7. 可见域兜底：绑定成员、角色 DEPT、成员无任何归属部门的账号，可见域 level 为 SELF 且只含本人；未绑定成员的同类账号仍为 NONE。

### T03 角色与用户接口

改动：

- `app/schemas.py`：第 3.4 节的全部 schema；`USER_ROLE` Literal 移除，`role` 字段改为 `str` + `pattern=ROLE_CODE_PATTERN`、`max_length=32`；`UserInfo` / `UserItem` 增字段；`UserCreateRequest.data_scope_override: SCOPE_OVERRIDE = "ROLE"`；`UserUpdateRequest.data_scope_override: Optional[SCOPE_OVERRIDE] = None`。
- `app/routers/roles.py`：六个端点，`_audit` 复用 `app.routers.users._audit`。
- `app/routers/users.py`：`_user_item` 增字段并用 `preview_effective_scopes` 批量算实际生效档位；创建/更新写入 `data_scope_override`；`role` 库内校验；新增 `/role-options`；写后调用 `invalidate_rbac_cache()`。
- `app/main.py`：`app.include_router(roles.router)`。

角色接口的防呆规则汇总：

| 场景 | 处理 |
|---|---|
| 删除内置角色 | 400 `内置角色不可删除` |
| 删除被引用的自定义角色 | 409 `该角色仍有 N 个账号引用，无法删除，请先调整这些账号的角色` |
| 停用 admin | 400 `admin 角色不可停用` |
| 停用被引用的角色 | 409 同删除文案（「无法停用」） |
| 保存 admin 权限时缺少管理入口权限点 | 400 `admin 角色必须保留用户管理与角色权限配置权限（system:user:read/write、system:role:read/write），无法保存` |
| 创建时编码重复（含已软删角色的编码） | 409 `角色编码 xxx 已存在` |
| 权限点编码不在 `ALL_PERMS` | 422 `未知权限点：xxx` |
| 档位不在四值内 | 422（pydantic） |
| 改角色编码 | 无此接口，编码不可改 |

软删约定：自定义角色删除为 `deleted = 1`，同一事务内物理删除其全部 `system_role_perm` 行。因 `uk_role_code` 唯一约束不区分软删，已删编码不可复用（审计日志里保存的是编码字符串，复用会造成追溯混淆）。

审计内容（`system_auth_log`，`remark` 上限 255 字符，由 `_audit` 截断）：

| action | remark 示例 |
|---|---|
| `role_create` | `创建角色 store_service（门店客服，DEPT，8 项权限）操作人 admin` |
| `role_update` | `更新角色 ops_manager：可见域 SUB→DEPT；权限点 19→17（-wecom:sync:read,-wecom:sync:trigger）` |
| `role_update` | `更新角色 store_service：状态→停用` |
| `role_delete` | `删除角色 store_service（门店客服）` |
| `user_update`（既有，扩展） | `更新用户 zhouming（数据范围 ROLE→ALL，原有效 DEPT→新有效 ALL）` |

权限点差异只记增删编码，最多列 8 个，超出部分记「等 N 项」。

验收标准：

1. 六个角色端点在 admin 下全部返回 200；`ops_manager` 及以下角色访问任一端点返回 403。
2. 第 3.4 节防呆规则逐条命中且文案一致。
3. 保存 admin 权限时取消勾选 `system:role:write` → 400；直接改库清空 admin 权限行后，admin 账号仍能访问角色配置页（读取层强制并集生效）。
4. 清空 `viewer` 的全部权限点后重启，仍为空；`viewer` 账号访问任何业务接口 403。
5. 创建自定义角色 → 分配给账号 → 该账号登录后 `perms` 等于角色权限点，`role_name` 为自定义名称 → 删除该角色 409 → 改回账号角色 → 删除成功。
6. 用户接口：新建默认 `data_scope_override = "ROLE"`；PUT 传 `"ALL"` 后列表显示覆盖，目标账号下一次请求数据范围变为全量；PUT 传 `null` 后恢复继承；覆盖为 DEPT 且无绑定无部门根时保存成功且 `data_scope_effective = "SELF"`。
7. 既有 `UserItem` 字段全部保留，取值在默认配置下与改造前一致。
8. 每个写操作在 `system_auth_log` 中有对应记录，且记录中不含密码、token。
9. OpenAPI（`/docs`）中 `/perms` 与 `/role-options` 不会被路径参数吞掉。

### T04 前端两页改造

改动：

- `static/index.html`
  - `page-users`：表头「可见域」改为「数据范围」并移到「角色」之后；新增 `colspan` 同步调整；卡片说明文案改为「后台登录账号与角色/数据范围配置」；`m-user` 弹窗在「角色」行后新增「数据范围」行（`select#u-scope` 五个选项 + `span#u-scope-hint`）；角色下拉选项改为运行时填充，HTML 里保留一个占位选项。
  - 新增 `page-roles`（位于 `page-users` 之后），结构与类名照搬原型：`card > card-hd`（标题 + 右侧「新增角色」「保存权限」）、`.role-layout > .role-side > #role-list` 与 `.perm-side > .perm-hd（#role-title + 数据可见域 `select#role-scope`）+ #perm-box + .tip`。
  - 新增 `m-role` 弹窗（`modal w420`）：角色编码、角色名称、数据可见域、备注。
  - `<link>` 与 `<script>` 的版本号各升一位。
- `static/js/admin.js`
  - 新增常量 `ROLES_API = "/api/v1/auth/roles"`。
  - `MODULES.sys.subs` 在「用户管理」之后插入 `{ page: "roles", name: "角色权限配置", perm: "system:role:read" }`。
  - `onPageShown`：`users` 页调用 `loadRoleOptions()` 与 `loadUsers()`；`roles` 页调用 `loadRoleCatalog()` 与 `loadRoles()`。
  - 角色页函数：`canRoleWrite()`、`loadRoleCatalog()`、`loadRoles()`、`selectRole(code)`、`renderRoleList()`、`renderRolePerms()`、`saveRolePerms()`、`openRoleModal()`、`createRole()`、`deleteRole(code)`。
  - 用户页函数：`loadRoleOptions()`（填充 `#user-role-filter` 与 `#u-role`，选项文案 `名称（档位）`）、`scopeHint()`、`userScopeCell(u)`（渲染数据范围单元格）；删除静态 `ROLE_OPTIONS`；`openUserModal` 回填 `u-scope` 并调用 `scopeHint()`；`#u-role` 的 `onchange` 调用 `scopeHint()`；新增/保存请求体带 `data_scope_override`；保存成功后若响应 `data_scope_effective !== data_scope` 则追加提示。
  - ID 冲突处理：原型的角色列表容器 id 为 `tb-role`，与现有顶栏角色徽标 `#tb-role` 冲突，本实现改用 `role-list`；原型筛选器 id `user-role-f` 沿用现有的 `user-role-filter`。
- `static/css/admin.css`：在文件末尾新增「角色权限配置」小节，原样搬运原型规则：`.role-layout`、`.role-side`、`.role-item`（含 `:hover` / `.active` / `.role-name` / `.role-code` / `.role-meta`）、`.perm-side`、`.perm-hd`、`.perm-hd-title`、`.perm-grp`、`.perm-grp-title`、`.perm-items`、`.perm-item`（含 `input` / `em`）；另加 `.tag.mini{height:20px;padding:0 6px}`。不改动任何既有规则与设计令牌。

复用的既有类：`card`、`card-hd`、`card-title`、`btn`、`btn-primary`、`tbtn danger`、`tag neutral / primary / success`、`fl`、`sel w140`、`tip`、`alert info`、`cell-sub`、`mask`、`modal w420 / w600`、`m-hd`、`m-bd`、`m-ft`、`frow`、`fctl`、`req`、`empty`。

与原型的对应关系：

| 原型 | 本实现 | 备注 |
|---|---|---|
| `renderUsers` 中「继承·DEPT」/「ALL · 覆盖」标签 | `userScopeCell(u)`：`scope_override === "ROLE"` → `tag neutral mini` 文案 `继承·<data_scope>`；否则 `tag primary` 文案 `<data_scope> · 覆盖` | 兜底时在标签下追加一行 `cell-sub`：`未绑定部门，按本人生效` |
| `scopeHint()` | 文案一致：ROLE → `角色默认：SUB`；其他 → `覆盖角色默认 SUB`；选 DEPT/SUB 时追加 `（需绑定企微账号或部门根，否则按本人生效）` | 第二句为 PRD 要求的提示，原型未画 |
| `renderRoleList` | `role-item`：名称 + `role-code` 编码；`role-meta`：内置/自定义标签、档位、`N 项权限`、`N 账号` | PRD R-01 要求展示权限点数量与状态，原型只画了档位与账号数 |
| `renderRolePerms` | 权限矩阵由 `GET /roles/perms` 的分组渲染，不写死 `PERMCAT` | PRD R-02 单一事实来源 |
| `saveRolePerms` | 同时提交 `perms` 与 `data_scope` | 与原型一致 |
| `addRole`（原型直接生成 `custom_N`） | 改为弹窗录入编码与名称 | PRD R-03 要求编码唯一可指定，原型未画弹窗 |
| `delRole`（原型有函数无入口） | 自定义角色且具备写权限时，在 `perm-hd` 右侧显示「停用」「删除」 | 原型缺口，按最小方式补齐 |

admin 角色的四个管理入口权限点在矩阵中显示为已勾选且 `disabled`，旁注「管理入口，不可取消」。

验收标准：

1. admin 登录后「系统管理」菜单依次为：企微接入配置、会话存档、同步任务管理、用户管理、角色权限配置、数据库连接、客户变更事件；无 `system:role:read` 的账号看不到该菜单项。
2. 角色权限配置页布局、间距、配色与原型一致：左侧 250px 角色列表，右侧分组权限点矩阵；选中角色高亮；切换角色时标题、档位下拉、勾选状态同步。
3. 勾选/取消后点「保存权限」提示成功，左侧该角色的「N 项权限」刷新；若修改的是本人角色，页面提示后刷新。
4. 新增角色弹窗创建成功后自动选中新角色；重名编码提示后端文案。
5. 用户管理页：列表「数据范围」列显示正确；弹窗「数据范围」默认「继承角色（默认）」，切换角色或数据范围时 hint 文案实时变化；保存后列表刷新。
6. 浏览器控制台无报错；`admin.css` 与 `admin.js` 的版本号已更新，强刷后加载到新文件。
7. 既有 14 个页面（除 `page-users`）的 DOM 与行为无变化。

### T05 自测、既有用例适配与回归

改动：

- `tests/test_role_perm.py`：脚本式自测，默认 SQLite，顶部 `import tests._qa_db_hook`，覆盖以下用例并输出 `tests/qa_role_perm_report.txt`：
  - UNIT：`PERM_GROUPS` 与 `ALL_PERMS` 一致；`resolve_scope_level` 全组合；seeding 幂等；清空后不回退；admin 强制并集；缓存命中与失效。
  - E2E：六端点 admin 200 / 非 admin 403；防呆规则逐条；自定义角色全流程；账号覆盖生效与恢复；DEPT/SUB 兜底；审计记录；`/login`、`/me`、`/users` 响应字段。
  - FE：`index.html` 含 `page-roles`、`m-role`、`u-scope`、`u-scope-hint`、`role-list`；`admin.js` 含 `ROLES_API`、`system:role:read`；`admin.css` 含 `.role-layout`。
- `tests/test_w3_qa.py`：「U 用户管理」一节中「非法角色 → 422 无回显」的断言（约第 480～486 行）改为只检查状态码 422 且响应文本不含 `superuser`。原因：`role` 放宽为字符串后，「格式合法但库内不存在」由路由返回 422，其 `detail` 是字符串而不再是 pydantic 的列表，原断言逐项遍历 `detail` 会抛异常。
- `README.md`：补充功能说明、角色接口表、`SCRM_RBAC_CACHE_TTL_SECONDS`、发布步骤（先 `alembic upgrade head` 再重启）。

验收标准：

1. `python tests/test_role_perm.py` 在 SQLite 下全部 PASS；设置 `SCRM_TEST_DATABASE_URL` 指向已执行 `alembic upgrade head` 的 MySQL 后全部 PASS。
2. `tests/` 下全部既有脚本在 SQLite 下通过；MySQL 回归至少覆盖 `test_w2_auth.py`、`test_w3_qa.py`、`test_w3_scope.py`、`qa_w11_round2_regression.py`。
3. 响应、日志、报告中不出现任何密码与 token 明文。

---

## 6. 依赖包列表

无新增。沿用 `requirements.txt` 现有锁定版本：

```
fastapi==0.115.6
uvicorn[standard]==0.34.0
SQLAlchemy==2.0.36
pydantic==2.10.4
alembic==1.14.0
PyMySQL==1.1.1
```

前端无任何第三方库，继续原生 JS + fetch。

---

## 7. 共享知识

### 7.1 权限点命名

- 格式 `<域>:<资源>:<动作>`，域为 `wecom` 或 `system`，资源小写蛇形，动作为 `read` / `write` 或具体动词（`trigger` / `config` / `mark` / `create` / `exec` / `viewSensitive`）。
- 新增权限点必须同时登记三处：`rbac.py` 常量、`ALL_PERMS`、`PERM_GROUPS`。`PERM_GROUPS` 是前端矩阵的唯一来源，禁止在前端另写一份目录。
- 本期新增：`system:role:read`（角色权限查看）、`system:role:write`（角色权限配置）。
- `ADMIN_LOCK_PERMS = {system:user:read, system:user:write, system:role:read, system:role:write}`，修改此集合需同步修改接口文案。

### 7.2 档位与编码

- 可见域档位：`SELF` / `DEPT` / `SUB` / `ALL`；`VisibleScope.level` 额外有 `NONE`（无任何数据可见）。大小写敏感，入库前统一大写。
- 账号级数据范围：`ROLE` / `SELF` / `DEPT` / `SUB` / `ALL`。库内 NULL 等价于 `ROLE`，写入时恒写显式值。
- 角色编码：`^[a-z][a-z0-9_]{1,31}$`，创建后不可改，软删后不可复用。内置编码六个：`admin`、`ops_manager`、`store_leader`、`ops_specialist`、`viewer`、`wecom_member`。
- 角色相关标识符前缀 `role_`，账号级档位相关标识符统一用 `data_scope_override`，不要与表示「有效档位」的 `data_scope` 混用。

### 7.3 缓存失效约定

- 任何对 `system_role`、`system_role_perm` 的写入，以及对 `system_user` 的 `role` / `data_scope_override` / `wecom_userid` / `dept_scope` 的写入，**提交后**必须调用 `role_service.invalidate_rbac_cache()`。
- `invalidate_rbac_cache()` 内部会连带清空可见域缓存，调用方不必再单独调用 `data_scope.invalidate_scope_cache()`。
- 通讯录同步后的既有失效点（`app/sync/runner.py` 两处）保持不变。
- 缓存中只放不可变对象（`RoleBundle` 为 `frozen dataclass`，`perms` 为 `frozenset`）。

### 7.4 有效档位的计算口径

```
有效配置档位 = data_scope_override 若非 ROLE，否则 角色档位
实际生效档位 = 有效配置档位 若非 DEPT/SUB，或存在部门归属
             = SELF              若为 DEPT/SUB 且无部门归属但绑定了成员
             （未绑定成员时可见域为 NONE）
```

- 「部门归属」= 绑定成员有至少一个归属部门，或 `dept_scope` 指向已同步的部门。
- 这条口径只在 `data_scope.py` 实现，其他模块不得自行复制判断逻辑。用户列表用 `data_scope.preview_effective_scopes()` 批量取值。

### 7.5 错误文案风格

- 中文陈述句，不含句号，不说「操作失败」这类空话，直接说明原因与下一步。
- 沿用既有示例：`用户名 xxx 已存在`、`部门不存在（企微部门 id N），请先执行通讯录同步或核对部门 id`、`系统至少需保留一个启用中的管理员，无法对该账号降权或停用`。
- 状态码：参数语义问题 422；业务规则拒绝 400；冲突（重名、被引用）409；不存在 404；无权限统一 403 `无操作权限，请联系管理员`。
- 422 文案不得回显用户传入的原值（防探测），角色不存在时文案为 `角色不存在或已停用`。

### 7.6 审计约定

- 写操作全部落 `system_auth_log`，`action` 取值：`role_create` / `role_update` / `role_delete`；用户侧沿用 `user_create` / `user_update`。
- `remark` 记「目标 + 变更项（原值→新值）」，不超过 255 字符。
- 审计行与业务写入在同一事务，commit 由路由函数负责。

### 7.7 前端渲染函数命名约定

| 类型 | 约定 | 示例 |
|---|---|---|
| 拉数据 | `loadXxx()` | `loadRoles`、`loadRoleCatalog`、`loadRoleOptions` |
| 渲染 | `renderXxx()` | `renderRoleList`、`renderRolePerms` |
| 打开弹窗 | `openXxxModal()` | `openRoleModal` |
| 权限判断 | `canXxx()` | `canRoleWrite` |
| 提交 | 动词短语 | `saveRolePerms`、`createRole`、`deleteRole` |

- 模块级状态变量小写驼峰：`curRoleCode`、`permCatalog`、`roleRows`。
- 请求封装统一用 `api(method, url, body)`；提示用 `showMsg(text, type)`；按钮 loading 用 `btnLoading(btn, on, text)`。
- 所有动态文本经 `esc()` 转义后再拼 HTML。
- DOM id 用连字符：`role-list`、`role-scope`、`u-scope`、`u-scope-hint`、`m-role`。

### 7.8 数据库与迁移约定

- 新表模型用 `BigIntPK`、`NOW = text("CURRENT_TIMESTAMP")`；迁移文件用 `sa.BigInteger()` 与 `sa.text('CURRENT_TIMESTAMP')`。
- MySQL 的 schema 只由 Alembic 管理，`init_tables()` 在 MySQL 下绝不 `create_all`；SQLite 只用 `create_all` + 补列。
- 数据 seeding 不写进迁移文件，统一放启动期幂等函数。
- 不建外键。

---

## 8. 待明确事项

| # | 事项 | 默认选择 | 影响 |
|---|---|---|---|
| 1 | 账号级数据范围的字段命名 | 列名与接口字段均为 `data_scope_override`，不用 `data_scope` | 避免与既有「有效档位」语义的 `data_scope` 混淆；若坚持叫 `data_scope` 需另起名字表示有效档位 |
| 2 | 角色停用后的行为 | 被引用的角色不可停用；admin 不可停用 | 若希望「停用即让其下账号失去全部权限」，需要另行定义并补自锁保护 |
| 3 | admin 角色的档位是否允许修改 | 允许（不影响管理入口） | 若产品认为超级管理员恒为 ALL，可在接口层加一条 400 规则 |
| 4 | 已删除角色的编码能否复用 | 不能（软删 + 唯一约束） | 若需要复用，需把唯一约束改为「编码 + 删除标记」或改物理删除 |
| 5 | DEPT/SUB 无部门归属时保存是否拒绝 | 保存成功并提示，运行时按 SELF 兜底 | 若希望直接拒绝，把提示改为 400，改动很小 |
| 6 | 角色编码由谁指定 | 弹窗录入（PRD R-03「编码唯一」） | 原型是自动生成 `custom_N`；若沿用自动生成，可去掉编码输入框 |
| 7 | 删除与停用入口的位置 | 放在权限区标题行右侧，仅自定义角色可见 | 原型只有函数没有入口；若希望放在左侧角色项上，需补图标与悬浮态 |
| 8 | 用户列表是否保留「ID」列 | 保留（与其他列表页一致） | 原型无此列；若严格对齐原型可去掉，需同步调整 `colspan` |
| 9 | 继承态的显示文案 | `继承·DEPT`（原型） | PRD 写的是「继承角色·<档位>」；若以 PRD 为准则前端改一处字符串 |
| 10 | 多 worker 下权限变更的生效时延 | 接受最长 TTL（30s）；需要严格即时则关闭缓存 | 若要求严格即时又不接受每次查库，需要引入跨进程缓存 |
| 11 | 权限点差异审计超过 255 字符 | 截断并记「等 N 项」 | 若需完整留痕，要给 `system_auth_log` 加长文本列，属于额外范围 |
| 12 | 既有测试「非法角色 422」的断言形态 | 修改测试以兼容字符串 `detail` | 不改后端形态是为了保持「格式合法但不存在」与「格式非法」同为 422 |

---

## 9. 风险与回滚

### 9.1 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| UAT 先重启新代码、后执行迁移 | 启动日志告警，鉴权回退代码常量，业务接口不受影响；角色配置页会因表不存在报 500 | 发布步骤强制「先 `alembic upgrade head` 再重启」；`/roles` 路由对表缺失返回 503 并提示执行迁移 |
| `_compute_scope` 的 DEPT/SUB 兜底改变了既有边界行为 | 「绑定成员但无归属部门」的 DEPT/SUB 账号由看不到数据变为只看本人 | 这是 PRD U-05 的要求；未绑定成员的账号仍为 NONE，`test_w3_scope.py` E2E-4 不受影响；在发布说明中写明 |
| 缓存 key 改错导致越权或看不到数据 | 权限判定错误 | key 必须用 `login.data_scope`；T02 验收第 3 条专门覆盖「改角色档位后立即生效」 |
| 前端 `ME.perms` 在页面生命周期内不刷新 | admin 改了自己的角色权限后菜单显隐滞后 | 保存本人角色后刷新页面；其他账号在下次加载页面时生效 |
| 新增列在 SQLite 存量库上补列失败 | 启动异常 | 复用既有 `_ensure_added_columns()`，只做加法；补列类型用通用 `VARCHAR(8)` |
| 两个管理员同时保存同一角色 | 后提交者覆盖 | 数据量小、操作低频，接受；审计有两次记录可追溯 |
| 自定义角色名称含特殊字符 | 前端 XSS | 名称经 `esc()` 转义；接口限制长度 |
| `0003` 迁移被重复执行或与 `create_all` 冲突 | 结构不一致 | MySQL 下 `init_tables` 不 `create_all`；SQLite 下不跑 Alembic；迁移幂等性由 `alembic_version` 保证 |

### 9.2 回滚

| 层级 | 做法 | 数据影响 |
|---|---|---|
| 仅回滚代码 | 恢复上一版 `app/` 与 `static/`，不回退 schema | 新表与新列被旧代码忽略，旧代码按常量鉴权，行为回到改造前；角色配置数据保留，再次升级时自动沿用 |
| 回退 schema | `alembic downgrade 0002` | 删除 `system_role`、`system_role_perm` 与 `system_user.data_scope_override`，自定义角色与账号覆盖设置丢失；执行前必须备份 |
| 关闭缓存 | 设置 `SCRM_RBAC_CACHE_TTL_SECONDS=0` 后重启 | 无数据影响，用于排查缓存相关问题时 |

推荐回滚路径是「仅回滚代码」，因为它是无损的，且与 W10/W11 以来「代码与 schema 向前兼容」的做法一致。发布前按 `docs/RELEASE_2026-11-25.md` 第三节的格式备份受影响文件，并对数据库做一次全量备份。
