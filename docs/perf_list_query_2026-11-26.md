# 客户列表 / 看板客户总数 慢查询优化（2026-11-26）

分支 `perf/list-query-index`（基线 `f0f45ca`）。叠加口径（2026-11-26 14:05 复核）：服务器 current
已为 `releases/20261126-1330`（分析期间由另一会话从 `20261126-1230` 切换），其
`app/routers/customers.py` 与基线逐字节相同、`app/models.py` 仅行尾不同（内容一致），
本次两个文件可直接以 `current` 为底替换；业务库 `alembic_version` 仍为 0005、跟进表索引未变。

## 1. 结论

- **慢的不是服务器，是 SQL。** 8 核机器 82~83% 空闲、可用内存 13.6G、无 swap、cgroup 无 CPU 限流。
  两条 SQL 每次请求做数百万次页读：客户列表 9s、看板「客户总数」5~6s，其余接口均 ≤ 0.15s。
- **写入慢另有原因，与本次 SQL 优化无关：** 服务器上有一个 11:27 启动、至今未结束的遗留脚本
  （PID 71278，MySQL 连接 897）与主服务的朋友圈回执轮询器（连接 952）抢同一批行，
  主服务一条单行 `INSERT INTO wecom_moment_receipt` 实测卡 41s 以上（等行锁，超时阈值 50s）。
  该进程是此前会话启动的朋友圈回执回填脚本，预计 14:30 前后结束；本次改动不处理，见 §8。
- 本次改动：1 个迁移（只加 2 个索引）+ 1 处取页逻辑等价改写。实测（同体量影子表）：
  客户列表 9s → **0.49s**，看板客户总数 1.9~2.4s → **0.18s**。

## 2. 现象与实测（线上，13:03~13:10，admin 登录，两轮取值）

| 接口 | 耗时 | 说明 |
|---|---|---|
| GET /api/v1/wecom/customers?page=1&page_size=10 | **9.56s / 9.06s** | 客户列表 |
| GET /api/v1/wecom/stats/overview?days=30 | **5.35s / 6.35s** | 看板指标卡（含客户总数） |
| GET /api/v1/wecom/groups、store-options | 0.15s / 0.09s | 客户群列表本身不慢 |
| stats/trend、member-rank、loss-detail、tags、moments、sync/tasks 等 | 0.01~0.04s | 正常 |

服务器：load 1.18~1.40（8 核），CPU idle 82~83%，wa 3~4%；mysqld 与应用进程各占约半个核；
`Innodb_buffer_pool_size=128MB`（默认值，全库数据+索引 2.7GB）——但慢查询期间缺页率仅 0.2%，
**不是主因**。

## 3. 根因

两条 SQL 都落在 `wecom_customer_follow`（61.8 万行）的 `idx_cf_status (status)` 单列索引上：

| SQL | 问题 | 证据 |
|---|---|---|
| 看板：`count(distinct customer_id) where status=1` | 索引不覆盖，30 万行逐行回表 | 一次查询 365 万次逻辑页读（约 12 次/行） |
| 客户列表：`customer LEFT JOIN (min(add_time) group by customer_id)` 后整体排序 | ① 派生表 43 万行物化 1.27s；② 43 万客户逐行探测派生表 1.2s，且落盘临时表 | `EXPLAIN ANALYZE`（影子表，已含新索引）：物化 1272ms / 探测 1209ms / 排序 87ms；逻辑读 263 万、`Created_tmp_disk_tables` +1 |

## 4. 改动

| 文件 | 改动 |
|---|---|
| `migrations/versions/0006_customer_follow_covering_index.py` | 新增 `idx_cf_status_customer_add (status, customer_id, add_time)`、`idx_cf_member_status_customer (member_id, status, customer_id)`。只加不删、不改表 |
| `app/models.py` | `WeComCustomerFollow.__table_args__` 同步声明两个索引（SQLite create_all 与增量补索引用） |
| `app/routers/customers.py` | 取页逻辑抽为 `_fetch_customer_page`，改为等价的「两段式」（见下） |
| `tests/test_w12_list_perf.py` | 新增：索引落地、迁移 0006 双向、9 类过滤 × 5 档页长逐页对拍、接口层、数据形态、1 万客户性能 |

两段式（语义与原 `(t IS NULL, t DESC, id DESC)` 单语句排序逐行一致）：

- **head**：最早跟进时间非空的客户，由派生表驱动排序、取到页后按主键回表；
- **tail**：无有效跟进或最早跟进时间为空的客户——在原排序键下恒排在全部 head 之后，
  仅当 head 不满页时补齐。head 有返回时其末行即 head 末行，无需另数；
  仅当页起点已在 head 之外（head 一行未返回）才补一次 count。

## 5. 基准数据（QA 库影子表，618k 跟进 / 427k 客户，与业务库同一 MySQL 实例）

| 查询 | 改前 | 改后 |
|---|---|---|
| 看板客户总数 | 1.93~2.40s | **0.18s**（连续 25 次稳定，逻辑读 365 万 → 约 1.5 万） |
| 客户列表取页（现行 SQL） | 5.57~7.42s | 2.20s（仅加索引） |
| 客户列表取页（两段式改写） | — | **0.49s**（无筛选）/ 0.49s（名称筛选）/ 0.68s（第 2000 页） |
| 可见域计数 · 200 成员 | 3.11s | **0.107s**（成员覆盖索引） |
| 可见域计数 · 140 成员（门店级） | 0.015s | 0.015s（无变化） |
| 可见域计数 · 3700 成员（全量） | 3.55s | 3.82s（**无改善，见 §8**） |

- 等价性：改写后前 30 行 id 序列与现行写法完全一致；本地对拍 45 组全过。
- `ADD INDEX` 为 MySQL 在线 DDL（INPLACE），同体量实测单个约 2.3s。
- 期间测得一次反例：索引建好后的首轮查询仍为 2.4s，随后 25 次稳定 0.18s。原因未定位，
  故上线验证以「多跑几次看分布」为准，不以下线前单次数值为准。

## 6. 验证

| 套件 | 方言 | 结果 |
|---|---|---|
| `test_w12_list_perf.py`（本次新增） | SQLite | PASS 24 / FAIL 0 / SKIP 0 |
| `test_w12_list_perf.py`（本次新增） | **MySQL 8.4 QA 库** | PASS 24 / FAIL 0 / SKIP 0（含空库迁移到 0006、降级到 0005 再升级） |
| `test_w4_customers.py`、`test_w4_qa.py`、`test_w5_tags.py`、`test_w5_qa.py`、`test_w6_qa.py`、`test_w9_qa.py`、`test_tag_contract.py`、`test_member_skip.py`、`test_w10_delta.py`、`test_w10_events.py`、`test_w8_stats.py` | SQLite（服务器 `/tmp` QA 目录，venv 同生产） | 退出码全 0 |
| `test_w11_group_stats.py` | SQLite（本机 pytest） | 8 passed |
| `test_role_perm.py` | MySQL QA 库 | 4 项失败，**与本次无关**：权限点目录数量断言（期望 9 组 30 项）在 2026-11-25 同库同结果，本次未改权限代码 |

说明：本机直接跑 W4 等套件会在「删除上次测试库文件」一步被沙箱删除保护拦住（回收站操作失败、默认拒绝），
测试逻辑未执行，故这些套件改在服务器 `/tmp/perf_qa/wecom-admin` 下运行，未绕过该保护。

## 7. 发布步骤（需当次授权；应用代码生效需重启）

1. **可先不重启做的第一步**：在服务器执行 `alembic upgrade head`（0005 → 0006）。
   两个索引建完即生效，旧代码直接受益：看板客户总数 5~6s → 约 0.2s，客户列表 9s → 约 2.2s。
   在线 DDL 不锁读写；建议避开每小时 08/38 分的定时增量与 05:00/05:30 的统计任务。
2. 第二步（代码，需重启）：以 `current` 为底叠加 `app/routers/customers.py`、`app/models.py`，
   重启前确认 `wecom_sync_task` 无 running 的回填任务。
3. 上线验证：`customers?page=1&page_size=10` 与 `stats/overview?days=30` 各测 5 次；
   `SHOW INDEX FROM wecom_customer_follow` 含两个新索引；`alembic_version = 0006`。

**回滚**：代码回滚 = 切回上一 release 目录并重启；索引回滚 = `alembic downgrade 0005`
（只删两个索引，不改表、不丢数据）。两步互相独立。

## 8. 未解决项

1. **遗留进程 PID 71278 与主服务抢行锁（写入慢的直接原因）**：11:27 从 `releases/20261126-1020` 目录
   启动的 stdin 脚本（MySQL 连接 897，本机端口 60028），14:05 仍在运行（已 2 小时 37 分，累计 CPU 2100 秒以上），
   在往 `wecom_moment_send_detail` 逐行 upsert 并持有行锁。与工作日志 11:22-11:50 段记载的
   朋友圈回执回填脚本（`.workbuddy/moment-backfill.py`，约 3h）在启动时间、目录、语句形态上均吻合
   ——是有意启动的回填，不是野进程；预计 14:30 前后自行结束。它与主服务的朋友圈回执轮询器
   （连接 952）处理同一批任务，后者一条单行 `INSERT INTO wecom_moment_receipt` 实测卡 41s 以上。
   处理：优先等它自然结束；若迟迟不结束，需人工确认后终止（需授权）。结束/终止后复测
   `Innodb_row_lock_waits` 是否停止增长。**教训**：服务内轮询器在跑时，不要再另起脚本回填同一批表。
2. **全量可见域（3700 成员）计数仍 3.5s+**：语句形态问题（`id IN (子查询)` 优化器选错驱动），
   同义 `JOIN + COUNT(DISTINCT)` 对 200 成员档 0.13s、但全量档 4.0s 无优势。需改
   `apply_follow_member_scope` 注入形态，影响面是全部带行级权限的接口，应单独立项。
3. **`innodb_buffer_pool_size` 128MB**：调到 2GB 是 MySQL 在线动态参数、无需重启，但当前证据
   （缺页率 0.2%）显示收益有限，且需 MySQL 管理权限，未动。
4. **每秒约 500 次 fsync**（`innodb_flush_log_at_trx_commit=1` + `sync_binlog=1`）：来源未完全归因，
   遗留进程终止后应复测；若仍高，再评估写入批次化，不建议为此调低持久化级别。
5. 应用账号无 `PROCESS` 权限，锁等待链无法直接查看；本次靠 processlist 宿主端口（60028）对上遗留进程。
