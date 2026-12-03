# 企微 SCRM · 会话存档功能 后端开发任务分解清单（W11-T1 + T2）

> 依据：《企微SCRM会话存档功能技术方案 v1.2》（下称「方案」）+ 已跑通的 `scripts/verify_chatarchive_decrypt.py`（RSA-2048/PKCS#1 v1.5 + AES-256-CBC IV=key[:16] PKCS7）。
> 本清单面向工程师寇豆码直接实现，**只做任务分解与设计约定，不写实现代码**。
> 范围：**仅后端 T1+T2**（前端 section 页、客户详情子 Tab、媒体回显路由、明文查看审计属 T3/T4，不在本轮）。

---

## 0. 概述

| 项 | 结论 |
|---|---|
| 本轮目标 | ① 会话存档独立凭证 + RSA 多版本私钥配置落库；② `crypto_archive.py` 解密原语；③ 防腐层 `msgaudit.py`；④ 独立拉取引擎（游标持久化 + 按 `publickey_ver` 解密 + 死信 + 媒体窗口拉取 + 落库 + 统计聚合）；⑤ 5 分钟 interval 调度 + 崩溃恢复；⑥ 路由层（存档员工管理 / 配置 / 同步触发 / 会话查看统计） |
| 凭证体系 | 独立会话存档 secret + RSA 公私钥，与客户联系/自建应用 secret **严格隔离**（方案 §2.1 / §8.1），token scope 用独立 `chatarchive` |
| 加密边界 | `app/crypto.py`（EnvelopeCipher/encrypt_sensitive/blind_index）→ 本地落库列级加密；`app/crypto_archive.py`（RSA/AES-CBC）→ 企微协议解密。**两套原语严禁混用**（方案 §2.4） |
| 同步引擎 | **独立 runner `app/sync/chatarchive.py`**，不继承 `SyncRunner._execute`（方案 §8.5），仅复用 `wecom_sync_task/log` 账本 + `RateLimiter`/`TokenStore` + `_TaskTracker`/`_error_of`/`call_with_retry` |
| 新增依赖 | **无**。`cryptography==44.0.0`、`httpx`、`APScheduler` 已在 `requirements.txt` |

---

## 1. 文件清单（总览）

相对路径均以 `wecom-admin/` 为根。共 **11 个文件**：4 新建 + 7 修改。

| # | 文件 | 类型 | 一句话职责 |
|---|---|---|---|
| 1 | `app/crypto_archive.py` | 新建 | RSA-2048/PKCS#1 v1.5 + AES-256-CBC 解密原语 + RSA 密钥对生成，把 `verify_chatarchive_decrypt.py` 的解密逻辑落成正式模块（方案 §2.4） |
| 2 | `wecom_client/msgaudit.py` | 新建 | 「会话内容存档」防腐层：`getchatdata` / `getmedia`，独立 `scope=chatarchive` token（方案 §2.2 / §7） |
| 3 | `app/sync/chatarchive.py` | 新建 | 独立拉取引擎：游标持久化 + 按 `publickey_ver` 解密 + 死信 + 媒体窗口拉取 + 落库 + 统计聚合 + 崩溃恢复（方案 §7 / §8.5） |
| 4 | `app/routers/chatarchive.py` | 新建 | 路由：存档员工管理 / 配置 / 同步触发 / 会话查看统计（方案 §6） |
| 5 | `app/models.py` | 修改 | 新增 6 张表 ORM 模型（方案 §4） |
| 6 | `app/schemas.py` | 修改 | 新增 chatarchive 请求/响应 Pydantic 模型（方案 §6，实现必需，team-lead 清单遗漏项） |
| 7 | `app/rbac.py` | 修改 | 新增 3 个权限点常量 + 角色映射（方案 §5.1 / §5.2） |
| 8 | `app/data_scope.py` | 修改 | 新增 `apply_chat_archive_scope` 专用构造器（方案 §5.3） |
| 9 | `app/sync/scheduler.py` | 修改 | 新增 chatarchive interval job（5 分钟）（方案 §7.1） |
| 10 | `app/main.py` | 修改 | `include_router` + lifespan 挂载 chatarchive job + 崩溃恢复（方案 §8.5） |
| 11 | `app/sync/customer_init.py` | 修改 | `recover_crashed_tasks` 增加 `chatarchive` 分支（方案 §8.5；未覆盖则重启残留 running 会永久 409 死锁） |

> 说明：`app/sync/runner.py` **不改**（方案 §8.5 已定独立 runner）。`requirements.txt` 不改（无新依赖）。

---

## 2. 逐文件实现要点

### 2.1 `app/crypto_archive.py`（新建，方案 §2.4）

**职责**：企微「会话内容」协议解密原语，独立于 `app/crypto.py`。逻辑与 `scripts/verify_chatarchive_decrypt.py` 完全一致，仅把它落成可 import 的正式模块。

关键内容：

| 项 | 约定 |
|---|---|
| 模块常量 | `RSA_KEY_SIZE=2048`、`AES_KEY_SIZE=32`、`AES_BLOCK_SIZE=16`、`PUBLIC_KEY_EXPONENT=65537`（与 verify 脚本一致，集中声明，禁止散落魔法值） |
| `generate_rsa_keypair() -> tuple[str, str]` | 返回 `(public_key_pem, private_key_pem)`（PKCS#8 无加密 PEM），供配置接口「服务端生成密钥对」使用 |
| `decrypt_random_key(encrypt_random_key_b64: str, private_key_pem: str) -> bytes` | ① base64 decode → ② RSA 私钥 PKCS#1 v1.5 解密 → 校验长度 32 字节 → 返回 `random_key` |
| `decrypt_chat_msg(encrypt_chat_msg_b64: str, random_key: bytes) -> str` | ① base64 decode → ② AES-256-CBC（IV=random_key[:16]）→ ③ PKCS7 去填充 → 返回 UTF-8 明文 JSON 字符串 |
| `load_private_key(private_key_pem: str)` | `serialization.load_pem_private_key` 封装（password=None） |
| `decrypt_chatdata_item(item: dict, private_key_pem: str) -> dict` | 逐条解密：`random_key = decrypt_random_key(...)` → `plaintext = decrypt_chat_msg(...)` → 回填 `item["plaintext"]`（保留原始 seq/msgid/publickey_ver 字段，便于追溯） |
| 异常口径 | 解密失败抛 `ValueError`（RSA 密文损坏/密钥不匹配/长度异常/填充错误），由调用方（同步引擎）捕获写死信，**异常消息不得含任何密文/明文内容** |

**安全红线**：私钥明文仅在本模块解密瞬间存在于内存；本模块**不得** import `app.crypto` 的 `EnvelopeCipher/encrypt_sensitive` 做协议解密（两套原语严格分离）；不写日志、不写响应。

---

### 2.2 `wecom_client/msgaudit.py`（新建，方案 §2.2 / §7）

**职责**：「会话内容存档」防腐层，封装 `POST /cgi-bin/msgaudit/getchatdata` 与 `POST /cgi-bin/msgaudit/getmedia`。

**形态决策**：实现为**独立 Client（与 `ContactsClient`/`ExternalContactClient` 同构）**，而非字面继承 `ExternalContactClient`。原因：会话存档 secret 是**独立凭证**，token scope 必须独立为 `chatarchive`，继承 contact 系会复用 `CONTACT_TOKEN_SCOPE`，造成凭证串用（方案 §2.1/§2.4「不可混用」）。复用的是**机制**（token 缓存/单飞/40014-42001 失效重放/频控/脱敏），不是 contact 的 scope。

关键内容：

| 项 | 约定 |
|---|---|
| 常量 | `MSGAUDIT_GET_CHATDATA_PATH = "/cgi-bin/msgaudit/getchatdata"`、`MSGAUDIT_GET_MEDIA_PATH = "/cgi-bin/msgaudit/getmedia"`、`CHATARCHIVE_TOKEN_SCOPE = "chatarchive"`、`CHATDATA_PAGE_LIMIT = 1000`（官方 ≤1000） |
| `class MsgAuditClient` | 构造参数 `(config_id, corp_id, archive_secret, *, http_client=None, store=None, rate_limiter=None)`，可注入便于单测 mock |
| `_get_token()` | `store.get_valid_token(config_id, "chatarchive", corp_id, archive_secret)`（复用 `wecom_client.token.TokenStore` 单例，key=`{config_id}:chatarchive`） |
| `_request(method, path, params, json_body)` / `_do_send(...)` | 照抄 `ExternalContactClient` 的 GET/POST 双通道 + 40014/42001 失效重放 + `RateLimiter` + 网络异常归类 `network_error`（仅 scope 换 `chatarchive`） |
| `async getchatdata(seq: int, limit: int = 500) -> dict` | `POST`，body `{"seq": seq, "limit": limit}`；返回归一 `{"errcode", "chatdata": [...], "next_seq": int}`（`next_seq` 取响应 `next_seq`，缺省回退最大 seq） |
| `async getmedia(sdkfileid: str) -> bytes` | `POST`，body `{"sdkfileid": sdkfileid}`；返回媒体原始字节（失败抛 `WeComApiError`）。**媒体字节仅内存，落库前加密** |

> `limit` 建议默认 500（方案 §7.1「500~1000」），env 可调 `SCRM_CHATARCHIVE_PAGE_LIMIT`。

---

### 2.3 `app/sync/chatarchive.py`（新建，方案 §7 / §8.5）

**职责**：独立拉取引擎 + 凭证解析 + 崩溃恢复。不继承 `SyncRunner._execute`，自带 trigger/状态机/重试。

关键内容：

| 项 | 约定 |
|---|---|
| 常量 | `CHATARCHIVE_TASK_TYPE = "chatarchive"`；`CHATARCHIVE_RATE_CONCURRENCY`（默认 3，env `SCRM_CHATARCHIVE_RATE_CONCURRENCY`）、`CHATARCHIVE_RATE_INTERVAL`（默认 0.1，env `SCRM_CHATARCHIVE_RATE_INTERVAL`） |
| `class ChatArchiveRunner`（模块级单例 `chatarchive_runner`） | 仿 `SyncRunner`：`trigger(operator, trigger_type) -> int`（建 `wecom_sync_task(task_type="chatarchive", status="running")` 后经 `asyncio.create_task`/无循环时 `asyncio.run` 拉起 `_execute`）、`has_running() -> bool`（DB 为准，防重） |
| `_resolve_credentials(db) -> (config, secret, private_keys_by_ver)` | 读 `wecom_chat_archive_config`：取 `status=1` 行解密 `archive_secret_enc` 得 secret；取**全部未删行**（status 1/0）解密 `rsa_private_key_enc` 建 `{publickey_ver: private_key_pem}` 索引（多版本私钥共存，方案 §4.1） |
| `run_chatarchive(db, client, task_id) -> str` | 主流程（见下方流程），返回任务终态 `success/partial/failed` |
| 游标读写 | `wecom_chat_archive_cursor` 单行；**页级提交**：每页消息 upsert 与 `seq=next_seq` 同一次 commit，崩溃续拉不丢页（方案 §7.2） |
| 单条失败 | 解密/解析失败 → 写 `wecom_chat_archive_deadletter`（fail_reason 枚举见 §2.4），**游标仍推进**（防毒消息卡死），任务 `partial` |
| 严重失败 | `getchatdata` 抛 `WeComApiError`（token 失效/auth_error/频控重试后仍失败）→ **不推进游标**，任务 `failed`（方案 §7.2） |
| 统计聚合 | `finally` 钩子调用 `_aggregate_stat_daily(db, date.today())`（覆盖式 upsert，幂等，方案 §7.1「触发当日统计聚合」） |
| `recover_chatarchive_crashed(db) -> int` | 启动期把 `wecom_sync_task` 中 `task_type="chatarchive" AND status="running"` 的残留置 `failed`（方案 §8.5；与 `customer_init.recover_crashed_tasks` 二选一挂载，见 §7 待明确） |

**`run_chatarchive` 主流程（对齐方案 §7.1）**：

```
① resolve credentials（无启用配置 → 任务 failed）
② seq = 读 wecom_chat_archive_cursor.seq（无则 0）
③ loop: getchatdata(seq, limit) [call_with_retry]
    - errcode≠0 / 异常 → 不推进游标，任务 failed/partial 并 break
    - chatdata 为空 → break
    ④ 逐条 decrypt_chatdata_item（按 publickey_ver 选 private_key；缺私钥 → 死信 private_key_missing）
    ⑤ 解析 plaintext JSON（msgid/action/from/tolist/roomid/msgtime(毫秒)/msgtype/content）
    ⑥ 判定 sender_type / 冗余 sender_member_id / receiver_member_id / sender_customer_id / receiver_customer_id（§4.3）
    ⑦ 按 msgid upsert wecom_chat_archive_msg（content_enc=encrypt_sensitive(明文JSON), content_hash=blind_index(msgid 或正文?)）
    ⑧ 媒体类型(image/voice/video/file) → getmedia 窗口内拉取 → 加密落本地 → media_url
        （失败写死信 media_fetch_failed，不阻塞主游标）
    ⑨ 单条失败写死信、游标仍推进
    ⑩ 每页末：commit 消息 + 更新 cursor.seq = next_seq + last_pull_time
⑪ finally: _aggregate_stat_daily(db, today)
```

**消息解析要点**（务必对齐企微明文 JSON 结构）：

| 字段 | 来源 | 说明 |
|---|---|---|
| `msgid` | `plaintext.msgid` | 去重键 |
| `action` | `plaintext.action` | send / recall / switch（§4.3） |
| `sender_userid` | `plaintext.from` | 发送者 |
| `receiver_type` | 有 `plaintext.roomid` → `group`，否则 `single` | §4.3 |
| `receiver_id` | 单聊 `tolist[0]`；群聊置空/占位 | §4.3 P2-2 语义 |
| `room_id` | `plaintext.roomid`（group） | |
| `tolist` | 群聊 `plaintext.tolist` JSON；单聊不落 | §4.3 |
| `msg_time` | `plaintext.msgtime` 毫秒时间戳 → datetime | |
| `msg_type` | `plaintext.msgtype` | §2.3 |
| `sdkfileid` | `plaintext.content.sdkfileid`（image/voice/video/file） | |
| 正文 `content_enc` | `encrypt_sensitive(json.dumps(plaintext.content, ensure_ascii=False))` | 整段 content JSON 列级加密（§4.3） |

**sender/receiver 冗余外键解析**（方案 §8.3）：`sender_userid` 命中 `wecom_member.wecom_userid` → `sender_type=1`、冗余 `sender_member_id`；否则按外部联系人（`external_userid` 前缀 `wm`/`wo` 或命中 `wecom_customer.external_userid`）→ `sender_type=2`、冗余 `sender_customer_id`。receiver 同理。

---

### 2.4 `app/routers/chatarchive.py`（新建，方案 §6）

**职责**：4 组路由，全路由走 `require_perm` + `get_visible_scope`/`apply_chat_archive_scope`。

| 前缀 | 权限点 | 端点（方案 §6） |
|---|---|---|
| `/api/v1/wecom/chatarchive/members` | `wecom:chatarchive:config` | GET `/` 列表（keyword/status/page）、POST `/` 添加（校验 `wecom_member` 存在）、PUT `/` 批量添加/启停、DELETE `/{id}` 软删 |
| `/api/v1/wecom/chatarchive/config` | `wecom:chatarchive:config` | GET `/` 当前配置（多版本私钥列表，secret/私钥脱敏 `****尾4位`）、POST `/` 保存（新公钥 → 新 `publickey_ver` 行 status=1，旧行 status=0）、POST `/test-connection`（getchatdata seq=0 limit=1 试拉）、POST `/generate-keypair`（调 `crypto_archive.generate_rsa_keypair`，私钥加密落库不返回明文） |
| `/api/v1/wecom/chatarchive/sync` | `wecom:chatarchive:config` | POST `/` 触发（后台执行，running 409）、GET `/tasks` 分页、GET `/tasks/{id}` 详情（进度/游标） |
| `/api/v1/wecom/chatarchive` | `wecom:chatarchive:read` | GET `/conversations`（结构化筛选，**无 keyword 正文搜索**）、GET `/conversations/{key}/messages`（正文默认脱敏）、GET `/customers/{customer_id}/messages`（客户详情子 Tab，复用 `wecom:customer:read` 进入 + 内部校验 `wecom:chatarchive:read`）、POST `/messages/{msgid}/reveal`（仅 admin + 写审计，**本轮可不实现，留 T3**）、GET `/media/{sdkfileid}`（**T3**）、GET `/stats/overview`、`/stats/trend`、`/stats/member-rank` |

**行级注入**：会话列表/消息/统计查询一律 `stmt = apply_chat_archive_scope(stmt, scope, WeComChatArchiveMsg.sender_member_id, WeComChatArchiveMsg.receiver_member_id, archive_subq)`；**不可见消息/会话 404 防探测**（口径同 W6/W7）。业务路由**禁止自行拼行级条件**（唯一注入点纪律，方案 §5.3）。

**脱敏口径**：正文默认返回「已加密」占位 + `content_hash`；`reveal` 才 `decrypt_sensitive(content_enc)`（仅 admin，写 `system_auth_log` action=`sensitive_view`，本轮留 T3）。响应/日志不得出现任何明文正文/secret/私钥。

---

### 2.5 `app/models.py`（修改，方案 §4）

在文件末尾新增 6 个模型，命名/审计字段/`BigIntPK` 严格对齐现有规范（`id` 用 `BigIntPK`，审计字段 `creator/create_time/updater/update_time/deleted`，索引 `uk_`/`idx_` 前缀，字段带 `comment`）。

> **索引命名注意（SQLite 全局命名空间）**：现有代码为避免 SQLite 索引名全局冲突，一律用带表前缀的索引名（如 `idx_cf_*`/`idx_gc_*`）。本 6 表建议统一用 `idx_ca_*`/`uk_ca_*` 前缀，**不要**照搬方案 §4 里的裸名 `uk_member`/`uk_msgid`（会与 `uk_wecom_userid` 等风格不一致且易撞名）。下列字段按方案，索引名按「建议名」列。

**① `WeComChatArchiveConfig`**（`wecom_chat_archive_config`，§4.1）
- 字段：`id`、`config_name`(String64, nn)、`publickey_ver`(Int, nn)、`archive_secret_enc`(Text, nn)、`rsa_public_key`(Text, nn)、`rsa_private_key_enc`(Text, nn)、`status`(Int, default 1, 1启用/0保留)、`remark`(String255) + 审计字段
- 索引：`uk_ca_config_name_ver`(config_name+publickey_ver 唯一)、`idx_ca_cfg_status`(status)

**② `WeComChatArchiveMember`**（`wecom_chat_archive_member`，§4.2）
- 字段：`id`、`member_id`(BigInt, nn)、`wecom_userid`(String64, nn)、`scope`(String16, default "all", all/customer/internal)、`status`(Int, default 1)、`remark`(String255) + 审计字段
- 索引：`uk_ca_member`(member_id 唯一)、`idx_ca_member_userid`(wecom_userid)

**③ `WeComChatArchiveMsg`**（`wecom_chat_archive_msg`，§4.3）
- 字段：`id`、`msgid`(String64, nn)、`publickey_ver`(Int, nn)、`action`(String16, nn)、`msg_type`(String16, nn)、`msg_time`(DateTime, nn)、`sender_userid`(String64, nn)、`sender_type`(Int, default 1, 1内部/2外部)、`sender_member_id`(BigInt, null)、`sender_customer_id`(BigInt, null)、`receiver_type`(String16, nn, single/group)、`receiver_id`(String64, nn)、`receiver_member_id`(BigInt, null)、`receiver_customer_id`(BigInt, null)、`room_id`(String64, null)、`tolist`(Text, null)、`content_enc`(Text, null)、`content_hash`(String64, null)、`sdkfileid`(String256, null)、`media_url`(String512, null)、`status`(Int, default 1)、`sync_time`(DateTime, null) + 审计字段
- 索引：`uk_ca_msgid`(msgid)、`idx_ca_sender_member_time`(sender_member_id+msg_time)、`idx_ca_receiver_member_time`(receiver_member_id+msg_time)、`idx_ca_sender_customer_time`(sender_customer_id+msg_time)、`idx_ca_receiver_customer_time`(receiver_customer_id+msg_time)、`idx_ca_room_time`(room_id+msg_time)、`idx_ca_msg_type_time`(msg_type+msg_time)

**④ `WeComChatArchiveCursor`**（`wecom_chat_archive_cursor`，§4.4）
- 字段：`id`、`seq`(BigInt, default 0)、`last_pull_time`(DateTime, null)、`remark`(String255) + 审计字段（单行游标，如需分片可加 `shard_key`）

**⑤ `WeComChatArchiveStatDaily`**（`wecom_chat_archive_stat_daily`，§4.5）
- 字段：`id`、`stat_date`(Date, nn)、`member_userid`(String64, nn)、`store_dept_id`(BigInt, null)、`msg_total`(Int, default 0)、`chat_total`(Int, default 0)、`text_cnt`/`image_cnt`/`voice_cnt`/`video_cnt`/`file_cnt`/`link_cnt`(Int, default 0) + 审计字段
- 索引：`uk_ca_stat_member_date`(member_userid+stat_date 唯一)、`idx_ca_stat_store_date`(store_dept_id+stat_date)

**⑥ `WeComChatArchiveDeadletter`**（`wecom_chat_archive_deadletter`，§4.6）
- 字段：`id`、`seq`(BigInt, nn)、`msgid`(String64, null)、`publickey_ver`(Int, null)、`fail_reason`(String255, nn)、`retry_cnt`(Int, default 0)、`resolved`(Int, default 0, 0未处理/1已重放/2人工忽略)、`raw_payload`(Text, null, 脱敏不入日志) + 审计字段
- 索引：`idx_ca_dl_seq`(seq)、`idx_ca_dl_resolved`(resolved+create_time)

**`fail_reason` 枚举（共享约定）**：`private_key_missing` / `decrypt_failed` / `parse_failed` / `media_fetch_failed`。

---

### 2.6 `app/schemas.py`（修改，方案 §6）

新增 chatarchive 的 Pydantic 请求/响应模型（对齐现有 `model_config = ConfigDict(from_attributes=True)` 与 `total/page/page_size/items` 分页范式）：

- 存档员工：`ChatArchiveMemberItem` / `ChatArchiveMemberListResponse` / `ChatArchiveMemberAddRequest`（`wecom_userid/scope/remark`）/ `ChatArchiveMemberBatchRequest`（`items: [wecom_userid/scope/status]`）
- 配置：`ChatArchiveConfigItem`（secret/私钥用 `mask_secret` 脱敏 `****尾4位`）/ `ChatArchiveConfigResponse`（多版本列表）/ `ChatArchiveConfigSaveRequest`（corpid + archive_secret + rsa_public_key + rsa_private_key，可选）/ `ChatArchiveKeypairResponse`（仅返回公钥）/ `ChatArchiveTestConnectionResponse`
- 同步：复用 `SyncTriggerResponse` 思路，新增 `ChatArchiveSyncTriggerResponse`（task_id/task_type/status/message）
- 会话/统计：`ChatArchiveConversationItem/ListResponse`、`ChatArchiveMessageItem/ListResponse`（正文默认 `content_masked` 占位）、`ChatArchiveStatOverviewResponse` / `ChatArchiveStatTrendResponse` / `ChatArchiveMemberRankResponse`

> `schemas.py` 只需**新增模型**，不改既有类型；复用 `mask_secret` 函数。

---

### 2.7 `app/rbac.py`（修改，方案 §5.1 / §5.2）

新增 3 个权限点常量（`wecom:<资源>:<动作>` 命名规范）：

```python
PERM_CHATARCHIVE_READ = "wecom:chatarchive:read"             # 会话列表/消息/统计查看
PERM_CHATARCHIVE_VIEW_SENSITIVE = "wecom:chatarchive:viewSensitive"  # 正文明文（仅 admin）
PERM_CHATARCHIVE_CONFIG = "wecom:chatarchive:config"         # 存档员工管理+配置+触发同步
```

- 三常量**全部加入** `ALL_PERMS`（admin 经 `ROLE_ADMIN: ALL_PERMS` 自动获得三权限）。
- `ROLE_OPS_MANAGER`：加 `READ` + `CONFIG`（不加 viewSensitive）。
- `ROLE_STORE_LEADER` / `ROLE_OPS_SPECIALIST` / `ROLE_VIEWER`：各加 `READ`。
- `ROLE_WECOM_MEMBER`：**不加**（会话存档一线成员无权限，方案 §5.2）。

---

### 2.8 `app/data_scope.py`（修改，方案 §5.3）

新增专用构造器（唯一注入点纪律不变）：

```python
def apply_chat_archive_scope(stmt, scope: VisibleScope,
                             sender_member_col, receiver_member_col,
                             archive_member_subq):
    """会话消息行级： (sender_member OR receiver_member) ∈ (可见成员 ∩ 存档员工)。
    - scope.member_ids is None（ALL）→ 仅限存档员工集合
    - 否则 → 存档员工 ∩ 可见成员 集合
    返回注入后的 stmt。"""
```

实现要点：
- `archive_member_subq` 为 `select(WeComChatArchiveMember.member_id).where(status==1)`；当 `scope.member_ids is not None` 时再 `.where(member_id.in_(scope.member_ids or {-1}))`。
- 最终注入 `stmt.where(or_(sender_member_col.in_(archive_subq), receiver_member_col.in_(archive_subq)))`。
- **群聊行级说明**：群聊 `receiver_member_id` 为 NULL，行级按 `sender_member_id` 归属（发送者维度）；群「接收成员」维度（tolist 含存档员工）本期不展开为 SQL 条件（tolist 为 JSON，方案 §4.3 P2-2 已标注留 P2）。
- 文件头 docstring 补一句「chatarchive 专用构造器」，保持「本模块是唯一注入点」注释口径。

---

### 2.9 `app/sync/scheduler.py`（修改，方案 §7.1）

新增 `register_chatarchive_job(scheduler, interval_minutes=None)`：

- `CHATARCHIVE_JOB_ID = "sync_chatarchive"`；`CHATARCHIVE_INTERVAL_MINUTES = int(os.getenv("SCRM_CHATARCHIVE_INTERVAL_MINUTES", "5"))`。
- job 函数：`if chatarchive_runner.has_running(): logger.warning 跳过` 否则 `chatarchive_runner.trigger(trigger_type="cron", operator="system")`；`MutexError`/已有 running 只记 warning 不反噬调度器。
- `scheduler.add_job(..., trigger="interval", minutes=..., id=..., replace_existing=True)`；幂等先 `remove_job`。

---

### 2.10 `app/main.py`（修改，方案 §8.5）

三处改动：
1. `from app.routers import chatarchive` 加入 import 列表；`app.include_router(chatarchive.router)`。
2. `_lifespan` 内：`from app.sync.scheduler import register_chatarchive_job` + `register_chatarchive_job(scheduler)`（在 `register_delta_job` 之后）。
3. 启动期崩溃恢复：调用 chatarchive 的恢复入口（见 §7 待明确，二选一：扩展现有 `recover_crashed_tasks` 或独立 `recover_chatarchive_crashed`），包在 `try/except` 内不阻塞启动。

---

### 2.11 `app/sync/customer_init.py`（修改，方案 §8.5）

`recover_crashed_tasks(db)` 增加 chatarchive 分支：把 `WeComSyncTask` 中 `task_type=="chatarchive" AND status=="running"` 的行置 `failed` + `end_time=now` + `remark="进程崩溃恢复（…）"`，返回计数。**（与 2.10-③ 的独立 `recover_chatarchive_crashed` 二选一，见 §7。）**

---

## 3. 数据模型与关键类（classDiagram）

```mermaid
classDiagram
    class WeComChatArchiveConfig {
        +int id
        +str config_name
        +int publickey_ver
        +str archive_secret_enc
        +str rsa_public_key
        +str rsa_private_key_enc
        +int status
    }
    class WeComChatArchiveMember {
        +int id
        +int member_id
        +str wecom_userid
        +str scope
        +int status
    }
    class WeComChatArchiveMsg {
        +int id
        +str msgid
        +int publickey_ver
        +str action
        +str msg_type
        +datetime msg_time
        +str sender_userid
        +int sender_type
        +int sender_member_id
        +int sender_customer_id
        +str receiver_type
        +str receiver_id
        +int receiver_member_id
        +int receiver_customer_id
        +str room_id
        +str tolist
        +str content_enc
        +str content_hash
        +str sdkfileid
        +str media_url
    }
    class WeComChatArchiveCursor {
        +int id
        +int seq
        +datetime last_pull_time
    }
    class WeComChatArchiveStatDaily {
        +int id
        +date stat_date
        +str member_userid
        +int store_dept_id
        +int msg_total
        +int chat_total
        +int text_cnt
        +int image_cnt
        +int voice_cnt
        +int video_cnt
        +int file_cnt
        +int link_cnt
    }
    class WeComChatArchiveDeadletter {
        +int id
        +int seq
        +str msgid
        +int publickey_ver
        +str fail_reason
        +int retry_cnt
        +int resolved
        +str raw_payload
    }
    class MsgAuditClient {
        -int _config_id
        -str _corp_id
        -str _archive_secret
        +async getchatdata(seq, limit) dict
        +async getmedia(sdkfileid) bytes
        -async _request(method, path, params, json_body) dict
        -async _get_token() str
    }
    class crypto_archive {
        +generate_rsa_keypair() tuple
        +decrypt_random_key(b64, pem) bytes
        +decrypt_chat_msg(b64, key) str
        +decrypt_chatdata_item(item, pem) dict
    }
    class ChatArchiveRunner {
        +trigger(operator, trigger_type) int
        +has_running() bool
        -_resolve_credentials(db) tuple
        +run_chatarchive(db, client, task_id) str
    }
    WeComChatArchiveConfig ..> crypto_archive : 私钥 PEM 解密后按 publickey_ver 索引
    ChatArchiveRunner ..> MsgAuditClient : 构建 client(scope=chatarchive)
    ChatArchiveRunner ..> WeComChatArchiveConfig : 读配置/私钥
    ChatArchiveRunner ..> WeComChatArchiveCursor : seq 游标读写
    ChatArchiveRunner ..> WeComChatArchiveMsg : upsert
    ChatArchiveRunner ..> WeComChatArchiveDeadletter : 单条失败落死信
    ChatArchiveRunner ..> WeComChatArchiveStatDaily : finally 聚合
```

---

## 4. 关键调用流程（sequenceDiagram）

```mermaid
sequenceDiagram
    autonumber
    participant S as Scheduler/main(interval 5min)
    participant R as ChatArchiveRunner
    participant DB as SessionLocal
    participant C as MsgAuditClient
    participant WX as 企微会话内容专区
    participant CR as crypto_archive

    S->>R: trigger(cron/system)
    R->>DB: 建 wecom_sync_task(task_type=chatarchive, running)
    R->>DB: _resolve_credentials(wecom_chat_archive_config)
    DB-->>R: secret(明文) + {publickey_ver: private_key_pem}
    R->>C: MsgAuditClient(config_id, corp_id, secret, rate_limiter)
    R->>DB: 读 cursor.seq（无则 0）
    loop getchatdata 分页（≤1000）
        C->>WX: POST getchatdata(seq, limit)
        WX-->>C: {chatdata:[{seq,msgid,publickey_ver,encrypt_random_key,encrypt_chat_msg}], next_seq}
        C-->>R: 归一 chatdata + next_seq
        loop 逐条消息
            R->>CR: decrypt_chatdata_item(item, private_keys_by_ver[publickey_ver])
            alt 解密/解析失败
                R->>DB: 写 wecom_chat_archive_deadletter(fail_reason)
            else 成功
                R->>R: 解析 sender/receiver/tolist/msgtype/msgtime
                R->>R: 解析 sender_member_id/customer_id 冗余外键
                R->>DB: upsert wecom_chat_archive_msg(content_enc=encrypt_sensitive)
                opt 媒体类型 image/voice/video/file
                    C->>WX: POST getmedia(sdkfileid)
                    R->>R: 加密落本地媒体对象 → media_url
                end
            end
        end
        R->>DB: 页级 commit：消息 + cursor.seq=next_seq
    end
    R->>DB: finally 聚合 wecom_chat_archive_stat_daily(今日)
    R->>DB: 任务终态 success/partial/failed
```

---

## 5. 依赖关系与实现顺序

依赖链（自底向上）：

```
T01 基础层（models / rbac / crypto_archive / schemas）
        ↓
T02 防腐层 + 行级权限 + 崩溃恢复（msgaudit / data_scope / customer_init）
        ↓
T03 同步引擎 + 调度 + 主程序挂载（chatarchive.py / scheduler.py / main.py）
        ↓
T04 路由层（routers/chatarchive.py）
```

- **crypto_archive.py** 只依赖 `cryptography`，可与 models 并行写，但放 T01 便于一次性固化。
- **msgaudit.py** 只依赖既有 `wecom_client`（token/rate_limit/contacts），不依赖 T01 新模型。
- **data_scope.py** 依赖 T01 的 `WeComChatArchiveMember` 模型。
- **chatarchive.py**（引擎）依赖 T01 模型 + crypto_archive + T02 msgaudit/`_TaskTracker`/`_resolve_store_dept`。
- **routers/chatarchive.py** 依赖 T01 schema + rbac + T02 data_scope + T03 引擎。

---

## 6. 任务分解（Task List，按依赖排序）

### T01 数据层基础（模型 + 权限 + 解密原语 + schema）
- **文件**：`app/models.py`、`app/rbac.py`、`app/crypto_archive.py`、`app/schemas.py`
- **依赖**：无
- **优先级**：P0
- **要点**：见 §2.5 / §2.7 / §2.1 / §2.6。完成后可 `init_tables()` 验证 6 表 + 索引建出，`decrypt_chatdata_item` 用 verify 脚本同款 mock 自测 PASS。

### T02 防腐层 + 行级权限构造器 + 崩溃恢复
- **文件**：`wecom_client/msgaudit.py`、`app/data_scope.py`、`app/sync/customer_init.py`
- **依赖**：T01（data_scope 依赖 models；msgaudit 无硬依赖但同批推进）
- **优先级**：P0
- **要点**：见 §2.2 / §2.8 / §2.11。`apply_chat_archive_scope` 单测覆盖 ALL/SELF/DEPT/SUB + 存档员工交集。

### T03 独立拉取引擎 + 定时调度 + 主程序挂载
- **文件**：`app/sync/chatarchive.py`、`app/sync/scheduler.py`、`app/main.py`
- **依赖**：T01 + T02
- **优先级**：P0
- **要点**：见 §2.3 / §2.9 / §2.10。用 mock `MsgAuditClient` 跑通「拉取→解密→落库→游标推进→统计聚合→崩溃恢复」，重点验证：页级游标、死信不卡链、多版本私钥选钥、幂等去重。

### T04 路由层（存档员工 / 配置 / 同步触发 / 会话查看统计）
- **文件**：`app/routers/chatarchive.py`（+ 如需补 T3 阶段遗漏的 schema 字段则回填 `app/schemas.py`）
- **依赖**：T01 + T02 + T03
- **优先级**：P1
- **要点**：见 §2.4。逐组接口对齐 §6，权限点/行级注入/脱敏/404 防探测全覆盖；`/messages/{msgid}/reveal` 与 `/media/{sdkfileid}` 回显留 T3。

> **粒度说明**：T04 为单文件任务（本代码库「一路由一个文件」的路由约定），其余任务均满足「≥3 文件」。T04 是最后集成单元，价值与体量均完整，故未强行拆分。

---

## 7. 共享知识（跨文件约定）

1. **中文注释规范**：模块 docstring 引用方案章节（如「§7.1」）；关键决策写 why；类/函数中文 docstring；禁止魔法值散落（常量集中声明）。
2. **命名规范**：企微业务表 `wecom_chat_archive_*` 前缀；索引 `uk_ca_*`/`idx_ca_*` 前缀（SQLite 索引名全局命名空间，避撞名）；权限点 `wecom:chatarchive:<动作>`；模块私有函数 `_` 前缀。
3. **crypto 原语边界（红线）**：`app/crypto.py` 的 `EnvelopeCipher`/`encrypt_sensitive`/`decrypt_sensitive`/`blind_index` 只用于**本地落库**（secret/私钥/正文列级 AES-GCM 加密 + HMAC 盲索引）；`app/crypto_archive.py` 的 RSA-2048/PKCS#1 v1.5 + AES-256-CBC 只用于**企微协议解密**。二者严格分离，禁止互相 import 原语。KEK 体系复用同一 `SCRM_KEK`（方案 §8.1）。
4. **权限点常量**：`wecom:chatarchive:read`（五角色）/ `wecom:chatarchive:viewSensitive`（仅 admin）/ `wecom:chatarchive:config`（admin+ops_manager），见 §2.7。
5. **任务状态机**：`wecom_sync_task.status ∈ running/success/partial/failed`；`task_type="chatarchive"`；进度沿用 `total/success/fail` + `_TaskTracker`。
6. **凭证解析方式**：chatarchive 凭证**独立读 `wecom_chat_archive_config`**（不是 `wecom_access_config`）；启用行解密 `archive_secret_enc` 得 secret，全部未删行按 `publickey_ver` 解密私钥建索引；token scope 恒为 `"chatarchive"`（`TokenStore` key=`{config_id}:chatarchive`）。
7. **死信 fail_reason 枚举**：`private_key_missing` / `decrypt_failed` / `parse_failed` / `media_fetch_failed`（§2.5）。
8. **游标与幂等**：`msgid` 唯一键 upsert；游标**页级提交**（消息 + `cursor.seq` 同事务）；单条失败游标仍推进，严重接口错误不推进游标。
9. **媒体存储**：媒体字节加密后落本地目录（默认 `data/media/`，env `SCRM_MEDIA_DIR` 可配），文件名用 `sdkfileid` 的 `blind_index` + 扩展名（文件名不含明文 sdkfileid），`media_url` 存相对路径；媒体回显走鉴权接口（T3），不落静态目录明文。
10. **日志安全**：secret/私钥/正文明文/token 绝不落日志；错误信息统一 `sanitize_errmsg`；httpx/httpcore 日志已在 main.py 降为 WARNING（沿用）。
11. **防探测**：不可见消息/会话/任务统一 404（与不存在逐字节一致）；行级条件只在 `data_scope.py` 注入。
12. **统计口径**：`wecom_chat_archive_stat_daily` 与会话存档实拉消息独立，**不与 `wecom_stat_daily`（企微官方 message_cnt）合并**（方案 §8.4）；门店解析复用 `app/sync/stats.py` 的 `_load_dept_index`/`_resolve_store_dept`。

---

## 8. 待明确事项（请 team-lead / 产品确认）

| # | 事项 | 影响 | 建议 |
|---|---|---|---|
| 1 | 崩溃恢复挂载方式 | §8.5 说「扩展 `recover_crashed_tasks`」，但独立 runner 更干净的做法是 `chatarchive.py` 自带 `recover_chatarchive_crashed` + `main.py` 调用 | 建议后者（独立，不侵入 customer_init）；本清单 §2.11 与 §2.3 二选一 |
| 2 | 媒体加密存储落地位置/容量 | 媒体体量大，本轮只做「窗口内拉取+加密落库」，补偿任务与回显路由留 T3 | 建议 `data/media/` 目录 + `SCRM_MEDIA_DIR` env，容量/清理策略需运维确认 |
| 3 | 群聊「接收成员」行级维度 | tolist 为 JSON，群聊行级仅按发送者 `sender_member_id` 归属；存档员工是「群接收者而非发送者」的群消息暂不可见 | 本期接受，P2 做 `wecom_chat_archive_msg_member` 关联表规范化 |
| 4 | `getchatdata` 返回结构 | 官方 `next_seq`/`chatdata` 字段名需联调固化（verify 脚本按 `seq/msgid/publickey_ver/encrypt_random_key/encrypt_chat_msg` 假设） | 真联调后固化为常量/验收用例 |
| 5 | 正文盲索引 `content_hash` 取值 | 方案 §4.3 写「正文盲索引，仅精确等值去重校验」；对正文做 `blind_index(content)` 与按 `msgid` 去重是两回事 | 建议 `content_hash = blind_index(msgid)`（去重校验）+ 正文模糊搜索明确 P2，避免歧义 |
| 6 | `receiver_id` 群聊占位 | 方案 §4.3 群聊 `receiver_id` 为空/占位，需统一占位值 | 建议空串 `""`（规避 SQLite NULL 陷阱，口径同 W8 dimension_key） |
| 7 | 会话列表聚合 key 定义 | §6.4 `/conversations` 按「sender+receiver 聚合」，单聊 vs 群聊 key 生成规则未定 | 建议单聊 `key=min(sender,receiver):max(...)`，群聊 `key=room_id`，需产品/前端确认展示语义 |
| 8 | 外部用户「同意存档」提示 | §1.2/§12 未授权客户消息拉不到属正常，需前端提示 | 后端预留 `agree_info` 位，本轮不实现查询接口 |

---

## 9. 任务依赖图

```mermaid
graph TD
    T01[T01 数据层基础<br/>models/rbac/crypto_archive/schemas]
    T02[T02 防腐层+行级权限+崩溃恢复<br/>msgaudit/data_scope/customer_init]
    T03[T03 同步引擎+调度+挂载<br/>chatarchive.py/scheduler/main]
    T04[T04 路由层<br/>routers/chatarchive.py]
    T01 --> T02
    T01 --> T03
    T02 --> T03
    T03 --> T04
    T02 --> T04
```
