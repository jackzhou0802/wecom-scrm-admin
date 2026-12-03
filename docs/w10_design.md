# W10 架构设计：60 万客户规模化 + MySQL 迁移 + 初始化/增量同步体系

> 依据：W10 需求确认单（team-lead 提供）+ 既有代码实读（app/db.py、app/models.py、app/sync/runner.py、app/sync/customers.py、app/sync/scheduler.py、wecom_client/externalcontact.py、tests/test_w4_customers.py）。
> 原则：最小变更；不动已定稿口径（权限矩阵 / 防探测 / 审计 / 软删 status=0 / 加密盲索引）；既有 18 测试套件在 MySQL 下必须全绿。

---

## 一、实现方案

### 1.0 现状结论（设计依据，已实读确认）

| 事实 | 对设计的影响 |
|---|---|
| 数据层为**同步 SQLAlchemy 2.0**（`app/db.py` `create_engine` + `SessionLocal`，async 路由内直接用同步 Session） | MySQL 驱动选 **PyMySQL（同步）**，不引入 aiomysql/asyncmy，避免全路由改造 |
| `DATABASE_URL` 环境变量已在 db.py 预留（README 配置表已写 MySQL 示例） | 连接串切换有既有入口，配置页围绕它做「落库 + 生效策略」 |
| `BigIntPK = BigInteger().with_variant(Integer, "sqlite")` | 主键双库兼容已解决，MySQL 下自动 BIGINT |
| `app/` 全局无 dialect 特有 SQL（无 on_conflict / INSERT OR / pragma，仅注释提及） | 切 MySQL 无需改业务 SQL；`_ensure_added_columns/_ensure_added_indexes` 的 ALTER/CREATE INDEX 语法双库兼容 |
| 唯一键均为「先查后插」upsert，非 INSERT ON DUPLICATE | 幂等口径天然跨库 |
| `runner.py` 任务壳：TASK_TYPES 分发 + has_running_task 409 防重 + cron/手动双路径 | 初始化/增量直接扩展 TASK_TYPES，复用壳 |
| `ExternalContactClient.batch_get_by_user` 已实现（≤100 成员 + cursor 分页 + 频控 + 40014 重放） | 初始化引擎直接调用，无需新增防腐层接口 |
| `wecom_sync_task` 状态机 running→success/partial/failed + `wecom_sync_log` 对象级日志 | 初始化沿用做任务总账，分片账新增专用表 |
| 测试为「env 注入 DATABASE_URL 后再 import app」的自包含脚本（非 pytest fixture） | 测试库切换 = env 注入 `mysql+pymysql://...qa 库 DSN`，默认仍 sqlite |
| `scheduler.py` 只是注册点，APScheduler 尚未在 main.py 挂载（line 122 注释） | T3 需挂载 AsyncIOScheduler + 引入 apscheduler 依赖 |

### 1.1 MySQL 迁移（连接层改造）

**驱动选型：`PyMySQL`（同步，纯 Python）**

- 现有代码全链路同步 SQLAlchemy（路由内同步 Session），换 asyncmy/aiomysql 需要把 55 条路由 + 全部 sync 引擎改为 async engine —— 违反最小变更，收益（IO 并发）对「读多写少的管理台 + 后台批写同步」不显著。
- PyMySQL 与 SQLAlchemy 2.0 完全兼容（`mysql+pymysql://`），SQLAlchemy 官方一等公民。
- 60 万规模瓶颈在**写库批量效率与 API 频控**，不在连接驱动；写路径用分批 commit + executemany 已足够。

**db.py 改造点（`app/db.py`）：**

1. engine 参数按 dialect 区分：
   - SQLite：维持现状（`check_same_thread=False`）。
   - MySQL：`pool_size=10, max_overflow=20, pool_pre_ping=True, pool_recycle=3600`（对冲 MySQL 8 `wait_timeout` 默认 8h 与网络抖动），connect_args `{"charset": "utf8mb4"}`。
2. **连接串生效优先级**（启动时一次确定，不做进程内热切换 v1）：
   1. `DATABASE_URL` 环境变量（显式注入，测试/CI 走这里）；
   2. `system_db_config` 表中 `status=1` 的启用配置拼装（凭据用 KEK/DEK 解密）；
   3. 兜底：默认本地 SQLite `data/scrm.db`（本地开发开箱即用，保持现有行为）。
   - 顺序说明：env 显式 > 表配置，保证测试/CI 不被历史表配置绑架；表配置缺失时 SQLite 兜底避免启动失败。
3. **热切换策略**：v1 = 「测试连接成功 → 保存启用 → 提示需重启生效」（旧 engine 上可能挂着运行中同步任务/群发轮询器，进程内 dispose+rebuild 有半状态风险，不做）。`db.py` 保留 `build_engine_from_config(cfg) -> Engine` 纯函数，供配置页测试连接端点与未来热切换共用；`POST .../activate` 返回 `{"effective_after_restart": true}`。
4. 新增表配置的密码字段复用既有信封加密（`app/crypto.py EnvelopeCipher`），密文 4 元组 JSON 落 TEXT，库内零明文，响应只给 `****`（端口/host 非敏感可回显）。

**建库要求（写进配置页提示与迁移脚本头部注释）：**

```sql
CREATE DATABASE IF NOT EXISTS scrm DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
```

- 库级 utf8mb4，表继承库默认，无需逐表改 DDL（`Base.metadata.create_all` 原样可用）。
- 索引长度复核：最长唯一键 `uk_userid_external (wecom_userid 64 + external_userid 64)` = 512 字节 × utf8mb4，InnoDB 上限 3072 字节，安全；`system_session`/`wecom_customer` 等单列 String(64) 同理安全；TEXT 列（tag_ids/unionid_enc/raw_body）均无索引，不受影响。
- DateTime 全库为无时区本地时间（既有口径），MySQL DATETIME 直译，无需改造。

### 1.2 SQLite → MySQL 一次性搬迁脚本（`scripts/migrate_sqlite_to_mysql.py`）

**策略：以 `Base.metadata` 为单一事实来源，双 engine + 拓扑序流式复制，不做手工表清单**（表清单会随版本漂移，metadata 自动含 W1~W9 全部 26+ 张表）。

流程：

1. **前置**：目标 MySQL 建库（utf8mb4）；源 SQLite 只读打开；命令行参数 `--sqlite-url` / `--mysql-url` / `--batch-size 2000` / `--dry-run`。
2. **建表**：`Base.metadata.create_all(mysql_engine)`（含全部索引）。
3. **拓扑排序**：用 `Base.metadata.sorted_tables`（SQLAlchemy 按外键依赖排序）确定复制顺序。
4. **逐表复制**：sqlite3 连接 `SELECT * FROM t ORDER BY rowid` 流式游标 → 按 metadata 列名对齐 → executemany 分批 INSERT（每批 commit）。注意：
   - SQLite `INTEGER` 主键值原样写入 MySQL BIGINT，自增序列迁移后执行 `ALTER TABLE t AUTO_INCREMENT = max(id)+1`；
   - unionid 密文/盲索引/HMAC 均为字节级复制，不重算（KEK 不变前提下密文可直接沿用）；
   - JSON TEXT 列原样复制；
   - 迁移期间要求服务停写（脚本启动时检测源库是否被进程占用可提示，不强制）。
5. **校验口径**（`--verify` 阶段，逐表）：
   - 行数一致：源 count == 目标 count；
   - 关键表抽样等值：随机抽 1000 行按主键回查，逐列比对（TEXT 列字节级）；
   - 唯一约束无损：对 `wecom_customer_follow(uk_userid_external)`、`wecom_customer(uk_external_userid)`、`wecom_group_member` 等唯一键执行 GROUP BY count 复核无冲突；
   - 校验失败即报错退出非零，绝不静默。

### 1.3 初始化任务（batch/get_by_user 规模化改造）

**目标**：60 万联系关系，从「逐客户 get（60 万次调用）」降为「约 6000+ 次 batch 调用」，一次跑完，支持断点续跑。

**调用预算（频控适配）**：白名单成员 ≤100/批分片 → 每片 1 次 batch/get_by_user 入口 + cursor 分页（每页 ≤100 客户）。60 万客户 ≈ 6000+ 次分页调用；复用既有 `RateLimiter`（`CONTACTS_MAX_CONCURRENCY=5`、`min_interval=0.1`），初始化任务单独用更低并发（并发 2~3 + 间隔 0.1s，`SCRM_INIT_RATE_*` 环境变量可调），纯 API 耗时 ≈ 15~30 分钟量级，瓶颈落在写库 → **每 shard 落库一次 commit**，写路径复用重构出的共享 upsert（见 1.3.2）。

#### 1.3.1 状态模型（断点续跑）

新增两张表（详 DDL 见 §三）：

- `wecom_customer_init_task`（主任务）：status `pending → running → paused/completed/failed/canceled`；`total_shards / finished_shards / failed_shards` + 客户/关系级统计（insert/update/skip/解除数）+ `progress` 冗余百分比（进度查询免聚合）。总账仍写一条 `wecom_sync_task`（task_type=`customer_init`）保持「同步任务管理页」统一入口与轮询习惯。
- `wecom_customer_init_shard`（分片）：一行 = 一个 ≤100 成员批次。`member_userids`（JSON）、`shard_index`、status `pending/running/done/failed`、`attempt`、`error_code/error_msg`、起止时间。

**断点续跑语义**：

- 每个 shard 独立事务边界：shard 内 batch 拉取 + upsert 一次 commit；shard 失败标 failed（记 errcode），**不回滚其它 shard，不整装重来**。
- 失败 shard 自动重试 `SCRM_INIT_SHARD_RETRY`（默认 2）次（指数退避复用 `app/sync/retry.py` 口径），超限后 shard 终态 failed。
- 全部 shard 有终态后任务收尾：failed_shards==0 → completed；>0 → failed（remark 标注可恢复）；支持 `POST /customer-init/{id}/resume` 将 failed/paused 任务重新拉起，只重跑非 done shard。
- 进程崩溃恢复：启动时/手动 resume 时将残留 status=running 的 shard 置回 pending（running 状态只存在于持有者进程内存 + DB 快照，重启后视为未执行）。

#### 1.3.2 共享 upsert 重构（最小变更关键）

`app/sync/customers.py` 中的 ④⑤⑥ 段（客户主表 upsert + 跟进关系 upsert + 快照解除 + 主表软失效）抽取为 `app/sync/customer_common.py`：

```python
def upsert_contact_details(db, tracker, entries, now) -> dict          # batch 详情 → 主表/关系表
def release_stale_follows(db, tracker, whitelist_or_pairs, now) -> set # 解除 + 软失效
def refresh_customer_tags(db, customer_ids, now) -> None               # 标签聚合刷新
```

- 原 `run_customers_sync` 改为调用共享函数，**行为逐行不变**（W4 套件全绿是硬验收）；
- 初始化引擎（T2）与增量引擎（T3）复用同一套 upsert/解除口径，保证 unionid 加密盲索引、占位成员、软删 status 语义三处一致。

#### 1.3.3 初始化引擎（`app/sync/customer_init.py`）

```
① 白名单 get_follow_user_list（失败 → 任务 failed）
② 成员分片：≤100/片 → 建 shard 行（pending）
③ 逐 shard：batch/get_by_user(≤100 成员) cursor 分页 → entries
④ 共享 upsert_contact_details 落库（shard 级事务）
⑤ shard 终态更新 + 主任务计数推进 + 每片 commit（进度可实时轮询）
⑥ 全 shard 终态 → 主任务 + wecom_sync_task 收尾（completed/failed/partial）
```

- 初始化不做全量快照解除判定（首次全量无「上次快照」语义；存量已有数据的库走 resume/重跑时，shard 内 upsert 幂等 skip）。
- 进度查询端点：`GET /api/v1/wecom/sync/customer-init/{id}`（主任务 + 分片汇总：done/running/pending/failed 计数、进度百分比、ETA 估算=剩余 shard × 平均单片耗时）、`GET .../customer-init/{id}/shards?page=`（失败分片排障）。前端在「同步任务管理」新增初始化任务卡片 + 进度条（3s 轮询）。

### 1.4 定时增量（list diff 引擎，`app/sync/customer_delta.py`）

**口径**：官方无增量拉取接口 → 定时兜底 = 按成员轻量 list + 本地快照 diff，仅对差异调 batch/get_by_user。

```
① 白名单（复用）
② 逐成员 externalcontact/list（cursor 分页，轻量：仅 external_userid 数组）
   - 单成员失败 → 记对象级日志，该成员名下【不做解除判定】（失败豁免，防误删，沿用 W4/W6 口径）
③ diff（对照本地 status=1 有效关系）：
   - 新增对（remote 有、本地无有效行）      → 收集
   - 解除对（本地有效、remote 缺失）        → status=0 软删（沿用快照解除口径）
   - 无变化                                → skip（不写库，不刷 sync_time，避免 60 万行全表重写）
④ 新增对涉及的成员按 ≤100 分片 → batch/get_by_user → 共享 upsert（detail 拉取失败仅标日志不阻塞解除）
⑤ 解除对中「全部关系解除的客户」→ 主表软失效（复用 release_stale_follows 口径）
```

- diff 实现：批量读本地有效关系 `(wecom_userid, external_userid)` 进集合（60 万行一次查询按 id 分页流式加载），与本次 remote 集合差集，内存开销可控。
- **与初始化互斥**：`runner.has_running_task("customer_delta")` 之外，增加跨类型互斥——customer_delta 与 customer_init 任一 running 时另一方触发一律 409（DB 为准，`has_running_task` 泛化为 `has_running_any("customer_init", "customer_delta")`）；事件消费（1.5）与 delta 之间不做硬互斥（事件为点状更新，天然幂等），但同一 `(uid,euid)` upsert 幂等兜底。
- **调度**：`scheduler.py` SYNC_JOBS 新增 `sync_customer_delta`，默认每 30 分钟（`SCRM_CUSTOMER_DELTA_INTERVAL_MINUTES` 可配）；T3 同时把 AsyncIOScheduler 在 `main.py` lifespan 挂载（引入 `apscheduler` 依赖），并把既有 W8 stats 05:00 cron 一并挂上（顺手补齐挂载点，行为不变）。调度路径复用 runner（trigger_type="cron"），running 中跳过既有口径。
- 手动触发：`POST /api/v1/wecom/sync/customer-delta`（409 同口径）。

### 1.5 事件增量（change_external_contact）

**双形态接入，统一收敛到 `wecom_event` 落表，消费侧与形态无关**（架构解耦关键）：

```
[回调 URL 形态]  企微公网 → POST /api/v1/wecom/callback/external-contact → 解密验签 → 落 wecom_event → 回 "success"
[长连接形态]     run_event_worker.py 独立进程（websocket 长连接 SDK）→ 收到事件 → 落 wecom_event（复用同一写入函数）
                                                    ↓
                 消费器（app/sync/events.py，runner 分发 task_type="event_consume"）
                 pending 事件 → 按 change_type 分派 → 详情拉取/本地软删 → 落库 → processed/failed
```

- **形态切换**：`wecom_event_source_config`（并入 DB 配置页或独立回调配置段）：`mode = callback_url | long_connection`；回调形态需要 Token + EncodingAESKey + CorpId 三元组（存 `wecom_access_config` 扩展列，密文落库）。长连接模式免公网 URL。
- **回调接收端**（`app/routers/wecom_callback.py` + `wecom_client/callback_crypto.py`）：
  - `GET` 验证 URL：解密 echostr 原样回显（标准企微回调验证协议）；
  - `POST` 接收：AES 解密 xml → 提取 change_type/时间戳 → **先落表再回 "success"**（企微 5s 超时内必须应答，重业务逻辑全部异步化）；解密失败/验签失败回失败应答不落表；
  - 该端点**不走登录鉴权**（企微服务器调用），安全靠 AES 解密 + Token 验签 + 白名单日志；幂等靠 dedup。
- **长连接 worker**（`run_event_worker.py`）：独立进程，通过 `DATABASE_URL`/`SCRM_KEK` 同环境接入；事件 SDK 适配层 `wecom_client/longconn.py` 定义 `EventReceiver` 接口（`async receive() -> EventPayload`），回调/长连接两个实现；官方 Python 长连接 SDK 的具体包名/是否覆盖客户联系事件 → **联调确认项**（见 §七），适配层隔离使确认结果不影响消费侧。
- **事件表**（`wecom_event`）：原始报文 TEXT + `event_type`（change_type）+ `dedup_key`（唯一索引；企微回调含 MsgId 时用 MsgId，无 MsgId 的变更事件用 `change_type:external_userid:wecom_userid:create_time` 复合派生键 SHA1）+ status `pending/processed/failed/skipped` + retry_count + error_msg + process_time。落表即幂等（唯一键冲突 = 重复投递，静默 skip）。
- **change_type → 处理分派**（幂等口径统一为「按唯一键先查后插 upsert + 盲索引判等」，与全量/增量同源）：

| change_type | 处理 |
|---|---|
| add_external_contact / add_half_external_contact | batch_get_by_user([userid])（或单查 get）拉详情 → 共享 upsert；detail 拉取失败事件回 pending 等重试 |
| edit_external_contact | 同上 upsert（变更检测天然幂等，无变化 skip） |
| del_external_contact / del_follow_user | 本地直接软删对应关系（无需拉详情，幂等：已 status=0 则 skip）；全解除客户 → 主表软失效 |
| transfer_fail / transfer_success（客户接替成败） | v1 仅落表留痕 + 更新 `wecom_transfer_record` 对应项状态（若可关联） |
| 未知 change_type | status=skipped（留痕不报错） |

- **防事件循环**：API 写回操作不产生回调（已核实），无自触发风险；事件消费器一次只处理一个事件（串行消费，`SCRM_EVENT_BATCH` 可调），避免与 delta 并发写放大。
- **重放**：`POST /api/v1/wecom/wecom-events/{id}/replay` 将 failed 事件置回 pending（admin，审计）；前端事件查看页（系统管理 → 客户变更事件：筛选/状态/错误信息/重放按钮）。

### 1.6 60 万规模下不变性确认

| 体系 | 确认结论 |
|---|---|
| unionid 列级加密 + HMAC 盲索引 | **不变**。MySQL 下密文 4 元组 JSON 落 TEXT 直译；盲索引 String(64) 建索引无长度问题；判等仍走 `unionid_blind`（密文随机性不变） |
| 行级数据权限（SELF/DEPT/SUB/ALL，SQL 注入） | **不变**。`apply_*_scope` 均为标准 SQLAlchemy 渲染，MySQL 照常；`(customer_id,status)`/`(owner_member_id,status)` 复合索引随 create_all 建齐；W4 实测 0.08~0.12s@1万，MySQL InnoDB 下 60 万行同结构查询预计 <0.5s（T5 压测验证） |
| 软删口径 status=0 | **不变**。初始化/增量/事件三路径全部复用 `customer_common` 同一解除函数 |
| 审计/防探测 404 常量消息 | **不变**，不触碰 |
| 门店上溯/占位成员 | **不变**，共享 upsert 内保留 `_resolve_member` 占位逻辑 |

**MySQL 专项注意点**：

1. `Listings` 排序既有 SQL 含 `NULLS LAST`（W4 默认排序「NULLS LAST + id desc」）——MySQL 8 **不支持 `NULLS LAST` 语法**！SQLite/Postgres 支持。需检查 `app/routers/customers.py` 是否用了 `nulls_last`：若是，改为跨库写法 `order_by(... .is_(None), ...)`（`column.is_(None).desc()` 前置排序列），SQLite 行为等价，W4 套件回归验证。**这是本设计发现的最大跨库兼容风险点，T1 必须专项处理**。
2. `func.now()` server_default 在 MySQL 渲染为 CURRENT_TIMESTAMP，合法；
3. `BigInteger.with_variant(Integer, "sqlite")` 保证 SQLite 下自增、MySQL 下 BIGINT AUTO_INCREMENT；
4. 布尔/JSON 均已用 int/TEXT 编码，无 JSON 列类型依赖；
5. `_ensure_added_columns` 的 `ALTER TABLE ADD COLUMN col BIGINT` 双库合法（MySQL 需注意该语句不支持 IF NOT EXISTS——既有代码先 inspect 再加，已规避）。

---

## 二、文件列表（相对 wecom-admin/）

### 新增

| 文件 | 说明 |
|---|---|
| `app/routers/system_db.py` | 数据库连接配置 API（查看/保存/测试连接/启停用），admin + 审计 |
| `app/sync/customer_common.py` | 共享 upsert/解除/标签聚合（从 customers.py 抽取） |
| `app/sync/customer_init.py` | 初始化引擎（分片 + 断点续跑） |
| `app/sync/customer_delta.py` | 定时增量 list diff 引擎 |
| `app/sync/events.py` | 事件消费器（change_type 分派 + 幂等处理） |
| `app/routers/wecom_callback.py` | 企微回调接收端点（验证 URL + 事件接收）+ 事件查询/重放端点 |
| `wecom_client/callback_crypto.py` | 企微回调 AES/SHA1 加解密与验签 |
| `wecom_client/longconn.py` | 长连接 EventReceiver 适配层（SDK 隔离，联调确认项） |
| `run_event_worker.py` | 长连接事件 worker 独立进程入口 |
| `scripts/migrate_sqlite_to_mysql.py` | 一次性搬迁脚本（拓扑序 + 校验） |
| `tests/test_w10_mysql.py` | MySQL 连接层/配置页/跨库兼容（含 NULLS LAST）QA |
| `tests/test_w10_init.py` | 初始化分片/断点续跑/进度 QA（mock 企微） |
| `tests/test_w10_delta.py` | 增量 diff 三态/豁免/互斥 QA（mock 企微） |
| `tests/test_w10_events.py` | 回调验证/落表/消费幂等/重放 QA |

### 修改

| 文件 | 变更 |
|---|---|
| `requirements.txt` | + `PyMySQL==1.1.1`、+ `APScheduler>=3.10`（挂载定时增量） |
| `app/db.py` | MySQL engine 参数/连接池/charset；`build_engine_from_config`；启动连接串三级优先级 |
| `app/models.py` | 追加 4 表：`WeComDbConfig`、`WeComCustomerInitTask`、`WeComCustomerInitShard`、`WeComEvent`；`wecom_access_config` 扩展回调 Token/AESKey 密文列（_ensure_added_columns 补列） |
| `app/sync/customers.py` | ④⑤⑥ 段改为调用 customer_common（行为不变） |
| `app/sync/runner.py` | TASK_TYPES += `customer_init`/`customer_delta`/`event_consume`；跨类型互斥泛化；初始化/增量/事件分支分发 |
| `app/sync/scheduler.py` | SYNC_JOBS += customer_delta（间隔可配）；新增间隔型 job 注册支持 |
| `app/main.py` | lifespan 挂载 AsyncIOScheduler；注册 system_db/wecom_callback 路由 |
| `app/routers/wecom_sync.py` | 新增初始化触发/resume/进度/分片查询、增量触发端点 |
| `app/rbac.py` | 权限点：`system:dbconfig:read/write`（仅 admin）、`wecom:event:read`（admin/ops_manager）、`wecom:sync:init`（admin/ops_manager） |
| `app/schemas.py` | 新增 DB 配置/初始化/事件相关 Pydantic 模型 |
| `static/index.html` + `static/js/admin.js` | ①系统管理→数据库连接配置页；②同步任务管理→初始化任务卡片+进度条；③客户变更事件页 |
| `README.md` | W10 功能/API/配置项/已知限制 |

---

## 三、数据结构（新增表字段清单 + MySQL DDL 要点）

### 3.1 `system_db_config`（数据库连接配置）

```sql
CREATE TABLE system_db_config (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  config_name VARCHAR(64) NOT NULL,
  db_type VARCHAR(16) NOT NULL,              -- mysql / sqlite
  host VARCHAR(128), port INT,               -- sqlite 时为 NULL
  database_name VARCHAR(64) NOT NULL,
  username VARCHAR(64),                      -- sqlite 时为 NULL
  password_enc TEXT,                         -- 信封加密 4 元组 JSON，零明文
  pool_size INT NOT NULL DEFAULT 10,
  status INT NOT NULL DEFAULT 0,             -- 1 启用（重启生效）/ 0 备用；全局唯一启用
  last_test_ok INT, last_test_time DATETIME, last_test_msg VARCHAR(255),  -- 测试连接结果缓存
  remark VARCHAR(255),
  -- 审计五件套 creator/create_time/updater/update_time/deleted（与全库规范一致）
  CONSTRAINT uk_db_config_name UNIQUE (config_name),
  KEY idx_dbcfg_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

### 3.2 `wecom_customer_init_task` / `wecom_customer_init_shard`

```sql
CREATE TABLE wecom_customer_init_task (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  sync_task_id BIGINT NOT NULL,              -- 关联 wecom_sync_task（总账统一入口）
  status VARCHAR(16) NOT NULL DEFAULT 'pending',   -- pending/running/paused/completed/failed/canceled
  total_shards INT NOT NULL DEFAULT 0, finished_shards INT NOT NULL DEFAULT 0,
  failed_shards INT NOT NULL DEFAULT 0,
  total_members INT NOT NULL DEFAULT 0,
  customer_inserted INT NOT NULL DEFAULT 0, customer_updated INT NOT NULL DEFAULT 0,
  customer_skipped INT NOT NULL DEFAULT 0,
  follow_inserted INT NOT NULL DEFAULT 0, follow_updated INT NOT NULL DEFAULT 0, follow_released INT NOT NULL DEFAULT 0,
  progress INT NOT NULL DEFAULT 0,           -- 0-100 冗余百分比
  start_time DATETIME, end_time DATETIME,
  remark VARCHAR(255),  -- 审计五件套同上
  KEY idx_cinit_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE wecom_customer_init_shard (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  init_task_id BIGINT NOT NULL,
  shard_index INT NOT NULL,
  member_userids TEXT NOT NULL,              -- JSON 数组（≤100 成员）
  member_count INT NOT NULL DEFAULT 0,
  status VARCHAR(16) NOT NULL DEFAULT 'pending',   -- pending/running/done/failed
  attempt INT NOT NULL DEFAULT 0,
  error_code VARCHAR(32), error_msg VARCHAR(255),
  started_time DATETIME, finished_time DATETIME,
  CONSTRAINT uk_init_shard UNIQUE (init_task_id, shard_index),
  KEY idx_shard_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

### 3.3 `wecom_event`（事件落表）

```sql
CREATE TABLE wecom_event (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  source VARCHAR(16) NOT NULL,               -- callback_url / long_connection
  event_type VARCHAR(64) NOT NULL,           -- change_type：add_external_contact / del_follow_user / ...
  dedup_key VARCHAR(128) NOT NULL,           -- MsgId 或派生复合键 SHA1（防重放唯一约束）
  external_userid VARCHAR(64), wecom_userid VARCHAR(64),
  raw_body TEXT NOT NULL,                    -- 解密后原始 xml/json（不含敏感明文，回调报文无 unionid）
  status VARCHAR(16) NOT NULL DEFAULT 'pending',   -- pending/processed/failed/skipped
  retry_count INT NOT NULL DEFAULT 0,
  error_msg VARCHAR(255), process_time DATETIME,
  create_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  -- 审计五件套同上
  CONSTRAINT uk_event_dedup UNIQUE (dedup_key),
  KEY idx_event_status (status), KEY idx_event_type (event_type), KEY idx_event_create (create_time)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

### 3.4 存量表扩展（ALTER TABLE ADD COLUMN，`_ensure_added_columns` 增量补列）

| 表 | 新列 | 用途 |
|---|---|---|
| `wecom_access_config` | `callback_token_enc TEXT`、`callback_aes_key_enc TEXT` | 回调 URL 形态验签/解密凭据（密文落库） |

---

## 四、接口清单

### 新增（前缀 `/api/v1/system/db-config`，`system:dbconfig:*` 仅 admin，写操作审计）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 配置列表（密码 `****`；含当前生效来源标注 env/table/sqlite-fallback） |
| POST | `/` | 新建/更新配置（保存时自动测试连接，结果落库） |
| POST | `/{id}/test-connection` | 连接测试（SELECT 1 + 版本查询，返回耗时/版本；独立临时 engine，不动主 engine） |
| POST | `/{id}/activate` | 启用（原启用项自动停用；响应 `effective_after_restart:true`） |
| POST | `/{id}/disable` | 停用（停用后重启回退 SQLite 兜底） |

### 新增（前缀 `/api/v1/wecom/sync`，初始化 `wecom:sync:init`，增量复用 `wecom:sync:trigger`）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/customer-init` | 触发初始化（running 中 409；delta/事件消费 running 亦 409） |
| GET | `/customer-init` | 初始化任务列表 |
| GET | `/customer-init/{id}` | 进度（百分比/分片计数/统计/ETA） |
| GET | `/customer-init/{id}/shards` | 分片明细分页（status 筛选，失败排障） |
| POST | `/customer-init/{id}/resume` | 断点续跑（failed/paused → 只重跑非 done 分片） |
| POST | `/customer-delta` | 手动触发定时增量（互斥口径同上） |

### 新增（前缀 `/api/v1/wecom/callback`，企微服务器调用，不走登录鉴权）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/external-contact` | 回调 URL 验证（echostr 解密回显） |
| POST | `/external-contact` | 事件接收（解密验签 → 落 wecom_event → 回 success） |

### 新增（前缀 `/api/v1/wecom/wecom-events`，`wecom:event:read` admin/ops_manager）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 事件分页（status/event_type/时间范围/dedup 查询） |
| POST | `/{id}/replay` | 失败事件重放（置回 pending，admin，审计） |

### 修改

| 路径 | 变更 |
|---|---|
| `POST /api/v1/wecom/sync/customers` | 保留（兼容既有全量口径不动）；remark 标注「存量库建议走 customer-init」 |
| `GET /api/v1/wecom/sync/tasks` | task_type 枚举扩展（前端筛选下拉补 customer_init/customer_delta/event_consume） |

---

## 五、任务列表（T1~T5 落地拆解，按依赖序）

### T1：MySQL 迁移 + 数据库连接配置页（P0）

| 子任务 | 文件 |
|---|---|
| T1.1 db.py 连接层改造：MySQL 参数/连接池/charset、build_engine_from_config、启动三级优先级；**跨库兼容专项：排查并改造所有 `NULLS LAST` 用法为 `col.is_(None)` 前置排序**（全 app/ grep `nulls_last`/`NULLS LAST`） | `app/db.py`、涉改 router |
| T1.2 models.py 追加 WeComDbConfig + wecom_access_config 回调凭据补列；schemas/rbac 审计 | `app/models.py`、`app/schemas.py`、`app/rbac.py` |
| T1.3 数据库连接配置 API（列表/保存/测试连接/启用/停用 + 审计） | `app/routers/system_db.py`、`app/main.py` |
| T1.4 SQLite→MySQL 搬迁脚本（metadata 拓扑序 + 行数/抽样/唯一键校验 + AUTO_INCREMENT 修正） | `scripts/migrate_sqlite_to_mysql.py` |
| T1.5 requirements + 测试侧连接切换（env 注入测试库 DSN 跑法文档化；默认 sqlite 不动）；前端数据库配置页 | `requirements.txt`、`tests/test_w10_mysql.py`、`static/index.html`、`static/js/admin.js` |
| 验收：18 既有套件默认 sqlite 全绿 + 注入 MySQL 测试库 DSN 全绿；搬迁脚本对 W9 存量库演练一次通过 | |

### T2：初始化任务（分片断点续跑 + batch 批量详情）（P0，依赖 T1）

| 子任务 | 文件 |
|---|---|
| T2.1 共享 upsert 抽取（customers.py ④⑤⑥ → customer_common，行为逐行不变，W4 套件回归） | `app/sync/customer_common.py`、`app/sync/customers.py` |
| T2.2 初始化表 + 引擎（shard 状态机/重试/崩溃恢复） | `app/models.py`（2 表）、`app/sync/customer_init.py` |
| T2.3 runner 分发 + 互斥 + 初始化 API（触发/进度/分片/resume） | `app/sync/runner.py`、`app/routers/wecom_sync.py` |
| T2.4 前端初始化任务卡片 + 进度条；QA（mock 企微：分片/续跑/失败不整装重来/进度口径） | `static/*`、`tests/test_w10_init.py` |

### T3：定时增量（list diff + 差异详情）（P0，依赖 T2）

| 子任务 | 文件 |
|---|---|
| T3.1 diff 引擎（三态/失败豁免/无变化零写库） | `app/sync/customer_delta.py` |
| T3.2 调度挂载（AsyncIOScheduler lifespan + 间隔可配 cron；顺带挂 W8 stats 既有 job） | `app/sync/scheduler.py`、`app/main.py`、`requirements.txt` |
| T3.3 互斥（init/delta 双向 409）+ 手动触发端点 | `app/sync/runner.py`、`app/routers/wecom_sync.py` |
| T3.4 QA（mock：新增/解除/无变化三态、单成员失败豁免、互斥 409、幂等重跑） | `tests/test_w10_delta.py` |

### T4：事件增量接收端（P1，依赖 T1；与 T2/T3 可并行开发）

| 子任务 | 文件 |
|---|---|
| T4.1 回调加解密 + 接收端点（验证 URL/落表先行/success 应答） | `wecom_client/callback_crypto.py`、`app/routers/wecom_callback.py` |
| T4.2 wecom_event 表 + 消费器（change_type 分派/幂等/重试/skipped） | `app/models.py`、`app/sync/events.py`、`app/sync/runner.py` |
| T4.3 长连接适配层 + worker 进程（EventReceiver 接口隔离，SDK 包名联调确认） | `wecom_client/longconn.py`、`run_event_worker.py` |
| T4.4 事件查询/重放 API + 事件页 + QA（验证协议/去重/幂等消费/重放） | `app/routers/wecom_callback.py`、`static/*`、`tests/test_w10_events.py` |

### T5：W10 验收（P0，依赖 T2/T3/T4）

| 子任务 | 内容 |
|---|---|
| T5.1 60 万仿真压测：mock 企微灌 60 万关系 → 初始化跑完（预算分片数/耗时/DB 行数）；delta 轮次耗时；四档行级列表 + 组合筛选 P95 ≤ 2s（PRD 口径） | |
| T5.2 全量回归：18 既有套件 sqlite + MySQL 双跑全绿 | |
| T5.3 断点续跑演练：kill 进程后 resume 补齐；搬迁脚本对存量库演练 | |
| T5.4 README 更新（功能/API/配置项/已知限制） | `README.md` |

---

## 六、共享知识（跨文件约定，工程师必读）

1. **新模块命名**：同步引擎 `app/sync/customer_{init,delta,common}.py`、事件 `app/sync/events.py`，与既有 contacts/customers/groups 命名齐平；防腐层一律 `wecom_client/*.py` 继承 `ExternalContactClient`（自动获得 token/频控/40014 重放）。
2. **错误码口径**：任务失败码沿用 runner 既有（CONFIG/DECRYPT/WECOM/INTERNAL）；新增 `MUTEX`（互斥 409 场景 remark 用）、`EVENT_DECODE`（回调解密失败）。日志一律 `sanitize_errmsg` 脱敏，secret/token/密码零残留。
3. **task_type 扩展**：`customer_init` / `customer_delta` 走 contact secret（TASK_SECRET_FIELD 扩展）；`event_consume` 不需要 secret。
4. **测试 mock 策略**：沿用既有「env 注入 + mock httpx/客户端」自包含脚本形态（参考 tests/test_w4_customers.py）；企微 HTTP 全 mock（`SCRM_WECOM_API_BASE` 指向 mock 或注入假客户端）；MySQL 回归通过 `DATABASE_URL=mysql+pymysql://...qa_w10 库` 注入，套件内不写死连接串。
5. **进度口径**：初始化进度 = `finished_shards / total_shards`（分片粒度，不用对象粒度——60 万对象计数更新写放大）；前端 3s 轮询。
6. **upsert 单一来源**：任何路径（全量/初始化/增量/事件）落客户/关系数据必须走 `customer_common`，禁止旁路手写 upsert（保证加密盲索引/软删/占位成员口径一致）。
7. **审计**：DB 配置写操作、事件重放走 `wecom_config_audit`（action=dbconfig_save/dbconfig_activate/event_replay）或既有审计表体系，模式对齐 W9。

---

## 七、待明确事项（需 team-lead / 用户裁决）

1. **长连接 SDK**：官方 Python 长连接 SDK 的包名与可用性、以及长连接模式是否覆盖 `change_external_contact` 客户联系事件 → **联调确认项**；设计已用 `EventReceiver` 适配层隔离，确认前回调 URL 形态为默认可用路径。
2. **回调 URL 形态需要公网可达**：本机部署无公网时，回调形态不可用——是否需要内网穿透/网关由部署环境决定（team-lead 确认）；长连接若可用则可完全免公网。
3. **MySQL 环境信息**：本机 MySQL 8 的连接凭据（host/port/账号密码/是否本地 root）由 team-lead 安装后提供，配置页与迁移脚本均支持任意 DSN 注入，不阻塞开发。
4. **定时增量频率默认值**：设计默认 30 分钟（可配），是否需要更激进（如 10 分钟）待用户确认——60 万规模下单轮 list diff 约 5000~10000 次轻量调用，30 分钟为频控安全值。
5. **存量数据是否搬迁**：当前 SQLite 库内已有 W1~W9 真实数据（规模未知）。若决定重新初始化（企微侧数据可全量重拉），可跳过搬迁脚本直接空库启动；若保留本地运营数据（local_remark、预警规则、转移记录等企微侧拉不回的数据）则必须执行搬迁脚本。**建议搬迁**（脚本已设计校验兜底），待裁决。
6. **热切换**：v1 定为「保存 + 重启生效」；若用户强烈要求不停机切换，需在 T1 追加 engine 重建方案（风险：运行中同步任务半状态），默认不做。
7. **既有全量同步入口保留策略**：`POST /sync/customers`（W4 逐成员全量）保留不动，仅前端引导初始化；是否直接下线待确认。

---

## 八、裁决结论（team-lead 审核通过，工程师按此执行）

设计已审核通过。§七待明确事项全部裁决如下，为最终执行口径：

1. **长连接 SDK**：维持设计——`EventReceiver` 适配层隔离（`wecom_client/longconn.py`），T4 联调确认 SDK 包名与客户联系事件覆盖；默认可用路径为回调 URL 形态。
2. **回调公网可达**：形态隔离已到位；本机部署不可公网时，默认走定时 diff（T3）兜底，长连接联调可用后再切换，**不阻塞开发**。
3. **MySQL 环境（已就绪，可直接使用）**：
   - 本机 MySQL **8.4.9** 已安装运行，服务名 `MySQL84`，端口 `3306`。
   - 业务库 `scrm` 已建（`utf8mb4_unicode_ci`）；应用账号 `scrm_app` / `Scrm2026!App`（已授权 `scrm.*` 全权限，host=localhost）。
   - 连接串：`mysql+pymysql://scrm_app:Scrm2026!App@127.0.0.1:3306/scrm?charset=utf8mb4`，**T1 数据库连接配置页默认填此连接**。
   - 测试使用独立 qa 库（建议同实例建 `scrm_qa` 等），**严禁使用 scrm 业务库跑测试**。
4. **定时增量频率**：默认 **30 分钟**维持不变（60 万规模下频控安全值优先，`SCRM_CUSTOMER_DELTA_INTERVAL_MINUTES` 可配）。
5. **存量搬迁**：**必须执行搬迁**（local_remark / 预警规则 / 转移记录 / 审计等本地运营数据企微侧拉不回，不能丢）。搬迁脚本（`scripts/migrate_sqlite_to_mysql.py`）按 §1.2 设计执行，行数/抽样/唯一键校验失败一律非零退出，绝不静默。
6. **热切换**：v1 定为「保存 + 重启生效」，不做进程内 engine 重建（`POST .../activate` 返回 `effective_after_restart:true`）。
7. **旧全量入口**：`POST /api/v1/wecom/sync/customers` **保留 API 不动**（向后兼容），前端按钮引导到初始化流程即可。

**补充约束（测试行为不变性）**：MySQL 下跑既有 18 套件时，**测试默认 SQLite 的行为必须保留**——无 env 注入时一切照旧；MySQL 回归通过 env 注入 DSN（如 `DATABASE_URL=mysql+pymysql://scrm_app:...@127.0.0.1:3306/scrm_qa?charset=utf8mb4`）触发，套件内禁止写死连接串。
