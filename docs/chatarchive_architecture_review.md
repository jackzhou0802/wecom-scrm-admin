# 企微 SCRM「会话存档」技术方案 v1.1 — 架构评审报告

- **评审对象**：`企微SCRM会话存档功能技术方案.md`（v1.1，设计稿）
- **评审人**：高见远（Architect）
- **评审方式**：架构评审（Architecture Review）+ 既有组件逐项行号级核验
- **评审日期**：2026-11-22

---

## 0. 结论

**REVISE（需修改，暂不可进入开发）**

方案整体方向正确——独立凭证体系、HTTP 直连、嵌入现有管理壳、复用加密/权限/同步骨架——这些大决策都是对的。但存在 **2 个 P0 阻断项**（解密协议规格不完整、关键词检索与盲索引机制根本矛盾）、**4 个 P1 高危项**（publickey_ver 缺失、媒体 5 天窗口冲突、同步引擎复用口径失真、行级权限 OR 条件需新增构造器）。在这些项在方案层面补齐前，不能签发进入 W11 开发。

综合评分：**3.1 / 5.0**（详见评分表）。

---

## 1. 评分表（8 维度）

| # | 维度 | 得分 | 一句话依据 |
|---|---|---|---|
| 1 | 复用引用真实性 | 3 / 5 | 主体组件真实存在、命名一致（✅），但 3 处失真：`v-hasPermi` 不存在、`TASK_SECRET_FIELD/_resolve_credentials` 无法承载独立 secret、`config-page.js` 无 Tab 机制 |
| 2 | 架构合理性 | 4 / 5 | 独立凭证 + HTTP 直连 + 嵌入管理壳方向正确，符合既有防腐层范式；但 HTTP 直连需自行实现 RSA/AES-CBC，安全细节（私钥内存生命周期、密钥对生成方）未展开 |
| 3 | 数据模型 | 3 / 5 | 五表结构对齐现有范式（wecom_ 前缀/审计字段/uk_/idx_/BigIntPK），但缺 `publickey_ver`、`receiver_id` 单列无法承载 `tolist` 数组、`content_hash` 语义错位 |
| 4 | 加密链路 | 1 / 5 | **最薄弱**：解密协议细节全缺（RSA padding/2048、AES-CBC/IV、base64 顺序、去填充），与本地 AES-GCM 混称"AES"，无 publickey_ver，无 RSA/AES-CBC 原语落点 |
| 5 | 权限设计 | 4 / 5 | 权限点命名与角色映射对齐现有 RBAC；但行级 OR 条件（sender OR receiver）现有 `apply_follow_member_scope` 不支持，§8.6「复用无增强」低估工作量 |
| 6 | 同步引擎 | 3 / 5 | 游标持久化/msgid 幂等/防重思路正确；但"单条失败仍推进游标"=永久丢消息、`recover_crashed_tasks` 未覆盖 chatarchive、凭证解析需新增分支、RateLimiter 非真令牌桶 |
| 7 | 前端嵌入 | 4 / 5 | MODULES/openTab/onPageShown/filterModulesByPerms 完全对齐，嵌入不新起一级图标正确；但 `v-hasPermi` 不存在、`config-page.js` 无 Tab、section 计数不一致 |
| 8 | 风险与待确认 | 3 / 5 | 已列 6 项待确认；但遗漏 publickey_ver 轮换、媒体 5 天窗口、外部用户同意机制、可信 IP 白名单（10009）、HTTP vs SDK 可用性（金融版门槛）、关键词检索加密约束 |

---

## 2. 复用引用核验对照表（引用项 → 现有代码 文件:行号 → 判定）

> 判定：✅ 真实存在且命名一致 ｜ ⚠️ 存在但语义/能力不匹配 ｜ ❌ 不存在

| 方案引用项 | 现有代码位置 | 判定 | 说明 |
|---|---|---|---|
| `EnvelopeCipher`（KEK/DEK 信封） | app/crypto.py:66 | ✅ | encrypt:78 / decrypt:101 与方案一致 |
| `encrypt_sensitive` | app/crypto.py:168 | ✅ | 每值独立 DEK 信封加密，方案 §4.3 复用正确 |
| `decrypt_sensitive` | app/crypto.py:178 | ✅ | 与 W4 明文查看链路一致 |
| `blind_index` | app/crypto.py:188 | ✅（但语义错位） | HMAC-SHA256 全值等值索引，**仅支持精确等值，不支持关键词/子串检索**（见 P0-2） |
| `safe_decrypt` / `DecryptError` | app/crypto.py:136 / 132 | ✅ | 解密失败统一异常 |
| 权限点命名 `wecom:<资源>:<动作>` | app/rbac.py:9 | ✅ | 与 `wecom:chatarchive:read` 等一致 |
| `viewSensitive` camelCase 命名 | app/rbac.py:43（`wecom:customer:viewSensitive`） | ✅ | 方案 §5.1 `viewSensitive` 命名一致 |
| 六角色 `ROLE_*` | app/rbac.py:90-95 | ✅ | admin/ops_manager/store_leader/ops_specialist/viewer/wecom_member 齐全 |
| 可见域 `DATA_SCOPES`（SELF/DEPT/SUB/ALL） | app/rbac.py:107-114 | ✅ | viewer/wecom_member=SELF，与方案 §5.2 口径一致 |
| `require_perm` | app/rbac.py:270 | ✅ | 依赖工厂，方案接口鉴权可复用 |
| `get_visible_scope` | app/data_scope.py:78 | ✅ | 可见域计算，方案 §5.3/§8.2 复用正确 |
| `apply_follow_member_scope` | app/data_scope.py:203 | ⚠️ | **仅支持单列 `member_col.in_(member_ids)`**，无法表达方案 §5.3 的「sender OR receiver」OR 条件，需新增构造器 |
| `SyncRunner` | app/sync/runner.py:84 | ⚠️ | 类存在，但 `_execute` 的凭证解析强耦合 `wecom_access_config`（见下） |
| `TASK_TYPES` | app/sync/runner.py:51 | ⚠️ | 现为 8 类，**无 chatarchive**；需新增 |
| `TASK_SECRET_FIELD` | app/sync/runner.py:68 | ❌（对 chatarchive 不成立） | 仅映射 `app_secret_enc`/`contact_secret_enc`，**没有会话存档 secret 字段**；独立 secret 在 `wecom_chat_archive_config`，凭证解析需另写分支/独立 runner |
| `_resolve_credentials`（凭证解析） | app/sync/runner.py:502 | ❌（对 chatarchive 不成立） | 只查 `WeComAccessConfig` 并解密 `app/contact` secret，无法读取 RSA 私钥 + 会话存档 secret |
| `register_sync_jobs` | app/sync/scheduler.py:44 | ✅ | 可新增 interval job（方案 §8.5） |
| `register_delta_job` | app/sync/scheduler.py:83 | ✅ | interval 任务注册范式，可作为 chatarchive 5 分钟 interval 参照 |
| `TokenStore` | wecom_client/token.py:125 | ✅ | `get_valid_token(config_id, scope, ...)`:138，key=`config_id:scope`，用独立 scope=`chatarchive` 即可隔离 |
| `token_store` 单例 | wecom_client/token.py:182 | ✅ | 进程级单例 |
| `RateLimiter` | wecom_client/rate_limit.py:15 | ⚠️ | 是「信号量 + 最小间隔」的进程内简化实现，**非 4000 次/分钟令牌桶**（见 P3-4） |
| `StatisticsClient`（防腐层范式） | wecom_client/statistics.py:41 | ✅ | 继承 ExternalContactClient，可作为 `msgaudit.py` 范式参照 |
| `get_user_behavior_data` 返回 `message_cnt` | wecom_client/statistics.py:16（注释）+ :48 | ✅ | 官方统计口径确实有 `message_cnt`，方案 §8.4「口径不同不合并」判断正确 |
| `wecom_member` / `wecom_customer` 主数据 | app/models.py:125 / 341 | ✅ | 存档员工/客户冗余外键可关联 |
| `wecom_stat_daily`（口径参照） | app/models.py:718 | ✅ | `uk_stat_date_member`（:729）与方案 §4.5 `uk_stat_member_date` 同构 |
| `wecom_sync_task` / `wecom_sync_log` | app/models.py:178 / 214 | ✅ | 可复用为任务账本 |
| `wecom_config_audit`（审计范式） | app/models.py:53 | ⚠️ | action 语义为 save/rotate/disable/test（:67-70），`secret_type` 为 contact/app/all；复用 `action=chatarchive_rotate` 可行但语义摩擦 |
| `system_auth_log`（明文查看审计） | app/models.py:307 | ✅ | action 含 `sensitive_view`（:325），方案 §5.3 明文审计可对齐 |
| `mask_unionid`（W4 脱敏口径） | app/schemas.py:454 | ✅ | 存在（方案 §8.3 引用正确；注意在 schemas.py 而非 customers.py） |
| `mask_secret`（secret 尾4位脱敏） | app/schemas.py（wecom_config.py:120 引用） | ✅ | 方案 §6.2「secret 脱敏 ****尾4位」可复用 |
| `MODULES`（前端壳配置） | static/js/admin.js:111 | ✅ | 数据驱动菜单，方案 §9.1 增量嵌入正确 |
| `openTab` | static/js/admin.js:173 | ✅ | 多 Tab 机制 |
| `filterModulesByPerms` | static/js/admin.js:142 | ✅ | 权限过滤，方案 §9.4「自动隐藏」正确 |
| `onPageShown` | static/js/admin.js:219 | ✅ | 页面切换钩子，方案 §9.4「新增分支」正确 |
| `v-hasPermi`（按钮级权限） | 全库 grep 无此串 | ❌ | **不存在**；现有前端用 `ME.perms.indexOf(...)` / `canMark()`(admin.js:299) / `canViewSensitive()` 模式 |
| `config-page.js`（表单/密码框/测试连通） | static/js/config-page.js（存在，无 Tab 机制） | ⚠️ | 单页扁平表单，**无「Tab」机制**；方案 §8.1/§9.3「新增 Tab「会话存档」」需先建 Tab 或独立页 |
| `recover_crashed_tasks`（崩溃恢复） | app/sync/customer_init.py:90 | ⚠️ | 存在，但**仅处理 customer_init / customer_delta**（:98-99, :123-128），未覆盖 chatarchive 残留 running |
| `/members` 接口（成员下拉数据源） | static/js/admin.js:267（`SYNC_API + "/members"`） | ✅ | 已有，方案 §8.2「直接读 wecom_member」成立 |
| 路由挂载 `app.include_router` | app/main.py:125-141 | ✅ | 新增 `routers/chatarchive.py` 照此挂载 |
| lifespan 调度挂载 | app/main.py:52-84 | ✅ | `register_sync_jobs`/`register_delta_job` 已在此调用，chatarchive interval 可同处挂载 |
| RSA / AES-CBC 解密原语 | app/crypto.py 全文件 | ❌ | **crypto.py 只有 AES-GCM 信封 + 盲索引，无 RSA、无 AES-CBC**；企微会话解密必须新增原语模块 |

---

## 3. 分级问题清单

### P0（阻断：不改不能进开发）

**P0-1　解密协议规格不完整，且与本地 AES-GCM 混称"AES"，无法据此正确实现**
- 位置：§2.2 / §7.1 / §10
- 问题：方案对核心解密只写了一句「RSA 私钥解密 encrypt_random_key → AES 解密 chat_msg」。企微官方协议（developer.work.weixin.qq.com/document/path/91774 及 FAQ path/91552）明确要求：
  - `encrypt_random_key` 需先 **base64 decode**，再用 **RSA-2048 + PKCS#1 v1.5 padding** 私钥解密（FAQ 原文："管理端填入 RSA2048 产生的公钥，后续使用 pkcs1 进行加密"）；
  - 解密得到的 random_key 再与 `encrypt_chat_msg` 一起做 **AES-256-CBC** 解密（IV 与去填充需与官方 SDK `DecryptData` 对齐，社区一致口径为 IV=key[:16]、PKCS7 去填充，须在技术验证中固化）；
  - `encrypt_chat_msg` 同样需 base64 decode。
- 证据：方案 §2.2 表仅列「拉取方式/核心接口/游标/频率/窗口/媒体拉取」，无任何解密算法细节；§10「消息正文 列级 AES 加密」指的是本地存储的 AES-GCM（crypto.py 用的是 AESGCM，crypto.py:86），与企微协议的 AES-CBC 是两回事，混称极易误导工程师用错原语。
- 修改建议：在方案中补一节「解密协议规格」，逐字写明 base64 顺序 → RSA-2048/PKCS#1 v1.5 → AES-256-CBC → IV 取值 → 去填充；并明确该 RSA/AES-CBC 原语**不是复用 crypto.py**，需新增 `app/crypto_archive.py`（或 `wecom_client/msgaudit_crypto.py`）。§13 #3 的「最小可行验证」应升级为**必须先行**，且把解密结果写入验收用例。

**P0-2　「关键词检索」能力与 `blind_index` 机制根本矛盾**
- 位置：§1.2（关键词检索）、§4.3（content_hash「等值/关键词检索用」）、§6.4（`keyword=` 参数）
- 问题：`blind_index`（crypto.py:188）是 `HMAC-SHA256(派生密钥, 整值)` 的**全值等值索引**，只能支持「整段内容精确相等」查询，**无法支持 substring/keyword 检索**。对加密后的 `content_enc` 做"关键词搜索"在数学上不可行：要么先解密再全表 LIKE（破坏列级加密初衷），要么做逐词 token 化盲索引（会泄露词出现频次/位置，且需中文分词）。方案把 `blind_index` 当作"关键词检索"的落地点，是机制性错误。
- 修改建议：三选一并在方案中明确决策：
  1. 降级：本期「关键词检索」改为「msgid / sender / receiver / msg_type / 时间」的结构化筛选，正文模糊搜索挪到 P2（配合敏感词/合规分析统一做）；
  2. 加索引：正文做**逐词 token 化 + 每词盲索引**（需引入中文分词，并接受词级泄露风险、在安全设计明示）；
  3. 明文检索：正文落库改明文 + 应用层 FTS（放弃列级加密，与 §10 冲突，不推荐）。
  —— 在未决策前，`keyword=` 参数与 `content_hash` 的"关键词检索"描述必须删除或改写。

### P1（高危：应在本期修改）

**P1-1　`publickey_ver`（公钥版本号）完全缺失，密钥轮换后历史消息无法解密**
- 位置：§2.1 / §4.1 / §4.3 / §8.1
- 问题：官方明确「每次上传公钥都会生成一个公钥版本号，每条消息都会指明使用的加密公钥版本号」（FAQ path/91552）。方案数据模型是**单 RSA 密钥对**（`wecom_chat_archive_config` 一行）+ `status` 轮换字段，但：① 消息表 `wecom_chat_archive_msg` 无 `publickey_ver` 列；② 配置表无「版本号 → 私钥」映射。一旦在企微后台重新上传公钥（轮换），旧公钥加密的消息（5 天窗口内）将因找不到对应私钥而**永久无法解密**。
- 修改建议：① `wecom_chat_archive_msg` 增加 `publickey_ver` 列；② `wecom_chat_archive_config` 支持**多版本私钥共存**（新密钥启用 + 旧私钥保留，按 publickey_ver 索引），轮换时旧私钥不得删除/覆盖；③ 同步引擎解密前按 `publickey_ver` 选私钥。

**P1-2　媒体「按需拉取」与 5 天窗口冲突，媒体内容会永久丢失**
- 位置：§2.2（媒体拉取）、§7.2（"媒体二次拉取…按需 getmedia 拉取，避免全量拉媒体爆量"）
- 问题：官方 FAQ 明确「媒体消息下载也有时间限制，只能拉取 5 天内的媒体消息内容」。方案决策是正文只存 `sdkfileid`、媒体"按需"（用户查看时才）拉取——但用户查看时早已超过 5 天窗口，媒体将**永久不可拉取**，`sdkfileid` 沦为死引用。
- 修改建议：媒体必须在**同步窗口内（5 天内）尽快拉取并加密落库**，不能"按需"。可做「同步时立即拉媒体 + 失败重试队列」，或至少「同步后 T+1 内批量拉媒体」的补偿任务；`wecom_chat_archive_msg.media_url` 应指向本地加密存储的媒体对象，而非"按需回显企微"。

**P1-3　同步引擎「复用 SyncRunner / TASK_SECRET_FIELD」口径失真**
- 位置：§8.5（"复用 wecom_sync_task/log + 新增 task_type=chatarchive"）、§7.1、团队核验项
- 问题：`SyncRunner._resolve_credentials`（runner.py:502）只读 `wecom_access_config` 并按 `TASK_SECRET_FIELD`（runner.py:68，仅 app/contact）解密 secret；会话存档 secret + RSA 私钥在独立表 `wecom_chat_archive_config`，二者完全不兼容。`trigger()`（runner.py:93）还会先 `task_type not in TASK_TYPES` 校验（runner.py:109）。因此「复用」需要：改 `TASK_TYPES`、新增 `_resolve_archive_credentials`（读独立表 + 解密 secret + 加载私钥）、在 `_execute` 增加 chatarchive 分发分支。
- 修改建议：在方案 §7/§8.5 明确「SyncRunner 需**增强**（新增 chatarchive 凭证分支），而非零改动复用」；或将 chatarchive 实现为**独立 runner**（`app/sync/chatarchive.py` 自带凭证解析，仅复用 `wecom_sync_task/log` 账本与 `RateLimiter`/`TokenStore`），推荐后者以降低对核心 runner 的侵入。

**P1-4　行级权限的「sender OR receiver」OR 条件，现有构造器不支持**
- 位置：§5.3、§8.6（数据域标为"复用，无增强"）
- 问题：`apply_follow_member_scope`（data_scope.py:203）只接受**单列** `member_col.in_(member_ids)`。会话消息可见性 =「sender_member_id ∈ 可见成员 **OR** receiver_member_id ∈ 可见成员」且「∩ 存档员工」，这是多列 OR + 与存档员工表 JOIN 的组合条件，现有构造器无法表达。§8.6 把 data_scope 标为"复用、无增强"低估了工作量。
- 修改建议：在 `app/data_scope.py` 新增 `apply_chat_archive_scope(stmt, scope, sender_col, receiver_col, archive_member_subq)` 专用构造器，统一注入，禁止业务路由自行拼条件（沿用 data_scope.py 头注释的"唯一注入点"纪律）；§8.6 相应把 data_scope 从"复用"改为"增强"。

### P2（中：应评估修改）

**P2-1　「单条解密失败仍推进游标」= 该消息永久丢失**
- 位置：§7.2（"失败不丢…游标仍推进（防卡死）"）
- 问题：游标推进后，5 天窗口内不会重拉该 seq，失败消息永久丢失，与"失败不丢"自相矛盾。
- 修改建议：解密失败的消息落入**死信表**（记录 seq/msgid/publickey_ver/失败原因），游标正常推进但死信可重放/人工干预；或失败即不推进游标（有卡死风险，需配重试上限）。至少要有死信可追溯。

**P2-2　`receiver_id` 单列无法承载 `tolist` 数组（群聊）**
- 位置：§4.3
- 问题：官方明确"群聊：from=发送方，tolist=群内其他成员 id（数组），roomid 非空"。方案 `receiver_id VARCHAR(64)` 单值无法表达群聊 tolist 数组；单聊 tolist 也理论上是数组（1 元素）。
- 修改建议：群聊消息以 `room_id` 为接收维度、不落 tolist 全量（或 `tolist` 存 JSON 数组列）；`receiver_id` 语义明确为"单聊接收方"（tolist[0]）；字段注释写清。

**P2-3　外部用户「同意存档」机制未纳入，数据覆盖有缺口**
- 位置：§1.2 / §2.2 / §12
- 问题：官方明确非本企业外部用户需**本人同意**才会存储（FAQ path/91552），且提供 `get_agree_info` / 同意情况查询。方案未提及同意状态，会导致"该客户明明有会话但拉不到"的困惑，也无法解释数据覆盖不全。
- 修改建议：本期至少接入同意状态查询/展示（员工侧 + 客户侧同意状态），在会话列表标注"未授权用户消息不可见"；§12 待确认补充此项。

**P2-4　`recover_crashed_tasks` 未覆盖 chatarchive 残留 running**
- 位置：§8.5（"复用 recover_crashed_tasks…避免 409 死锁"）
- 问题：`recover_crashed_tasks`（customer_init.py:90）仅处理 customer_init/customer_delta（:98-99, :123-128）。chatarchive 若复用 `wecom_sync_task`（status=running）崩溃残留，启动期不会置 failed，导致 `has_running_task("chatarchive")` 持续 True、409 死锁。
- 修改建议：扩展 `recover_crashed_tasks` 增加 chatarchive 分支，或 chatarchive 用独立状态表/启动期自行清理。

**P2-5　独立凭证审计表复用 `wecom_config_audit` 的语义摩擦**
- 位置：§8.1（"审计表加 action=chatarchive_rotate"）
- 问题：`wecom_config_audit` 的 `secret_type` 语义为 contact/app/all（models.py:70），`_write_audit` 硬编码在 wecom_config.py:53。chatarchive 是独立凭证，复用该表会让 secret_type 语义混乱、且需在 chatarchive 路由重写审计写入逻辑。
- 修改建议：要么扩展 `secret_type` 枚举加 `archive`，要么新建 `wecom_chat_archive_audit`（推荐，与独立凭证体系对称）。

### P3（低：可选改进）

**P3-1　`v-hasPermi` 引用不存在**
- 位置：§9.2（"按钮级权限，v-hasPermi 同款判断"）
- 证据：全库 grep 无 `v-hasPermi`；现有为原生 JS，按钮级权限用 `canMark()`（admin.js:299）/ `ME.perms.indexOf(...) >= 0`。
- 修改建议：改为「沿用 `canMark()` / `ME.perms.indexOf()` 模式」。

**P3-2　`config-page.js` 无 Tab 机制，「接入配置页新增 Tab「会话存档」」需先建 Tab**
- 位置：§8.1 / §9.3
- 证据：config-page.js 是单页扁平表单（loadConfig/saveConfig/testConnection/doRotate），无 Tab 组件。
- 修改建议：明确是「新建独立 section 页」还是「给 config-page.js 加 Tab 骨架」，避免落地时悬空。

**P3-3　「新增 4 个 section」计数不一致**
- 位置：§9.4
- 问题：四个子能力中「会话存档配置」是 config 页内 Tab（非 section），实际新增 section 为 3 个（archive-members / archive / archive-stat）。
- 修改建议：改为「新增 3 个 section + 1 个 config Tab」。

**P3-4　`RateLimiter` 非 4000 次/分钟令牌桶**
- 位置：§2.2 / §7.2（"复用 RateLimiter，getchatdata ≤4000 次/分钟"）
- 证据：rate_limit.py:15 是「asyncio 信号量 + 最小间隔」的进程内简化实现，非速率令牌桶（类 docstring 自述"令牌桶的进程内简化实现"）。
- 修改建议：5 分钟 interval + 单进程场景下 4000/min 几乎不会触顶，可接受；但方案应注明该近似，并在真实流量压测时评估是否引入真令牌桶/Redis。

---

## 4. 关键维度补充说明

### 4.1 架构合理性（维度 2 补充）
「独立凭证 + HTTP 直连 + 嵌入管理壳」方向正确：
- **独立凭证**：会话存档 secret 与 RSA 公私钥独立成表正确，与客户联系/自建应用 secret 隔离符合企微口径，也避免污染 `wecom_access_config` 主流程。
- **HTTP 直连 vs C SDK**：HTTP 直连（`/cgi-bin/msgaudit/getchatdata`、`getmedia`，POST，access_token 经 gettoken 用会话存档 secret 获取）确实存在，复用 `httpx + TokenStore` 可行；代价是要**自行实现 RSA/AES-CBC 解密**（SDK 的 `DecryptData` 会封装）。此取舍成立，但方案必须补齐解密规格（P0-1）。
- **可更优解提示**：若后续要敏感词/合规分析（P2），SDK 的批量/流式能力与官方解密封装可能更省事；但首期轻量场景 HTTP 直连是合理的，不必推翻。

### 4.2 加密链路（维度 4 补充）
- 本地存储加密链路（secret/私钥/正文走 `EnvelopeCipher`/`encrypt_sensitive`，盲索引走 `blind_index`）**复用正确**，与 W4 体系一致，无问题。
- 问题集中在**企微侧解密链路**（RSA/AES-CBC），见 P0-1、P1-1。两者必须严格区分，方案当前混用"AES"一词是主要误导源。

### 4.3 是否可进入开发判定
**不可进入开发。** 需先：
1. 补齐 P0-1 解密协议规格 + P0-2 关键词检索决策；
2. 数据模型补 `publickey_ver`（P1-1）、媒体落库策略改为窗口内拉取（P1-2）；
3. 明确同步引擎/行级权限的"增强"口径（P1-3、P1-4）。
完成上述修订并做最小可行验证（§13 #3）后，方可签发 W11 开发。

---

## 附：核验文件清单
- app/crypto.py、app/rbac.py、app/data_scope.py、app/sync/runner.py、app/sync/scheduler.py、app/sync/customer_init.py
- wecom_client/token.py、rate_limit.py、statistics.py、externalcontact.py、contacts.py
- app/models.py、app/main.py、app/schemas.py、app/routers/wecom_config.py
- static/js/admin.js、static/js/config-page.js
