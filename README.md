# wecom-admin · 企微 SCRM 客户运营系统（W1~W11 + 朋友圈/操作日志/工作台/审计/报表/数据质量）

> **开发者必读**：[docs/RELEASE_POLICY.md](docs/RELEASE_POLICY.md)（分支/合并/发布流程）+ [DEPLOY_LEDGER.md](DEPLOY_LEDGER.md)（发布台账，防漏发布）。改 static 必须递增 `?v=` 版本号；合并 main 前先 fetch。

企微 SCRM 客户运营系统：阶段一垂直切片（企微接入配置 + 密钥轮换 + 审计）、W1 通讯录同步（部门树 + 成员 + 门店映射 + 同步任务管理）、W2 登录鉴权 + RBAC（不透明 Token + 服务端会话，全部业务 API 鉴权）、W3 行级数据权限（可见域 SQL 层强制注入）+ 用户管理已交付；W4 客户同步 + 列表/详情（unionid 加密+盲索引、行级半连接过滤）；W5 企业标签库（同步/新增/删除写回企微）+ 客户打标签 + 本地备注 + 标签名称解析；W6 客户群同步（≤100 群主分批 + 81017 规避）+ 群列表/详情（群主归属行级过滤 + 成员身份标注 + unionid 脱敏），M2 收官；W7 批量群发任务 + 发送回执（M3 首包：add_msg_template 创建 + 成员级回执/触达明细两表落库 + 后台轮询状态机推进）；W8 数据统计与预警（M4：客户行为日统计本地持久化 + 统计看板五端点 + 预警规则/评估/站内通知）；W9 客户分配/转移 + 获客自动化（M5 收官：离职检测待分配池 + 离职分配/在职转接/群转移逐客户 errcode 如实落库 + 渠道活码 CRUD 写回企微 + 二维码回显）；W10 MySQL 迁移 + 客户初始化/定时增量同步；W11 会话内容存档（RSA/AES 解密 + 独立拉取引擎 + 死信 + 崩溃恢复）；另有朋友圈（任务/回执/预警/门店日统计）、成员操作日志 + 操作预警、工作台/KPI 快照/操作审计、报表订阅、数据质量监控、事件回调接收等增量功能。

## 功能

### 阶段一：企微接入配置
- 配置页（管理壳内页 `/static/index.html`，旧入口 `/static/config.html` 保留）：表单录入 corpid、两套 secret、agentid，secret 密码框 + 明文切换
- 保存配置：明文 secret 服务端 KEK/DEK 信封加密（AES-256-GCM）落库，响应/日志永不返回明文
- 测试连通：真实调用企微 `GET https://qyapi.weixin.qq.com/cgi-bin/gettoken`，分项展示 errcode/耗时
- 密钥轮换：新记录启用，旧记录 status=0 灰度保留（可回溯），写审计
- 审计记录：保存/轮换/停用/测试全部落库，分页查询

### W1：通讯录同步 + 门店映射
- 通讯录全量同步（`app/sync/contacts.py`，同步引擎设计 §3.1）：department/list 拉部门树 → 按 wecom_dept_id upsert → 按部门递归 user/list 拉成员 → 按 wecom_userid upsert + 成员部门关系（多对多）→ 快照对比，企微侧已删除的标记 status=0
- 幂等：全部按业务唯一键 upsert；重复执行不产生重复数据
- 频控：`wecom_client/rate_limit.py` 信号量并发 + 请求最小间隔（接口形态预留 Redis 令牌桶）
- 失败重试：`app/sync/retry.py` 指数退避（最多 3 次，可用 `SCRM_SYNC_RETRY_BASE`/`SCRM_SYNC_RETRY_MAX` 调整）；授权类错误（40013/40029 等）直接失败不重试
- 任务/日志：`wecom_sync_task`（running→success/partial/failed + 统计）+ `wecom_sync_log`（对象级 action/错误码），进度可轮询
- 门店映射：`wecom_department.is_store/store_name` 本地维护，同步不覆盖；门店维度 = 部门树上溯最近 is_store=1 节点
- 凭证：通讯录走自建应用 secret（scope=app token），从启用中的 `wecom_access_config` 解密（仅内存）。**企微官方策略（文档 96079）禁止通讯录同步助手从新 IP 读取通讯录详情，读取类任务一律用自建应用 secret；「通讯录同步 Secret」仅用于 contact_write 写入类任务（预留）**，详见 `docs/fix_48009_dual_secret_2026-11-25.md`
- 管理壳前端（`static/index.html`）：一级图标栏（#1D2B45 60px）+ 二级菜单（180px）+ 多 Tab 页签；页面：组织权限→部门与门店、系统管理→企微接入配置、系统管理→同步任务管理
- 定时调度：`app/sync/scheduler.py` 提供 APScheduler 注册点（挂载点，后续 W 包接入；本包仅手动触发）

### W2：登录鉴权 + RBAC
- 鉴权方案：不透明 Token + 服务端会话（评估报告 R4：可即时吊销）；`system_session` 落 token 的 SHA-256 摘要（不存明文，防拖库伪造）；TTL 默认 8h（`SCRM_SESSION_TTL_SECONDS` 可配），剩余不足半程滑动续期
- 密码哈希：标准库 `hashlib.pbkdf2_hmac`（SHA-256，24 万迭代，随机盐，格式 `pbkdf2$iter$salt$hash`），无新增依赖
- 登录安全：同一用户名连续失败 5 次锁 15 分钟（`SCRM_LOGIN_LOCKOUT_SECONDS` 可配）；错误提示统一「用户名或密码错误」防账号枚举；登录/登出/改密全落 `system_auth_log` 审计
- RBAC：`app/rbac.py` 权限点字典（`wecom:<资源>:<动作>`，读写区分 + 后续 W 包预留命名）+ 六角色映射（PRD §2.1/§2.2）；`require_auth` 会话校验注入 LoginUser（含角色/权限点/数据可见域档位），`require_perm` 按权限点拦截（403）
- 覆盖范围：既有全部业务 API（配置/同步/部门/门店映射/成员）均需鉴权；初始账号 `admin` 首次启动自动创建（密码取 `SCRM_ADMIN_PASSWORD`，未设置则随机生成并打印到启动日志一次）
- 前端：登录页 `static/login.html`（锁定提示/统一错误提示）；管理壳顶栏用户区 + 退出登录；所有 fetch 携带 `Authorization: Bearer <token>`；401 自动跳登录页；token 存 sessionStorage（不落 localStorage）；`/me` 权限点控制菜单显隐

### W3：行级数据权限（SQL 层强制注入）+ 用户管理
- **可见域计算**（`app/data_scope.py`）：`get_visible_scope(login) → VisibleScope`，按**有效配置档位**（PRD §2.3：SELF/DEPT/SUB/ALL；角色档位与账号级数据范围的合成结果，见下文「角色权限配置 + 账号级数据范围」）计算可见部门 id / 成员 id 集合；根部门来源 = 绑定企微成员的归属部门 ∪ `system_user.dept_scope`（本部门根企微部门 id）；SUB 沿部门树递归子孙；DEPT/SUB 账号无任何部门归属时按 SELF 兜底（绑定成员则只看本人，未绑定成员仍为 NONE 无数据）
- **SQL 层强制注入**（评估报告 §2.2.1 核心补强）：`apply_member_scope / apply_dept_scope / apply_follow_member_scope`（W4 客户按跟进成员过滤的预留接入位）/ `visible_task_creators` 统一在查询构造层拼 where，**业务路由只传 LoginUser，禁止自行拼可见域条件**
- 落地接口：`GET members`（按可见成员集过滤）、`GET departments` 与 `store-mapping`（子树裁剪，父不可见时可见子节点提升为根）、`GET tasks` / `tasks/{id}` / `logs`（creator ∈ 可见成员，不可见任务详情 404 防探测）；前端越权构造的筛选参数与可见域取交集自然空集
- **进程内 TTL 缓存**（`SCRM_SCOPE_CACHE_TTL_SECONDS` 默认 30s，0=禁用），通讯录同步完成后主动失效
- **用户管理 API**（`/api/v1/auth/users`，权限点 `system:user:read/write` 仅 admin）：列表（角色/关键字筛选）/ 创建 / 更新（角色、dept_scope、状态、企微绑定、备注，字段级提交）/ 重置密码（吊销该用户全部会话）；末位管理员保护（不允许降权/停用唯一启用中的 admin）；全写操作落 `system_auth_log` 审计
- **数据模型**：`system_user` 新增 `dept_scope`（可空，企微部门 id）；存量库启动时自动 `ALTER TABLE` 增量补列（只加列不动数据）
- **前端**：管理壳新增「用户管理」页（`system:user:read` 控制菜单显隐，写操作按 `system:user:write` 显示）；部门/成员/任务页对低权用户直接展示过滤后数据

### 角色权限配置 + 账号级数据范围（PRD §3.9 U-01～U-05 / §3.10 R-01～R-04；设计 `docs/role_perm_design_2026-11-25.md`）
- **角色 → 权限点改为库内可配置**：新增 `system_role`（编码唯一且创建后不可改、名称、数据可见域档位、内置标记、状态）与 `system_role_perm`（角色-权限点关系，先删后插整表替换）两张表，全库零外键，`system_user.role` 仍存角色编码字符串。`app/rbac.py` 的 `ROLE_PERMS / DATA_SCOPES / ROLE_NAMES` 降级为「默认值与回退兜底」
- **内置六角色首启落库、被清空后不回退默认**：启动期 `role_service.seed_builtin_roles()`（`init_tables()` 之后、`ensure_default_admin()` 之前）幂等落库 6 个内置角色与默认权限点（共 88 行），判据只看「`system_role` 行是否存在」——行存在则完全不动，权限点被清空也以库内为准
- **鉴权链路读库 + TTL 缓存**：`require_auth` / `login` / `me` 统一经 `role_service.resolve_login_grants()` 取权限点与有效配置档位；角色 bundle 进程内缓存（`SCRM_RBAC_CACHE_TTL_SECONDS` 默认 30s）；角色/账号授权变更的写入口提交后调用 `invalidate_rbac_cache()`（连带清空可见域缓存），**目标账号下一个请求即按新值生效，无需重新登录**
- **admin 自锁三道防线**：接口层保存 admin 权限时 `system:user:read/write`、`system:role:read/write` 四个管理入口权限点必须保留（400）；读取层 `get_role_bundle` 对内置 admin 强制并入 `ADMIN_LOCK_PERMS`（直接改库清空也仍然生效）；角色层 admin 不可删除、不可停用。被账号引用的自定义角色不可删除、不可停用（409 带引用数）；停用的角色不可再分配给账号
- **账号级数据范围**：`system_user.data_scope_override`（ROLE / SELF / DEPT / SUB / ALL，NULL 等价 ROLE，写入恒写显式值）。有效配置档位 = 账号级档位非 ROLE 则取之，否则取角色档位；覆盖为 DEPT/SUB 而账号既未绑定企微成员也未设部门根时保存成功，列表与登录响应的 `data_scope_effective` 为 SELF，运行时可见域按 SELF 兜底（未绑定成员则无数据）。用户管理页「数据范围」列继承态显示 `继承角色·<档位>`，覆盖态显示 `<档位> · 覆盖`
- **接口**：角色权限配置六个端点（见下文 API 表，权限点 `system:role:read/write` 仅 admin）；用户管理新增 `GET /role-options`，`role` 由六值枚举放宽为「格式校验 + 库内存在且启用」；`/login`、`/me` 的 `user` 新增 `data_scope_override`、`data_scope_effective`；既有字段只增不改
- **可见域缓存 key**：`(user_id, login.data_scope, dept_scope, wecom_userid)`——用有效配置档位而非角色编码，改角色档位或账号覆盖后新旧结果落在不同 key 上
- **升级方式**：MySQL 走 Alembic `0003_role_perm.py`（**先 `alembic upgrade head` 再重启**）；SQLite 走 `create_all` + 启动幂等补列。角色表缺失时服务照常启动并告警一条，鉴权回退代码常量，角色接口返回 503
- **审计**：`role_create / role_update / role_delete` 与 `user_create / user_update`（含「数据范围 原值→新值，原有效→新有效」）落 `system_auth_log`，权限点差异最多列 8 个超出记「等 N 项」
- **前端**：管理壳新增「角色权限配置」页（`system:role:read` 控制菜单显隐）：左侧角色列表 + 右侧分组权限点矩阵（目录取自 `GET /roles/perms` 单一事实来源），「保存权限」同时提交权限点与数据可见域；自定义角色可新增/停用/删除，admin 的管理入口权限点显示为已勾选且不可取消；修改本人角色后页面自动刷新

### W4：客户同步 + 客户列表/详情
- **客户联系防腐层**（`wecom_client/externalcontact.py`，scope=contact 独立 token）：`get_follow_user_list`（客户联系白名单）、`externalcontact/list`（逐成员 cursor 分页 ≤100/页）、`externalcontact/get`（单查完整标签名）、`externalcontact/batch/get_by_user`（一次 ≤100 成员，响应另按 cursor 分页）；沿用 TokenStore / 错误码分类 / 频控 / token 失效重放（40014/42001 失效缓存后重试一次）
- **客户全量同步**（`app/sync/customers.py`，同步引擎设计 §3.2）：白名单 → 逐成员 list → 批量详情 → 按 `external_userid` 去重 upsert 主表 + 跟进关系表（`(wecom_userid, external_userid)` 唯一）→ 快照对比解除关系标 status=0 → 全部关系解除的客户主表软失效 → 刷新客户级标签聚合；幂等可重入（重跑全 skip）；单成员失败 partial 不阻塞，且拉取失败/离职成员名下关系**豁免快照解除**、不以空详情覆盖已有跟进信息（2026-11-25 数据安全修复，见下文「同步容错」）；未入库跟进成员自动建占位行（member_id 可解析，行级过滤不失效）；白名单为空视为 success；触发 `POST /api/v1/wecom/sync/customers`（409 防重复，同步后失效可见域缓存）
- **敏感字段安全**（评估报告 §2.1.2）：unionid 列级 AES-GCM 加密（复用 KEK/DEK 信封体系，每值独立随机 DEK，密文元组 JSON 存 TEXT）+ HMAC-SHA256 盲索引（域分隔派生密钥，等值查询不落明文）；库内零明文；API 默认脱敏 `un****尾4位`；仅 admin 凭 `wecom:customer:viewSensitive` 查明文（reveal 端点）且写 `system_auth_log` 审计；手机号加密管道已预留（同一 `encrypt_sensitive`/`blind_index` 体系）
- **查询 API**（`/api/v1/wecom/customers`，全部 `require_perm(wecom:customer:read)` + 行级过滤）：客户可见 = 存在任一有效跟进关系（status=1 且 member_id ∈ 可见成员集，`apply_follow_member_scope` 落地）；非 admin 跟进明细同样按可见域裁剪；不可见客户 404 防探测
- **列表筛选**：keyword（昵称/备注）/ follow_userid / store_dept_id（门店节点 + 子孙部门闭包）/ tag_id / follow_state / add_time 范围 / add_way / status；默认按最早跟进添加时间 desc（NULLS LAST + id desc 兜底）；批量组装避免 N+1；行级过滤采用**半连接**（`id IN (非相关子查询)`——相关 EXISTS 经 SQLAlchemy 渲染会让 SQLite 转投选择性差的 member 单列索引）+ `(customer_id, status)` 复合索引，1 万客户四档（ALL/SUB/DEPT/SELF）列表与组合筛选 3 连发实测 0.08~0.12s（PRD C-01 ≤2s）
- **数据模型**：`wecom_customer`（unionid 加密双列）、`wecom_customer_follow`（跟进关系，tag_ids JSON，W5 标签库同步前名称降级展示）、`wecom_customer_tag`（客户级标签聚合）；存量库启动自动建表 + **缺失索引增量补建**（`db.py _ensure_added_indexes`：create_all 不给已存在的表补索引，对照 metadata 补建，幂等可重入）
- **前端**：管理壳新增「客户列表」页（筛选栏 + 表格 + 分页，external_userid 显示脱敏，add_way/follow_state 枚举映射）+ 客户详情弹窗（基础信息 + 跟进成员 + 标签 chips + unionid 脱敏，admin 可点「查看明文」触发 reveal 并留审计）


### W5：企业标签库 + 打标签 + 客户本地备注
- **标签防腐层**（`wecom_client/corptag.py`，继承 ExternalContactClient 复用 contact token/频控/失效重放）：get_corp_tag_list（全量，兼容分组与未分组形态）、add_corp_tag、del_corp_tag（tag_id/group_id 二选一）、mark_tag（add/remove 同时空前置拒绝）
- **标签库同步**（`app/sync/tags.py`，§3.4）：全量拉取 → tag_id 唯一 upsert（tag_type=3 规则组照常落库，前端标注）→ 本次未出现 status=0 软删 → 再现恢复；幂等重跑全 skip；触发 `POST /api/v1/wecom/sync/tags`（409 防重；标签无行级语义，不失效可见域缓存）
- **标签库管理**（`/api/v1/wecom/tags`）：GET 分页筛选（keyword/tag_type/group_id/status，`wecom:tag:read` 含 viewer、不含 wecom_member）；POST 新增（add_corp_tag 写回企微 + 本地回显，仅企业标签 type=1，`wecom:tag:write` 仅 admin/ops_manager）；DELETE 软删（写回企微；规则组不可删）；写操作全落审计
- **客户打标签**（PRD C-04，`POST /api/v1/wecom/customers/{euid}/tags`）：`wecom:customer:mark` 四角色 + 行级校验（客户不可见 404 防探测；wecom_userid 须存在有效跟进关系否则 400；跟进成员须在可见域内否则 403——SELF 档仅自己名下）；幂等（已存在的 add/不存在的 remove 跳过企微调用）；候选只来自企业标签库（未知 id/规则组逐项 failed 不调企微）；每成员每客户 3000 上限；mark_tag 写回成功后本地刷新（invalid_tags 逐项失败）；auth_error 不重试、rate_limit 退避重试；全失败返回 502 + 结构化逐项结果；审计落库
- **本地备注**（PRD C-03，`PUT /api/v1/wecom/customers/{euid}/remark`）：≤500 字存 `wecom_customer.local_remark`，不写回企微；空串=清空；权限/行级口径同打标签；审计落库
- **标签名称解析**（W4 遗留补全）：客户列表/详情/跟进明细 join wecom_corp_tag 补 tag_name；未同步标签库时回退 tag_id（响应 tag_name=None）
- **前端**：客户标签筛选换标签选择器（拉标签库）；列表/详情标签显示名称；打标签弹窗（分组 chips 勾选、跟进成员选择、写回结果反馈）；备注弹窗（保存/清空）；标签库管理页（表格 + 同步/新建/删除，规则组标注）

### W6：客户群同步 + 群列表/详情（M2 收官）
- **客户群防腐层**（`wecom_client/groupchat.py`，继承 ExternalContactClient 复用 contact token/频控/失效重放）：`groupchat_list`（**owner_filter.userid_list ≤100 前置强制**——81017 坑位：不指定 owner_filter 且应用可见范围 >1000 时企微报 errcode=81017，错误信息原样透传；cursor 分页 limit ≤1000；status_filter）+ `groupchat_get`（chat_id → 群详情含 member_list）
- **客户群全量同步**（`app/sync/groups.py`，同步引擎设计 §3.3）：成员白名单 → **按 ≤100 群主分批**（81017 规避）→ 逐批 list 翻页 → 逐群 get → upsert `wecom_group_chat`（chat_id 唯一，owner_member_id 冗余本地成员 id，未入库自动建占位行）+ `wecom_group_member`（chat_id+member_userid 唯一，type 1 内部/2 外部，**外部成员 unionid 列级加密+盲索引，同 W4 口径**）→ 快照：群消失（群主 ∈ 白名单且本次 list 未出现）status=0 解散软失效、成员消失（本次 member_list 未出现）status=0 退群软失效；**失败批次整体豁免解散判定**（该批群主的存量群缺失 ≠ 解散，防误判，口径同 W4）；单群 get 失败不软失效；幂等重跑全 skip（unionid 密文随机，判等用盲索引）；单批失败 partial；触发 `POST /api/v1/wecom/sync/groups`（409 防重；同步后失效可见域缓存）
- **查询 API**（`/api/v1/wecom/groups`，`wecom:group:read` 六角色——wecom_member 靠 SELF 数据域天然只见本人为群主的群）：GET 列表（keyword/owner_userid/**store_dept_id 所属门店**/member_count 区间/create_time 范围/status；建群时间 desc；count 先行 + 批量群主名解析防 N+1；列表项带 `store_dept_id` / `store_name`）；GET `/store-options`（「所属门店」下拉选项：可见范围内正常状态群的群主所归属的门店，去重 + 带群数）；GET `/{chat_id}` 详情（成员列表含内部/外部身份标注、内部成员名/外部客户名解析、**unionid 脱敏 `un****尾4位`**；不可见 404 与不存在**响应逐字节一致**——常量消息不回显 chat_id）
- **所属门店口径**（PRD v4.3 G-01，与客户列表 C-01 共用 `_load_dept_graph` / `_store_subtree_ids`）：客户群按**群主**归属门店——群主归属部门沿部门树上溯到最近的 `is_store=1` 节点；跨部门归属到同一门店去重，跨多门店用顿号拼接（主门店取排序首位）；群主上溯不到门店 → `store_dept_id` / `store_name` 为 null，不出现在任何门店选项中。门店筛选以**非相关 IN 子查询**注入 `owner_member_id`（门店子树内任一归属部门的成员），行级可见域先行注入，门店参数只在可见范围内收窄，越权门店值自然得空集
- **行级数据权限**：群可见 ⟺ 群主 owner_member_id ∈ 可见成员集合；注入方式吸收 W4 P1 教训——`apply_follow_member_scope` 字面量 IN 直传 + `(owner_member_id, status)` 复合索引，无相关 EXISTS/同表嵌套，万级（1 万群+5 万成员）三档 + admin 列表 3 连发实测 0.077~0.094s（PRD G-01 ≤2s）
- **数据模型**：`wecom_group_chat`（chat_id 唯一 + 群主复合索引）、`wecom_group_member`（chat_id+member_userid 唯一 + chat_id 索引）；新表由 create_all 全量建
- **前端**：客户管理新增「客户群管理」子页（筛选栏 keyword/群主/成员数区间/建群时间/状态 + 表格 + 分页 + 同步按钮）+ 群详情弹窗（基础信息 + 群公告 + 成员表格，内部/外部身份徽标 + unionid 脱敏 + 退群标注）

### W7：批量群发任务 + 发送回执（M3 首包）
- **群发防腐层**（`wecom_client/groupmsg.py`，继承 ExternalContactClient 复用 contact token/频控/失效重放）：`add_msg_template`（**前置强制**：text ≤4000 **字节**/附件 ≤9/chat_id_list ≤2000/external_userid ≤1万/group 必填 sender——超限不出站直接抛错；tag_filter 本地口径 `[[tag_id,...],...]` 组内 OR、组间 AND → 企微 `{group:[{fuzzy,tag_id}]}` 转换）+ `get_groupmsg_task`（msgid query 参数 + cursor 分页 → 成员级状态 detail_list）+ `get_groupmsg_send_result`（msgid+userid query 参数 → 触达明细 send_list）+ `get_groupmsg_list_v2`（对账备用）。⚠️ **add_msg_template 成功 ≠ 发送完成**——仅创建任务返回 msgid，发送由成员在企微客户端确认
- **创建 API**（`POST /api/v1/wecom/msg-tasks`，`wecom:msg:create` 四角色）：圈选互斥/文本字节/附件数/群数/客户数 **schema 服务端双保险**（422）；发送成员必须**在职**（400）且 ∈ 可见域（403）；single+specify 圈选客户经「可见成员跟进」行级过滤 + 每客户须被发送成员跟进（有效空 → 400）；group+specify 圈选群经「群主 ∈ 可见域」过滤（有效空 → 400）；**频控预检**（每月每客户/群接收数 = 当月天数，本地按当月已创建任务目标 JSON 估算）→ 超限 **409 风险提示**，force=true 确认创建且 risk_noted=1；企微调用失败也落库（status=failed + errcode/errmsg 可查）；single 不传 sender（企微按跟进关系派发，联调固化口径），group sender 必填单一成员
- **回执拉取**（`app/sync/msg_receipt.py`）：`refresh_msg_task` 拉成员回执 upsert `wecom_msg_receipt`（msg_task_id+member_userid 唯一，send_status 存企微原始码 0/1/2-4）→ 对已发送成员拉触达明细 upsert `wecom_msg_send_detail`（msg_task_id+member_userid+**target_key 非空列** 唯一规避 SQLite NULL 唯一性陷阱；target_key = external_userid(single)/chat_id(group)）→ `compute_status` 状态机推进：**created（待成员确认）→confirming（确认中）→done（全员已发）/partial（无人待发且有失败）**；canceled/failed 绝对终态（done/partial 允许手动刷新迟到数据）；拉取失败不推进状态机（防误判）但推进轮询元数据（防忙转）
- **后台轮询器**（`app/sync/msg_poller.py`，FastAPI lifespan 常驻协程）：创建后 30s×10 轮（≈5min）密集跟踪 → 指数拉长 min(1h, 30s×2ⁿ) → **创建 24h 窗口外停止**；终态不再轮询；独立 SessionLocal 不阻塞事件循环；`SCRM_MSG_POLL_*` 环境变量可加速（测试 0.2s 真实运行验证状态机与停止条件）；手动刷新 `POST /{id}/refresh` 兜底
- **查询 API**（`/api/v1/wecom/msg-tasks`，`wecom:msg:read` 五角色含 viewer）：GET 列表（status/chat_type/keyword/时间范围）；GET `/{id}` 详情（**三要素统计**：已发送成员数/触达客户数/未发送成员 + 成员状态表）；GET `/{id}/send-result` 触达明细分页（客户/群可追溯 + 企微原始状态码 + 名称解析）；POST `/{id}/cancel` **确认前取消**（本地语义 + 审计，如实说明企微无撤回接口；仅创建者或 ALL 档，已确认/发送 → 400）
- **行级数据权限**：任务可见 ⟺ 创建者=本人或可见域内成员（复用 `visible_task_creators`）；详情/触达明细 404 与不存在**响应逐字节一致**（防探测，口径同 W6）
- **数据模型**：`wecom_msg_task`（uk_msgid + status/create_time/creator 索引）、`wecom_msg_receipt`（msg_task_id+member_userid 唯一）、`wecom_msg_send_detail`（msg_task_id+member_userid+target_key 唯一）
- **前端**：一级导航新增「触达运营」模块 + 群发任务页（筛选 + 状态徽标：待确认橙/确认中蓝/完成绿/部分完成橙/取消灰/创建失败红）+ **4 步创建向导**（类型→圈选→内容→发送者，前端字节计数/附件数拦截）+ 详情弹窗（三要素卡片 + 成员状态表 + 触达明细分页 + 刷新回执/取消）+ **频控风险弹窗**（409 → 「仍要创建」force 重试）

### W8：数据统计与预警（M4）
- **统计防腐层**（`wecom_client/statistics.py`，继承 ExternalContactClient 复用 contact token/频控/失效重放）：`get_user_behavior_data`（**前置强制**：userid 单次 ≤100 由调用方分批、窗口跨度 ≤30 天、end>start、秒级时间戳——超限不出站直接抛错；返回六指标 behavior_data，批量不返回逐人明细）
- **统计同步引擎**（`app/sync/stats.py`）：get_follow_user_list 白名单 → ≤100 分批 → 拉「统计日 0 点 → 次日 0 点」当日窗口 → 六指标解析（new/negative/chat/message/reply_percentage/avg_reply_time；**缺失均值字段记 NULL 不记 0**，防污染窗口均值）→ **门店归属解析**（成员 → 归属部门 → 沿 parent_id 上溯首个 is_store=1 部门，冗余落 store_dept_id 列，查询期不 join 部门树）→ upsert `wecom_stat_daily`（(stat_date, member_userid) 唯一，**幂等可重入**）；批失败按**批次级成败**判 partial（成功批 0 行不误判 failed）；`stat_date` 传历史日期 = 补拉覆盖（企微仅保留 180 天 → **本地持久化即长期趋势方案**）；每日 05:00 定时（scheduler）+ `POST /sync/stats` 手动触发（409 防重）
- **统计查询 API 五端点**（`/api/v1/wecom/stats`，`wecom:stat:read` 五角色，行级 = 统计成员 ∈ 可见成员字面量 IN）：`/overview` 指标卡片（客户总数沿用 W4 半连接口径 + 今日新增/流失 + 累计 + 近 N 日序列 + 环比，昨日 0 今日>0 → None「新增口径」）；`/trend` 近 N 天（≤180）双序列 + 门店/成员下钻（域外哨兵空结果防探测）；`/store-loss` 门店流失看板（当日/累计/环比，仅可见门店）；`/member-rank` 成员排行（新增/流失/回复率排序 + 日期范围 + 分页）；`/loss-detail` 客户流失明细（**快照解除口径**：跟进关系消失即删除/拉黑证据，loss_type 统一「删除/拉黑」合并展示；keyword 经客户主表半连接）
- **预警引擎**（`app/alerts.py`）：规则 = 指标（new_contact/negative_feedback）× 维度（store/member）× 阈值（≥/≤）× 周期（day/n_days 近 N 日滑动窗口，**窗口终点=统计日**）；命中生成 `wecom_alert_record`；**同规则同周期去重**（(alert_rule_id, hit_date, dimension_key) 唯一 + 先查后插双保险，dimension_key 非空列规避 SQLite NULL 唯一性陷阱——口径同 W7 target_key）；跨日窗口滑动 → 新记录；停用/删除规则不评估；命中时落**规则快照 JSON**（规则被改/删后记录仍可读可追溯）；评估时机 = **统计落库 finally 钩子**（失败/部分数据也评估，宁缺勿漏）+ 手动 `POST /alert-rules/evaluate`
- **预警 API**（`/api/v1/wecom/alert-rules` 规则 CRUD+评估、`/api/v1/wecom/alerts` 记录列表/处理）：规则配置/评估/处理 `wecom:alert:config` 仅 admin/ops_manager；记录查看 `wecom:alert:read` 五角色，**行级 = 通知对象含本人（'*' 全员）或配置权限全量**（通知对象快照优先、回退关联规则当前值）
- **通知渠道**：本包仅**站内**（预警记录列表即通知列表，「未处理」即「未读」+ unread 计数）；企微消息/邮件为接口位（NOTIFY_CHANNELS 枚举）不实现
- **数据模型**：`wecom_stat_daily`（uk stat_date+member_userid + store 冗余列）、`wecom_alert_rule`（scope/notify_targets JSON）、`wecom_alert_record`（uk_rule_date_key + rule_snapshot 快照）
- **前端**：一级导航新增「数据统计」模块 + 统计看板页（KPI 四卡片 + **SVG 双序列趋势图**（新增蓝/删除红）+ 天数/门店/成员下钻 + 门店流失表 + 成员排行 + 流失明细）+ 预警中心页（规则表 + 记录表含未读徽标/标记处理 + 手动评估 + 统计同步触发含 stat_date 补拉）

### W9：客户分配/转移 + 获客自动化（M5 收官）
- **防腐层**（`wecom_client/transfer.py` 继承 ExternalContactClient 复用 contact token/频控/失效重放）：`transfer`（在职/离职继承共用端点，**返回逐客户 errcode**——0 接替完成/81051 已接替/81052 原成员无此客户/81054 接替成员非客户联系人，0/81051=成功口径固化）、`groupchat/transfer`（**failed_chat_list 语义：不在列表=成功**）、`get_unassigned_list`（企微侧离职客户对账用）/`transfer_result`（接替状态查询）；`wecom_client/contactway.py`：渠道活码四接口（add/update/del/get_contact_way + config 归一约束）
- **待分配池**（本地口径）：离职成员 = `wecom_member.status=0`（通讯录同步既有快照对比机制自动发现，无新增同步逻辑）；`GET /transfers/pending` 返回离职成员名下有效跟进客户 + 其为群主的有效群（行级=离职成员 ∈ 可见成员）
- **分配/转移 API**（`/api/v1/wecom/transfers`）：`POST /customer` 离职分配、`POST /customer-active` 在职转接（本地前置校验：移交方有跟进关系 + **接替方已是客户联系人**（企微 81054 约束），不满足项本地失败**不出站**）、`POST /group` 客户群转移、`GET /records` 记录分页；执行权限 `wecom:transfer:exec`（admin/ops_manager/store_leader），查看 `wecom:transfer:read` 五角色；**行级=可见域须同时覆盖移交方与接替方**（403）
- **高危写一致性口径（核心）**：逐客户结果**如实**——仅企微返回成功（0/81051）的项做本地即时转接，失败项原跟进关系保持不变；部分成功 200 + 逐项 results（status/errcode/errmsg/local_action），全部失败 502 + 逐项结果；本地即时转接三态：接替人已有有效行→原行**解除**（保历史）/仅有已解除行→**解除+恢复**/无行→**改写**（规避 uk_userid_external 唯一键）；每次转移落 `wecom_transfer_record` 逐项留痕（含 err_code/err_msg）+ system_auth_log 审计
- **获客自动化（渠道活码）**（`/api/v1/wecom/contact-ways`，`wecom:contactway:config` 仅 admin/ops_manager）：CRUD 全部直连企微（**本地不脱离企微创建活码**，同 W5 标签库口径），企微成功才落本地；config_id 唯一 + 二维码链接回显（前端 `<img>` 直显）+ 使用成员/自动标签（auto_add_tag 可选扩展）JSON 列；删除写回企微后本地软删保历史
- **数据模型**：`wecom_transfer_record`（customer/group 二类逐项记录，扩展 err_code/err_msg 列）、`wecom_contact_way`（uk config_id）
- **前端**：一级导航新增「客户分配」模块 + 客户分配页（离职成员概览 + 待分配客户/待转移群 + **分配向导弹窗**（离职分配/在职转接/群转移三 Tab，逐项结果表回显）+ 转移记录表）+ 获客活码页（二维码缩略图 + 新建/编辑弹窗）

### W10：MySQL 迁移 + 数据库连接配置（T1）
- **连接层三级优先级**（`app/db.py`，启动时一次确定，v1 不做进程内热切换）：① `DATABASE_URL` 环境变量（显式注入，测试/CI 走这里）→ ② `system_db_config` 表 `status=1` 启用配置（密码 KEK/DEK 信封解密；**配置表始终维护在本地 SQLite 元库**，与业务库解耦）→ ③ 本地 SQLite `data/scrm.db` 兜底。表配置读取失败（KEK 缺失/解密失败/表不存在）仅告警回退兜底，不阻断启动，日志零明文
- **MySQL 引擎参数**：PyMySQL 同步驱动（`mysql+pymysql://`），pool_size=10 / max_overflow=20 / pool_pre_ping / pool_recycle=3600 / charset=utf8mb4；`build_engine_from_config(cfg)` 纯函数供配置页测连与未来热切换共用
- **数据库连接配置 API**（`/api/v1/system/db-config`，`system:dbconfig:*` 仅 admin，写操作落 `wecom_config_audit` 审计 action=dbconfig_*）：列表（含生效来源标注 env/table/sqlite-fallback，密码只给 `****`）/ 保存（自动测连结果落库）/ 测试连接（独立临时 engine SELECT 1+VERSION，不动主 engine）/ 启用（强制测连通过才可启用，全局唯一启用，响应 `effective_after_restart:true`）/ 停用（重启后回退 SQLite 兜底）
- **热切换策略 v1 = 保存 + 重启生效**（运行中同步任务/轮询器挂旧 engine，进程内 dispose+rebuild 有半状态风险，不做）
- **SQLite→MySQL 搬迁脚本**（`scripts/migrate_sqlite_to_mysql.py`）：以 `Base.metadata` 为单一事实来源，`sorted_tables` 拓扑序流式复制（源库只读打开，executemany 分批 INSERT 每批 commit，源库缺失的新列目标留 NULL），幂等可重跑（目标表非空先清空），AUTO_INCREMENT=max(id)+1 修正，DATETIME 毫秒截断到秒防 MySQL 四舍五入；`--verify` 三段校验（逐表行数一致 + 关键表抽样 1000 行等值 + 唯一键 GROUP BY 无损），失败退出非零
- **跨库兼容专项**：MySQL 8 无 `NULLS LAST` 语法，4 处排序（customers.py 客户列表最早跟进时间 / groups.py 建群时间 / stats.py 回复率排行与流失明细）统一改为 `col.is_(None)` 前置排序列（SQLite 行为等价，W4/W6/W8 套件回归验证）
- **前端**：系统管理 →「数据库连接」页（配置列表 + 生效来源提示 + 新增/编辑弹窗 + 测连/启停用按钮，仅 admin 可见）

### W10：客户初始化 + 定时增量同步（T2/T3）
- **客户初始化**（`app/sync/customer_init.py`）：`get_follow_user_list` 白名单 → ≤100 成员/分片（`wecom_customer_init_shard`）→ `batch/get_by_user` cursor 分页批量详情 → 共享落库层 `customer_common`（upsert_contact_details/release_stale_follows/refresh_customer_tags，加密盲索引/软删/占位成员口径三路一致）。分片独立事务 + 失败自动重试 `SCRM_INIT_SHARD_RETRY`（默认 2，指数退避），断点续跑 resume 只重跑非 done 分片，崩溃恢复 running→pending；进度=完成分片/总分片，API 含 ETA；与增量双向互斥 409
- **定时增量同步**（`app/sync/customer_delta.py`）：`externalcontact/list` 轻量拉取（仅关系列表）与本地有效关系 diff，三态——新增对批量详情落库（entries 过滤到仅新增客户，**未变化行零写库含 sync_time**）/ 解除对显式模式软删 status=0 / 无变化零调用；**单成员 list 失败豁免**（其名下不做解除判定防误删），其余正常，有失败 → partial。进度沿用 `wecom_sync_task`
- **定时调度**（`app/sync/scheduler.py` + `main.py` lifespan 挂 `AsyncIOScheduler`）：cron 通讯录 03:00 / 行为统计 05:00（W8，落库后自动评估预警）+ interval 客户增量默认 30 分钟（`SCRM_DELTA_INTERVAL_MINUTES` 可调）；调度触发与初始化互斥（running 则本轮跳过）
- **API**：`POST/GET /api/v1/wecom/sync/customer-init`（触发/列表/latest/进度/分片/resume）+ `POST/GET /api/v1/wecom/sync/customer-delta`（触发/latest 上轮概览）；前端同步任务页初始化卡片（进度条/分片明细/续跑）+ 增量卡片（立即执行 + 上轮结果）

### 成员操作日志 + 操作预警（2026-11-27 上线，2026-12-03 规则校准）
- **操作日志同步**（`app/sync/member_oper_log.py`）：企微 100178 接口，T-1 切 12 片（2h）× Semaphore 并发拉取 + cursor 翻页，detail_hash 幂等 upsert 明细表，日汇总表 `wecom_member_oper_log_daily`（GROUP BY userid+oper_type）为看板聚合唯一数据源；成员快照 `wecom_member_oper_log_member`（每日一次进程级缓存，含 dept_names 门店归属）
- **操作类型枚举**（企微 100178 官方定义，2025/07/10 版）：1 添加外部联系人、2 删除外部联系人、3 标记企业客户、4 新设备登录、5 更换手机号、6 绑定微信号、7 换绑微信号、8 邀请成员、9 封禁登录、11 修改昵称、12 修改姓名、13 副设备登录、15 确认高级功能订单、16 应用变更、17 确认会话内容存档订单、20 封禁互通、21 锁定设备
- **预警规则**（`_evaluate_oper_log_alerts`，2026-12-03 校准）：
  - R2：单成员单日同一操作类型次数超阈值（high）。**添加外部联系人（type=1）不预警**（正常获客）；**删除外部联系人（type=2）单成员单日 >5 次（≥6）才预警**（`SCRM_OPERLOG_ALERT_DEL_EXTERNAL_DAILY`，默认 6）；其余类型维持 `SCRM_OPERLOG_ALERT_MEMBER_DAILY`（默认 3）
  - R3：某操作类型全公司单日总量 > `SCRM_OPERLOG_ALERT_TYPE_DAILY`（默认 50，mid），userid 存哨兵 `__company__`；**添加外部联系人（type=1）排除**（正常获客量级大）
  - 去重：UK (oper_date, rule_code, userid) upsert；R1/R4（敏感类型锚点）留占位
- **操作预警 API**（`/api/v1/wecom/oper-log/alerts`）：分页列表支持 `status`（pending/claimed/done/ignored 四态）、`level`（high/mid）、`month`（YYYY-MM，覆盖 start/end）、`store_dept_id`（门店下钻，复用 `_member_store_ids_cached` + `_group_store_guard` 门店机制，域外返回空）；**门店筛选时排除 R3「全公司」哨兵记录**（不归属任何门店）

### 朋友圈（moment，2026-11-25 设计，11-26 起交付）
- **朋友圈任务**（`app/routers/moments.py` + `wecom_client/moment.py`）：本地创建任务（`add_moment_task` 提交异步创建，成员在企微客户端确认后才发表，**不做直接外发**）；列表/详情（三要素 + 发表率 + 门店列 + 门店筛选）；可见域按创建人过滤（`visible_task_creators`，admin 全量）
- **回执两阶段轮询**（`app/sync/moment_poller.py` + `moment_receipt.py`）：任务状态机推进 + 回执/送达明细/互动落库（`wecom_moment_task` / `wecom_moment_send_detail` / `wecom_moment_interaction`）；`moment_display.py` 送达计数对账；回调实时留 P2
- **朋友圈预警**（`app/moment_alerts.py`，独立于 W8 行为预警）：三规则本地代理（发表率偏低 `publish_low` / 触达骤降 `reach_drop` / 触达大增 `reach_spike`），逐店逐日 + 逐任务，每日 08:50 评估 [T-2, T-1]，去重键 (rule, 日期, store, task)；门店行级 = 任一执行成员命中可见门店即可见
- **门店日统计**（`app/sync/moment_display.py` 内 `moment_store_daily`）：朋友圈触达按门店归集日统计

### 会话内容存档（W11，2026-11-22 交付）
- **独立凭证体系**：会话存档 secret + RSA 公私钥与客户联系 secret 严格隔离（独立 token scope `chatarchive`）
- **解密原语**（`app/crypto_archive.py`）：RSA-2048/PKCS#1 v1.5 + AES-256-CBC（IV=key[:16] PKCS7），与 `app/crypto.py` 信封加密（KEK/DEK）两套原语严禁混用
- **独立拉取引擎**（`app/sync/chatarchive.py`，不继承 SyncRunner）：游标持久化 + 按 `publickey_ver` 解密 + 死信（`wecom_chat_archive_deadletter`）+ 媒体窗口拉取（`wecom_client/msgaudit.py` getchatdata/getmedia）+ 落库 + 统计聚合 + 崩溃恢复；5 分钟 interval 调度
- **路由**（`app/routers/chatarchive.py`）：存档员工管理 / 配置 / 同步触发 / 会话查看统计；明文查看与媒体回显标记 T3 留待实现
- **事件回调接收**（`app/routers/wecom_callback.py` + `wecom_client/callback_crypto.py`）：验签 + AES 解密 + receive_id 校验 + 幂等 + 重放防护；长连接 EventReceiver（`wecom_client/longconn.py`）仍为占位待联调

### 工作台 / KPI 快照 / 操作审计（2026-12-01 交付）
- **工作台首页**（`app/routers/dashboard.py`）：`GET /summary` 聚合接口（权限 `wecom:stat:read`）
- **KPI 时序快照**（`app/sync/kpi_snapshot.py`）：每日 06:00 固化全司 5 项存量 KPI（口径复用 stats.py，`wecom_kpi_snapshot` uk_snap_metric_date_store 幂等）
- **操作审计**（`app/audit.py` + `app/routers/audit.py`）：独立会话埋点 + rbac deny 埋点 + view 埋点；`/wecom/audit/logs|export` 只追加台账（`system:audit:read` 仅 admin/ops_manager）

### 报表订阅 / 数据质量监控（2026-12 交付）
- **报表订阅**（`app/routers/reports.py` + `app/report_subscription.py`）：订阅列表（含最近发送状态）/ 新建 / 修改（启停/时刻/收件人/周期）/ 删除（软删）/ 手动立即发送（验证 SMTP 链路，回写最近发送状态）
- **数据质量监控**（`app/routers/data_quality.py`）：聚合页（归属率 / 任务健康 / 快照覆盖 / 全量完成度 / 字段缺失率），`GET /api/v1/wecom/data-quality/summary`

### 规则标签 / 流失快照 / 群统计
- **规则标签**（`app/sync/rule_tags.py` + `app/routers/tags.py`）：客户规则标签名目录（`wecom_rule_tag_name` 目录化）
- **流失快照**（`app/sync/stats.py` 内）：跟进关系快照解除口径的客户流失事件（`wecom_follow_loss_event`）
- **群统计**（`app/sync/group_stats.py`）：客户群维度统计聚合

## 快速启动

```bash
# 1. 安装依赖（Python 3.13）
python -m pip install -r requirements.txt

# 2. 生成并设置 KEK 主密钥（32 字节 base64，务必妥善保管，丢失=密文不可恢复）
python -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"

# Windows (Git Bash)
export SCRM_KEK="上一步输出的字符串"

# Windows (CMD / PowerShell)
set SCRM_KEK=...      # CMD
$env:SCRM_KEK="..."   # PowerShell

# 3. 启动（默认 127.0.0.1:8000，可用 PORT 环境变量改端口）
python run.py
```

浏览器打开 <http://127.0.0.1:8000/>（自动跳转到管理壳 `/static/index.html`）。

> **SCRM_KEK 未设置时启动会直接报错**，这是刻意设计（绝不静默降级为明文存储）。

## 配置项（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `SCRM_KEK` | **必填** | 32 字节 base64 的 KEK 主密钥，用于信封加密包裹每条 secret 的 DEK |
| `SCRM_KEK_VERSION` | `v1` | KEK 版本号，随密文元组落库，供 KEK 轮换迁移 |
| `DATABASE_URL` | `sqlite:///data/scrm.db` | 数据库连接串，可切换 MySQL（如 `mysql+pymysql://user:pwd@host:3306/scrm`） |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | 服务监听地址 |
| `SCRM_SYNC_RETRY_BASE` | `1.0` | 同步重试退避基准秒数（测试加速可调小） |
| `SCRM_SYNC_RETRY_MAX` | `3` | 同步调用最大重试次数 |
| `SCRM_ADMIN_PASSWORD` | 随机生成 | 初始 admin 密码；未设置则随机生成并打印到启动日志一次 |
| `SCRM_SESSION_TTL_SECONDS` | `28800`（8h） | 登录会话 TTL |
| `SCRM_LOGIN_LOCKOUT_SECONDS` | `900`（15 分钟） | 连续登录失败 5 次后的锁定时长 |
| `SCRM_SCOPE_CACHE_TTL_SECONDS` | `30` | 行级可见域进程内缓存 TTL（秒，0=禁用；通讯录同步后自动失效） |
| `SCRM_RBAC_CACHE_TTL_SECONDS` | `30` | 角色 bundle（名称 + 档位 + 权限点集）进程内缓存 TTL（秒，0=禁用，每个请求直查库）；角色/账号授权变更后写入口自动失效；多 worker 部署需严格即时时设为 0 |
| `SCRM_WECOM_API_BASE` | `https://qyapi.weixin.qq.com` | 企微 API 基地址（W5：联调指向内网网关/测试 mock 用，生产留默认） |
| `SCRM_MSG_POLL_BASE_SECONDS` | `30` | W7 群发回执轮询基准间隔（秒，测试加速可调小） |
| `SCRM_MSG_POLL_FAST_ROUNDS` | `10` | W7 轮询密集轮数（基准间隔 ×该轮数 ≈ 创建后 5 分钟内密集跟踪） |
| `SCRM_MSG_POLL_MAX_SECONDS` | `3600` | W7 轮询间隔封顶（指数拉长上限 1h） |
| `SCRM_MSG_POLL_WINDOW_HOURS` | `24` | W7 回执轮询窗口（创建后该时长外停止轮询） |
| `SCRM_MSG_POLL_TICK_SECONDS` | 同 BASE | W7 轮询器外层循环节拍（秒） |
| `SCRM_TEST_DATABASE_URL` | 空 | W10 测试 MySQL 回归注入：设置后全部 QA 套件在该 DSN 库上运行（默认 sqlite 行为不变；套件内不写死连接串） |
| `SCRM_INIT_SHARD_RETRY` | `2` | W10 初始化分片失败自动重试次数（指数退避） |
| `SCRM_INIT_RATE_CONCURRENCY` | `2` | W10 初始化专用低频控并发数 |
| `SCRM_INIT_RATE_INTERVAL` | `0.1` | W10 初始化专用频控最小间隔（秒） |
| `SCRM_DELTA_INTERVAL_MINUTES` | `30` | W10 客户增量同步定时间隔（分钟，APScheduler interval） |

## MySQL 部署与搬迁（W10 T1）

```sql
-- 1. 目标 MySQL 8 建库（utf8mb4，表继承库默认，create_all 原样可用）
CREATE DATABASE IF NOT EXISTS scrm DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
```

```bash
# 2. 方式一：env 显式注入（推荐生产/CI；优先级最高）
export DATABASE_URL="mysql+pymysql://scrm_app:密码@127.0.0.1:3306/scrm?charset=utf8mb4"
python run.py

# 2. 方式二：后台配置页（系统管理 → 数据库连接，admin）保存并启用，重启服务生效
#    密码信封加密落库（本地 SQLite 元库 system_db_config），启用前强制测连

# 3. 存量 SQLite 一次性搬迁（服务停写后执行；先备份 data/scrm.db）
python scripts/migrate_sqlite_to_mysql.py \
    --sqlite-url "sqlite:///data/scrm.db" \
    --mysql-url "mysql+pymysql://scrm_app:密码@127.0.0.1:3306/scrm?charset=utf8mb4" \
    --batch-size 2000 --verify
# 拓扑序流式复制 + 行数/抽样/唯一键三段校验；失败退出非零；幂等可重跑
# 密文/盲索引字节级复制（KEK 不变，无需重算）；--dry-run 可先演练复制计划

# 4. 测试套件 MySQL 回归（默认 sqlite 零改动；注入后全部套件跑 MySQL 库）
export SCRM_TEST_DATABASE_URL="mysql+pymysql://scrm_app:密码@127.0.0.1:3306/scrm_qa?charset=utf8mb4"
python tests/test_w10_mysql_eng.py   # W10 工程师自测（含 MySQL 专项）
python tests/test_role_perm.py       # 角色权限配置 + 账号级数据范围（含「删表后启动回退常量」专项）
```

**发布顺序（角色权限配置 / Alembic 0003 起，必须遵守）**：MySQL 环境**先执行 `alembic upgrade head`，再重启服务**。0003 新建 `system_role` / `system_role_perm` 两张表并给 `system_user` 加 `data_scope_override` 列；若先重启后迁移，服务仍可启动但启动日志会出现一条 `system_role 表未建立` 告警，鉴权临时回退代码常量（行为与改造前一致），「角色权限配置」接口返回 503 `角色数据表未初始化，请先执行数据库迁移`。SQLite 本地开发无需迁移：启动期 `create_all` + 幂等补列自动补齐。

```bash
alembic upgrade head        # 0001 → 0002 → 0003；alembic_version=0003
alembic downgrade 0002      # 回滚：删除两张角色表与 data_scope_override 列（自定义角色与账号覆盖设置丢失，执行前必须备份）
```

## API（前缀 `/api/v1/wecom/config`）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 当前启用配置（secret 脱敏 `****尾4位`）+ 最近轮换记录 |
| `/` | POST | 保存/更新配置（首次必须含 corpid + 客户联系 secret；已有配置时留空的 secret 保留原值） |
| `/test-connection` | POST | 用当前配置（或请求体传入值）调企微 gettoken 分别验证两套 secret |
| `/rotate` | POST | 密钥轮换：`{"secret_type":"contact\|app","new_secret":"...","remark":"..."}` |
| `/history` | GET | 审计分页：`?page=1&page_size=10&action=rotate` |

## API（前缀 `/api/v1/system/db-config`，W10 新增，`system:dbconfig:*` 仅 admin）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 配置列表（密码 `****`；含当前生效来源标注 env/table/sqlite-fallback） |
| `/` | POST | 新建/更新配置（保存时自动测试连接，结果落库；留空密码保留原密文） |
| `/{id}/test-connection` | POST | 连接测试（SELECT 1 + 版本查询，返回耗时/版本；独立临时 engine，不动主 engine） |
| `/{id}/activate` | POST | 启用（强制测连通过；原启用项自动停用；响应 `effective_after_restart:true`） |
| `/{id}/disable` | POST | 停用（停用后重启回退 SQLite 兜底） |

## API（前缀 `/api/v1/wecom/sync`，W1 新增）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/contacts` | POST | 触发通讯录全量同步（后台执行，立即返回 task_id；需已配置自建应用 secret） |
| `/tasks` | GET | 同步任务分页：`?page=1&page_size=10&task_type=contact&status=running` |
| `/tasks/{id}` | GET | 任务详情（进度百分比/统计/耗时/日志条数） |
| `/logs` | GET | 对象级日志分页：`?task_id=1&object_type=member&status=0` |
| `/departments` | GET | 部门树（含 is_store/store_name 门店映射与成员数） |
| `/departments/store-mapping` | GET | 门店映射平铺列表 |
| `/departments/store-mapping` | PUT | 维护映射：`{"department_id":1,"is_store":true,"store_name":"成都宝悦"}` |
| `/members` | GET | 成员分页：`?keyword=张&department_id=2&status=1`（mobile 脱敏；W3 按可见域过滤） |

W3 起，上述同步读接口均在 SQL 层按登录用户可见域（SELF/DEPT/SUB/ALL）过滤，`ALL`（admin）全量。

## API（前缀 `/api/v1/wecom/sync`，W4 新增）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/customers` | POST | 触发客户全量同步（后台执行，立即返回 task_id；需已配置客户联系 secret；running 中重复触发 409） |
| `/tags` | POST | 触发企业标签库全量同步（W5；同上口径，running 中重复触发 409） |
| `/groups` | POST | 触发客户群全量同步（W6；需客户联系 secret，按 ≤100 群主分批拉取；running 中重复触发 409） |

## API（前缀 `/api/v1/wecom/customers`，W4 新增，需 `wecom:customer:read`）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 客户列表：`?page=1&page_size=20&keyword=陈&follow_userid=zhangsan&store_dept_id=2&tag_id=etTAG3&follow_state=1&add_way=3&add_time_start=2026-11-01&add_time_end=2026-11-30&status=1`；默认最早跟进时间 desc；unionid 脱敏返回 |
| `/{external_userid}` | GET | 客户详情（基础信息 + 跟进成员明细 + 标签 + 门店上溯；不可见 404 防探测；unionid 脱敏） |
| `/{external_userid}/follows` | GET | 跟进关系明细（含解除历史；非 admin 按可见域裁剪） |
| `/{external_userid}/reveal-unionid` | POST | 查看明文 unionid（仅 admin，权限点 `wecom:customer:viewSensitive`；成功写审计 `sensitive_view`） |
| `/{external_userid}/tags` | POST | 打/取消标签：`{"wecom_userid":"...","add_tag":[],"remove_tag":[]}`（W5，权限 `wecom:customer:mark`；逐项结果 success/skipped/failed；全失败 502） |
| `/{external_userid}/remark` | PUT | 本地备注：`{"wecom_userid":"...","remark":"≤500字"}`（W5，不写回企微；空串=清空） |

## API（前缀 `/api/v1/wecom/tags`，W5 新增）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 标签库分页：`?page=1&page_size=50&keyword=高&tag_type=1&group_id=etg1&status=0`（`wecom:tag:read`，含 viewer） |
| `/` | POST | 新增企业标签：`{"tag_name":"...","group_id":"etg1??"}`（add_corp_tag 写回 + 回显；`wecom:tag:write` 仅 admin/ops_manager；仅 type=1） |
| `/{tag_id}` | DELETE | 删除企业标签（del_corp_tag 写回 + 本地软删；规则组 400；`wecom:tag:write`） |

## API（前缀 `/api/v1/wecom/groups`，W6 新增，需 `wecom:group:read` 六角色）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 客户群列表：`?page=1&page_size=20&keyword=宝悦&owner_userid=zhangsan&store_dept_id=2&member_count_min=3&member_count_max=200&create_time_start=2026-11-01&create_time_end=2026-11-30&status=1`；默认建群时间 desc；行级按群主归属过滤；列表项含 `store_dept_id` / `store_name`（按群主归属门店，无归属为 null） |
| `/store-options` | GET | 「所属门店」下拉选项：`{items:[{dept_id,name,group_count}]}`，仅含当前账号可见范围内有正常状态群的门店，按部门表顺序；群主无门店归属的群不计入 |
| `/{chat_id}` | GET | 群详情：基础信息 + 成员列表（member_type 1 内部/2 外部标注、成员名解析、外部 unionid 脱敏、退群状态）；不可见 404 与不存在逐字节一致（防探测） |

## API（前缀 `/api/v1/wecom/msg-tasks`，W7 新增，创建/取消 `wecom:msg:create` 四角色，查看 `wecom:msg:read` 五角色含 viewer）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/` | POST | 创建群发任务：`{"task_name","chat_type":"single\|group","target_type":"all\|tag\|specify","tag_filter","external_userids","chat_ids","sender_userids","allow_select","text","attachments","force"}`；圈选/内容约束 schema 双保险（422）+ 行级圈选过滤（有效空 400）+ sender 在职/跟进/可见域 + 频控预检（超限 409 → force 确认 risk_noted=1）；企微失败也落库（status=failed + errcode） |
| `/` | GET | 任务列表：`?page=1&page_size=10&status=created&chat_type=single&keyword=双十一&create_time_start=&create_time_end=`；行级按创建者可见域过滤 |
| `/{id}` | GET | 任务详情：配置 + 三要素统计（已发送成员/触达客户/未发送成员）+ 成员状态表；不可见 404 与不存在逐字节一致（防探测） |
| `/{id}/send-result` | GET | 触达明细分页：`?member_userid=&send_state=&page=&page_size=`（客户/群可追溯 + 企微原始状态码 0-4） |
| `/{id}/refresh` | POST | 手动刷新回执（立即拉取一轮，后台轮询兜底；done/partial 亦可刷新迟到数据） |
| `/{id}/cancel` | POST | 确认前取消（本地语义 + 审计，如实说明企微无撤回接口；仅创建者或 ALL 档；已有成员确认/发送 → 400） |

## API（前缀 `/api/v1/wecom/stats`，W8 新增，`wecom:stat:read` 五角色，行级=统计成员 ∈ 可见域）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/overview` | GET | 指标卡片：`?days=30`（≤180）→ 客户总数 + 今日新增/流失 + 累计流失 + 近 N 日双序列 + 环比（昨 0 今>0 → null） |
| `/trend` | GET | 近 N 天每日新增 vs 删除/拉黑序列（含环比）：`?days=&store_dept_id=&member_userid=`（下钻与可见域交集，域外空结果） |
| `/store-loss` | GET | 门店流失看板：当日新增/当日流失/累计流失/当日环比；仅可见门店（成员→部门树上溯 is_store=1 聚合） |
| `/member-rank` | GET | 成员排行：`?order_by=new_contact\|negative_feedback\|reply&start_date=&end_date=&page=&page_size=` |
| `/loss-detail` | GET | 客户流失明细分页（快照解除口径）：`?keyword=&member_userid=&loss_date_start=&loss_date_end=`；行级=解除前跟进成员 ∈ 可见域 |

## API（前缀 `/api/v1/wecom/sync`，W8 新增统计触发，`wecom:sync:trigger`）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/stats` | POST | 触发客户行为日统计同步：`?stat_date=YYYY-MM-DD`（留空=今日；历史日期=补拉覆盖，幂等）；落库后 finally 钩子自动评估预警；running 中 409 防重 |

## API（前缀 `/api/v1/wecom/alert-rules` + `/api/v1/wecom/alerts`，W8 新增）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/alert-rules` | POST/GET | 创建/列表预警规则（`wecom:alert:config` 仅 admin/ops_manager）；n_days 周期必填 stat_period_n（422） |
| `/alert-rules/{id}` | PUT/DELETE | 更新/逻辑删除规则（删除后历史记录按快照可读） |
| `/alert-rules/evaluate` | POST | 手动触发一轮评估（`?stat_date=` 可选历史口径）；同规则同周期去重 |
| `/alerts` | GET | 预警记录分页（`wecom:alert:read` 五角色）：`?status=&rule_id=&hit_date_start=&hit_date_end=` + unread 未读数；行级=通知对象含本人或配置权限全量 |
| `/alerts/{id}` | PUT | 标记已处理/重置未处理（`wecom:alert:config`；未处理=未读） |

## API（前缀 `/api/v1/wecom/transfers`，W9 新增，查看 `wecom:transfer:read` 五角色 / 执行 `wecom:transfer:exec` admin/ops_manager/store_leader）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/pending` | GET | 待分配池（本地口径）：离职成员（status=0）名下有效客户 + 其为群主的有效群；行级=离职成员 ∈ 可见成员 |
| `/customer` | POST | 离职分配：移交方须为离职成员；transfer 逐客户 errcode 如实透传（0/81051 成功），仅成功项本地即时转接；部分成功 200 + 逐项 results，全失败 502 |
| `/customer-active` | POST | 在职转接：移交方在职；本地前置校验「接替方已是客户联系人」（81054 约束），不满足项本地失败不出站 |
| `/group` | POST | 客户群转移（groupchat/transfer）：不在 failed_chat_list=成功；本地即时改写群主；本地校验非群主/不存在项不出站 |
| `/records` | GET | 转移记录分页：`?transfer_type=customer\|group&status=done\|failed\|pending&from_userid=`；行级=转移双方成员 ∈ 可见成员 |

## API（前缀 `/api/v1/wecom/contact-ways`，W9 新增，`wecom:contactway:config` 仅 admin/ops_manager）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 活码列表（本地表回显，含二维码链接与已删除项） |
| `/` | POST | 新增活码：add_contact_way 写回企微 → config_id 唯一落库 + 二维码回显；user 必填（422），归一约束失败 400 |
| `/{way_id}` | GET | 活码详情：get_contact_way 拉企微最新 config 合并回显（失败降级本地） |
| `/{way_id}` | PUT | 修改活码：update_contact_way 全量 config 写回 + 本地同步 |
| `/{way_id}` | DELETE | 删除活码：del_contact_way 写回（二维码即刻失效）+ 本地软删；重复删除 400 |

## API（前缀 `/api/v1/wecom/oper-log`，操作日志 + 操作预警，需 `wecom:operlog:read` / `wecom:alertcenter:*`）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/detail` | GET | 操作明细分页：`?start=&end=&oper_type=&userid=&keyword=&store_dept_id=&page=&page_size=`（门店筛选复用门店下钻机制） |
| `/alerts` | GET | 操作预警分页：`?status=&level=&month=YYYY-MM&store_dept_id=&page=&page_size=`；月份覆盖日期范围；门店筛选排除 R3 全公司哨兵 |
| `/alert-rules` | GET | 预警阈值只读展示（R2/R3 默认值 + env 覆盖） |
| `/alerts/{id}` | PATCH | 预警状态流转（pending→claimed/done/ignored，行级 scope 收敛） |
| `/store-options` | GET | 门店下拉选项（`wecom:operlog:read`） |
| `/types` | GET | 操作类型聚合（前端类型下拉数据源） |

## API（前缀 `/api/v1/auth/users`，W3 新增，仅 admin）| 接口 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 用户分页：`?page=1&page_size=10&role=viewer&keyword=张`（`role` 支持自定义角色编码；每项含 `data_scope` 有效配置档位、`data_scope_override` 账号级数据范围、`data_scope_effective` 实际生效档位） |
| `/role-options` | GET | 启用中的角色选项 `{items:[{code,name,data_scope}]}`（供角色筛选与弹窗下拉；`system:user:read` 即可调用） |
| `/` | POST | 创建用户：`{"username":"shop01","password":"...","role":"store_leader","data_scope_override":"ROLE","wecom_userid":"lisi","dept_scope":11,"remark":"..."}`（`role` 需库内存在且启用，否则 422 `角色不存在或已停用`） |
| `/{user_id}` | PUT | 更新（字段级提交）：`{"role":"...","data_scope_override":"ALL","status":1,"wecom_userid":null,"dept_scope":null,"remark":"..."}`（`data_scope_override` 未出现=不改，`null`=恢复 ROLE 继承角色档位；未出现=不改，null=清空） |
| `/{user_id}/reset-password` | POST | 重置密码：`{"new_password":"..."}`（成功后吊销该用户全部会话） |

## API（前缀 `/api/v1/auth/roles`，角色权限配置，仅 admin；`system:role:read` 查看 / `system:role:write` 写）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 角色列表 `{items: RoleItem[]}`：内置角色在前（按 seeding 顺序），自定义角色按 id 升序；每项含 `code/name/data_scope/perm_count/builtin/status/user_count/remark` |
| `/perms` | GET | 权限点目录 `{total, groups:[{group, perms:[{code,name}]}]}`（来源 `rbac.PERM_GROUPS`，前端矩阵唯一来源） |
| `/{code}` | GET | 角色详情 `RoleDetail`（RoleItem + `perms`）；404 `角色 xxx 不存在` |
| `/` | POST | 创建自定义角色：`{"code":"store_service","name":"门店客服","data_scope":"DEPT","perms":[...],"remark":"..."}`；409 `角色编码 xxx 已存在`（含已软删编码，不可复用） |
| `/{code}` | PUT | 更新（字段未出现=不改；`perms` 出现即整表替换，`[]`=清空）；400 admin 管理入口权限必须保留 / `admin 角色不可停用`；409 被引用角色不可停用 |
| `/{code}` | DELETE | 删除自定义角色（软删 + 物理删除其权限行）；400 `内置角色不可删除`；409 `该角色仍有 N 个账号引用，无法删除，请先调整这些账号的角色` |

`system_role` 表未建立（未执行迁移）时以上六个端点统一返回 503。

FastAPI 自带交互文档：<http://127.0.0.1:8000/docs>

## 安全设计（对齐《技术方案评估报告》§2.1.1 / §2.1.2）

- **KEK/DEK 信封加密**：每个 secret 独立随机 DEK，DEK 由 KEK（环境变量注入）包裹加密
- **密文 4 元组落库**：`ciphertext + enc_dek + key_version + nonce`（JSON 编码存 TEXT），GCM nonce 每次随机生成绝不复用
- **明文零残留**：secret 明文仅在请求处理瞬间存在于内存，不落日志、不落库、响应只给 `****尾4位`
- **审计强制**：保存/轮换/停用/连通性测试全部写 `wecom_config_audit`
- **轮换灰度**：新记录启用、旧记录 status=0 保留（config_name 加时间戳后缀避免唯一键冲突）
- **敏感字段列级加密 + 盲索引（W4）**：unionid 经信封体系每值独立 DEK 加密（随机密文，幂等重同步靠盲索引判等而非密文比对）；HMAC-SHA256 盲索引派生密钥与 KEK 其它用途域分隔（`scrm:blind-index:v1`），支持等值查询且拖库无法反推明文；明文仅存在于 admin reveal 链路（解密 + 审计 + 响应，全程不落日志）

## 项目结构

```
wecom-admin/
├── requirements.txt
├── run.py                  # 启动入口（uvicorn）
├── app/
│   ├── main.py              # FastAPI app + 静态页挂载 + 路由注册
│   ├── db.py                # SQLAlchemy engine/session（DATABASE_URL 可切 MySQL）
│   ├── models.py            # 配置/审计 + W1 部门/成员/关系/同步任务/日志 + W4 客户/跟进/标签 + W6 客户群/群成员 + W7 群发任务/回执/触达明细
│   ├── crypto.py            # KEK/DEK 信封加密（AES-256-GCM）+ W4 敏感字段加密/盲索引
│   ├── schemas.py           # Pydantic 请求/响应（secret/mobile/unionid 一律脱敏）
│   ├── rbac.py              # 权限点字典（ALL_PERMS / PERM_GROUPS 权限点目录 / ADMIN_LOCK_PERMS）+ 六角色默认映射（seeding 默认值与回退兜底）
│   ├── role_service.py     # 角色数据唯一读写入口：内置角色 seeding / bundle TTL 缓存 / 有效档位合成 / 可分配性校验
│   ├── data_scope.py        # 行级可见域计算 + SQL 层注入构造器（W3；DEPT/SUB 无部门归属按 SELF 兜底）
│   ├── routers/wecom_config.py   # 配置 API 路由
│   ├── routers/wecom_sync.py     # 同步/门店映射/部门/成员 API 路由（W4 客户/W5 标签/W6 群同步触发）
│   ├── routers/users.py          # 用户管理 API 路由（W3 + 账号级数据范围 /role-options）
│   ├── routers/roles.py          # 角色权限配置 API 路由（列表/权限点目录/详情/创建/更新/删除）
│   ├── routers/customers.py      # 客户列表/详情/打标签/备注 API 路由（W4/W5）
│   ├── routers/tags.py           # 企业标签库管理 API 路由（W5）
│   ├── routers/groups.py         # 客户群列表/详情 API 路由（W6）
│   ├── routers/msg_tasks.py      # 群发任务创建/列表/详情/回执/取消 API 路由（W7）
│   ├── routers/stats.py          # 统计查询五端点 API 路由（W8）
│   ├── routers/alerts.py         # 预警规则 CRUD/评估 + 记录列表/处理 API 路由（W8）
│   ├── routers/transfers.py      # 客户分配/在职转接/群转移 + 待分配池 + 记录 API 路由（W9）
│   └── sync/                # 同步引擎（模块边界按可拆 worker 进程设计）
│       ├── contacts.py      # 通讯录全量同步流程（§3.1）
│       ├── customers.py     # 客户全量同步流程（§3.2，W4）
│       ├── tags.py          # 企业标签库同步流程（§3.4，W5）
│       ├── groups.py        # 客户群全量同步流程（§3.3，W6）
│       ├── stats.py         # 客户行为日统计同步流程（§3.5，W8）
│       ├── msg_receipt.py   # 群发回执拉取 + 状态机推进（W7，M-04）
│       ├── msg_poller.py    # 群发回执后台轮询器（lifespan 常驻协程，W7）
│       ├── runner.py        # 触发器与后台执行壳（多任务类型 + 双 secret 分发 + W8 统计落库后预警评估 finally 钩子）
│       ├── retry.py         # 指数退避重试（§4.2）
│       └── scheduler.py     # APScheduler 定时注册点（挂载点；W8 每日 05:00 统计同步）
├── wecom_client/
│   ├── token.py             # 防腐层：gettoken、错误码分类、token 缓存/单飞（预留 Redis 接口形态）
│   ├── contacts.py          # 防腐层：通讯录 API（自建应用 token）
│   ├── externalcontact.py   # 防腐层：客户联系 API（客户联系 secret token，W4）
│   ├── corptag.py           # 防腐层：企业标签 API（继承客户联系客户端，W5）
│   ├── groupchat.py         # 防腐层：客户群 API（继承客户联系客户端，W6）
│   ├── groupmsg.py          # 防腐层：批量群发 API（继承客户联系客户端，W7）
│   ├── statistics.py        # 防腐层：客户行为统计 API（继承客户联系客户端，W8）
│   ├── transfer.py          # 防腐层：离职/在职继承 + 群转移 API（逐客户 errcode，W9）
│   ├── contactway.py        # 防腐层：渠道活码（联系我）四接口 API（W9）
│   └── rate_limit.py        # 防腐层：进程内频控（信号量 + 最小间隔，预留 Redis 令牌桶）
├── static/
│   ├── index.html           # 管理壳（一级图标栏 + 二级菜单 + 多 Tab 页签）
│   ├── config.html          # 旧配置页（保留直达，向后兼容）
│   ├── css/admin.css        # SCRM Admin Light 设计令牌与组件样式
│   └── js/admin.js + js/config-page.js
├── tests/
│   ├── test_wecom_config.py # 阶段一 QA（12 用例）
│   ├── test_wecom_sync.py   # W1 QA（mock 单测 + E2E，5 用例组）
│   ├── test_w1_qa.py        # W1 增量建表/旧数据回归 QA（9 用例）
│   ├── test_w2_auth.py      # W2 鉴权 QA（5 用例组）
│   ├── test_w3_scope.py     # W3 行级权限 QA（4 用例组）
│   ├── test_w4_customers.py # W4 客户同步/列表/加密/性能 QA（7 用例组）
│   ├── test_w5_tags.py      # W5 标签库/打标签/备注 QA（5 用例组，mock 企微 E2E）
│   ├── test_w6_groups.py    # W6 客户群同步/列表/行级/压测 QA（5 用例组，mock 企微 E2E）
│   └── test_w7_msg.py       # W7 群发创建/回执轮询/状态机/取消/行级 QA（6 用例组，轮询真实运行）
│   └── test_w8_stats.py     # W8 统计同步/五端点手工核算/行级/预警全链路 QA（17 用例组，mock 企微 E2E）
│   └── test_w9_transfers.py # W9 分配/转移逐客户 errcode/活码 CRUD/行级/审计 QA（30 用例，mock 企微 E2E）
└── data/scrm.db             # SQLite（自动创建，已 .gitignore）
```

## 性能优化记录

### 2026-11-24 同步页面 P0 优化

针对 `/系统管理/同步任务管理` 页面三套轮询 + 整表重建 + 后端重复计算的热路径问题，落地 5 项优化。详见 [docs/sync_perf_optimization_2026-11-24.md](docs/sync_perf_optimization_2026-11-24.md)。

| 改动 | 文件 | 收益 |
|---|---|---|
| 删 `GROUP BY` 全扫分片表（`running` 单 COUNT + 算术派生） | `app/routers/wecom_sync.py` | 进度接口 30ms → 3ms |
| `visible_task_creators` 加进程内 TTL 缓存 | `app/data_scope.py` | 2s 轮询下 SystemUser 查询降 ~97% |
| `customer_init` 用 `as_completed` 替代 `gather`，每片完成立即回写计数 | `app/sync/customer_init.py` | 客户计数实时可见 |
| 同步任务表行级 diff（`data-task-id` + 签名缓存） | `static/js/admin.js` | DOM 操作降 ~90% |
| 轮询加 `visibilityState` 判断 + Tab 切回立即拉一次 | `static/js/admin.js` | 后台零请求 |

### 2026-11-24 同步页面 P1 优化

紧接 P0，落地 3 项体验与请求量优化。详见 [docs/sync_perf_optimization_p1_2026-11-24.md](docs/sync_perf_optimization_p1_2026-11-24.md)。

| 改动 | 文件 | 收益 |
|---|---|---|
| 进度接口内联 shards 第一页（`?include_shards=1` 默认开） | `app/schemas.py` + `app/routers/wecom_sync.py` + `admin.js` | `loadInitProgress` 请求数 2 → 1 |
| 乐观 UI：触发同步立即插 running 占位行 | `static/js/admin.js` | 感知延迟归零 |
| 轮询指数退避（2→4→8→10s 封顶） | `static/js/admin.js` | 长任务停滞期请求量再降 ~80% |

未做项（下轮 P2）：SSE/WebSocket 替代轮询、任务心跳表、Redis 缓存替换进程内缓存。

### 2026-11-25 同步页面 P2 优化（SSE）

治本方案：用 SSE 替代轮询，running 任务进度变更主动推送。详见 [docs/sync_perf_optimization_p2_sse_2026-11-25.md](docs/sync_perf_optimization_p2_sse_2026-11-25.md)。

| 改动 | 文件 | 收益 |
|---|---|---|
| 新增 `/sync/stream` SSE 接口（StreamingResponse 原生实现，零新依赖） | `app/routers/wecom_sync.py` | running 任务进度变更主动推送 |
| 前端 `fetch + ReadableStream` SSE 客户端（可带 Authorization header） | `static/js/admin.js` | 替代 2s 轮询 |
| 失败重连 + 降级轮询（3 次失败回退 P1 路径） | `static/js/admin.js` | 老浏览器/反代截断自动兜底 |

设计要点：用 fetch 而非 EventSource（后者不支持 Authorization header）；后端每次迭代独立 Session；签名判变 + 心跳防代理 idle timeout；前端按页面/Tab 可见性管理 SSE 生命周期。

未做项（下轮 P3）：Redis pub/sub 替代 DB 轮询、任务心跳表、多 worker 会话亲和性。

## 同步容错：成员级失败隔离（2026-11-25 上线）

背景、线上实证与改动清单见 [docs/fix_member_skip_2026-11-25.md](docs/fix_member_skip_2026-11-25.md)。一句话：**一个成员出问题，不再拖垮整批 / 整片 / 整轮同步。**

- **防腐层**（`wecom_client/contacts.py` `decode_response_json`）：企微响应含非法 UTF-8 字节（实证为部分客户 `avatar` 字段夹带 GBK 残字节）时用 `U+FFFD` 替换后继续解析，只记 WARNING（路径 + 字节数，不记 query 不泄 token）；空响应 / HTML 仍报 `network_error`，不掩盖真实故障
- **离职成员判定**（`WeComApiError.member_gone`）：`errcode=60111`（UserID 不存在）或 errmsg 命中 `userid not found`
- **批量降级**（`app/sync/retry.py` `call_members_with_degrade`）：成员维度批量接口（≤100 人/批）整批失败 → 对半二分 → 定位到单成员则跳过；成功路径零额外调用
- **不掩盖的失败**：鉴权失败（`auth_error`）直接整任务失败；熔断——连续 `DEGRADE_MAX_CONSECUTIVE_SINGLE_FAIL`（默认 3）个「非离职」单成员失败即判定接口整体异常，整任务失败

| 场景 | 行为 | 任务状态 |
|---|---|---|
| 响应含非法 UTF-8 | 替换后正常解析，非 http(s) 头像置空 | 同正常 |
| 成员离职 / 不在应用可见范围（60111） | 跳过该成员，对象日志 `ok=True` 留痕「成员已离职或不在应用可见范围，跳过」，名下关系保留 | success（备注含「跳过离职/不可见成员 N」） |
| 单成员其它错误 | 二分定位后只跳过该成员（`ok=False` 留痕），同批其余成员正常 | success / partial（初始化：分片 done + `init_member_skip` 留痕） |
| 接口整体异常 / 鉴权失败 | 整任务失败 | failed |
| 事件消费：离职成员事件 | 一次调用即 `skipped` 终态，不再空耗 3 次重试 | — |
| 事件消费：非离职错误 | 回 pending 重试（不变） | — |

适用任务：客户全量（`customers.py`）、客户初始化（`customer_init.py`）、客户增量（`customer_delta.py`）、行为统计（`stats.py`）、客户群（`groups.py`，单群主失败只豁免该群主）、事件消费（`events.py`）。

回归：`python tests/test_member_skip.py`（19 项，内存 SQLite，独立脚本）。

## 后续演进

- 标签名已解析（未同步标签库时回退 id 展示）；标签名变更需重新触发标签库同步
- 阶段二同步引擎（worker 进程）将直接复用 `wecom_client`、`app/db.py`、`app/crypto.py`
- token 缓存/单飞当前为进程内存实现（`TokenStore`），接入 Redis 时替换为同接口实现即可

## 已知限制

- 客户同步依赖企微「客户联系」secret 及成员白名单授权，未配置/无授权时任务收尾为 success（remark 说明），不视为失败
- 客户群同步同依赖客户联系 secret 与白名单；群解散/成员退群按快照口径在下一次全量同步时软失效（无增量回调，回调事件属后续 W 包）
- 若部署环境无法出公网访问 `qyapi.weixin.qq.com`，「测试连通」与同步任务将返回 network_error 类友好错误（如实展示，不伪造成功）
- add_way/follow_state 的展示映射为常见取值兜底（未知码回退原始值），最终枚举联调后固化
- 群发频控为**本地估算预检**（按当月已创建任务的目标 JSON 计数，tag/all 圈选无法预检——目标集合由企微侧计算）；企微侧另有硬频控，超限时创建失败落库 errcode 可查
- 群发 tag_filter 结构 `[[tag_id,...],...]`（组内 OR、组间 AND）与回执状态码 0-4 语义为**联调固化口径**，企微真实返回以联调为准
- 企微无群发撤回接口：取消为本地语义（仅「待成员确认」状态可取消），成员已收到的提醒无法收回；创建 24h 后轮询停止，confirming 任务可手动刷新兜底
- 企微 get_user_behavior_data **批量不返回逐人明细**：客户流失明细页采用本地「跟进关系快照解除（status=0）」口径近似追溯（发现时间=解除被发现的同步时间），loss_type 无法区分删除/拉黑 → 统一「删除/拉黑」合并展示；逐人精确明细需单人单查异步任务（后续 W 包）
- 企微侧行为统计仅保留 **180 天**：本地 wecom_stat_daily 持久化是长期趋势的解决方案（趋势查询上限 180 天=本地有就查本地）；更早历史需在 180 天内补拉
- 预警通知本包仅站内（记录列表 + 未处理=未读）；企微消息/邮件渠道为接口位（NOTIFY_CHANNELS）待后续接入
- 统计数值口径：新增/删除拉黑为企微当日行为计数（含多客户重复计数），环比「昨 0 今>0」显示 null（前端展示「新增」）
- 待分配池为**本地口径**（wecom_member.status=0 快照对比发现，滞后于实际离职时点）；企微侧 get_unassigned_list 仅作防腐层对账能力，未纳入池计算
- 客户分配为高危写操作：逐客户结果以企微返回 errcode 为准（0/81051=成功），失败项原本地关系不变；转移结果不轮询 transfer_result（「受理中 pending」记录需人工刷新，接替等待/拒绝等状态码属后续增强）
- 在职转接本地前置校验「接替方已是客户联系人」（企微 81054 约束）以本地跟进关系快照为准，可能滞后于企微实际关系
- 渠道活码自动打标签为 auto_add_tag 透传（企微兼容扩展字段），未启用该能力的企微环境会静默忽略；活码扫码添加明细/渠道统计回流未实现（属后续增强）
- 会话存档拉取（`getchatdata`）直调 HTTP 返回 404 空体：企微要求自建应用通过会话存档 SDK 拉取，当前每 5 分钟的会话存档定时任务以「企微响应非 JSON」失败，需改造为 SDK 方式（待办）
- 初始化断点续跑后 `finished_shards` / `progress` 会把重跑的分片重复计数（如 38/38 分片显示 >100%），仅为展示口径问题，不影响分片状态与数据
