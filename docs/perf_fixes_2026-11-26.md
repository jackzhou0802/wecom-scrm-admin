# 性能与并发优化实施记录（审查报告 P0/P1/P2 落地）

- 日期：2026-11-26
- 分支：feature/group-stat-92133（单 commit）
- 依据：`docs/perf_concurrency_audit_2026-11-26.md` 优化路线图 #1/#2/#3/#5（#4 有界并发化需先联调 92132/92133 频控阈值，本轮不做）
- 状态：**已完成本地实施与回归，未发布**——后端改动需用户当次授权重启窗口；发布前先查 `releases/` 最新目录确认 current 基线

## 1. 实施内容

### #2 跨类型互斥表（P0-2）
- `app/sync/runner.py`：
  - 新增 `MUTEX_GROUP_CUSTOMER = ("customer", "customer_init", "customer_delta", "event_consume")` 整组互斥；
  - 新增 `has_running_backfill(object_type)`（按 running stats_backfill 任务的 remark `object=member|group` 细分）与 `assert_no_conflict(task_type)`；
  - `trigger()` 在**建任务行之前**做互斥校验（校验失败不产生卡死的 running 任务行），对路由/cron/worker 三条触发路径统一生效；
  - `trigger_stats_backfill`：member 回填 ↔ stats、group 回填 ↔ group_stats 运行中即拒；
  - customer_init/delta 的互斥从 init-delta 双向扩展为整组。
- `app/routers/wecom_sync.py`：/customers、/stats、/stats-group、/stats-backfill、/customer-init、/customer-delta 路由 409 预检同口径扩展。
- `app/sync/scheduler.py`：cron `_run_sync` 捕获 MutexError 收敛为 warning；增量 interval 预检扩为整组。
- `run_event_worker.py`：MutexError 显式捕获（事件保持 pending，下一轮拾取）。

### #3 统计 upsert 改 ON DUPLICATE KEY UPDATE（P0-2.3 / P2-8）
- 新建 `app/sync/upsert.py`：`upsert_unique_row()`——MySQL 走单条 `INSERT ... ON DUPLICATE KEY UPDATE`（rowcount 1/2/0 → insert/update/skip 语义不变）；SQLite（单测）退回 ORM diff 路径，行为等价。
- `stats.py` / `group_stats.py` 落库改用该 helper：消灭并发双写撞 `uk_stat_date_member`/`uk_gsd_date_owner` 的 IntegrityError，每行少一次 select 往返。

### #5 TokenStore 跨 loop 加固（P1-3）
- `wecom_client/token.py`：缓存与锁字典保护改 `threading.Lock`（loop 无关）；single-flight 锁按事件循环**弱引用**惰性建锁（同 loop 保证单飞，跨 loop 由缓存双重检查兜底；loop 结束自动回收不泄漏）。

### #1 进程级共享限流器（P0-1 / P2-6 / P2-9）
- `wecom_client/rate_limit.py` 重构：
  - `_IntervalPacer`：threading.Lock + monotonic **预约式**节奏器（登记占位在锁内、等待在锁外），进程级共享，多任务合计 QPS 收敛在 1/min_interval（默认 0.1s=10 QPS，`SCRM_API_MIN_INTERVAL` 可调）；
  - `get_shared_api_pacer()`：wecom-api 接口组进程单例；
  - `RateLimiter(max_concurrency, pacer=...)`：任务级只保留并发信号量，速率统一走共享 pacer；
  - `get_shared_rate_limiter()`：主事件循环直连点注入用单例。
- 任务路径全部切共享 pacer：runner 三处（普通/回填/初始化——初始化保留低并发 2~3）、chatarchive 引擎。
- 直连点补注入（原先零防护）：`routers/tags.py`、`transfers.py`、`contactway.py`、`app/sync/msg_receipt.py`（回执轮询）、`routers/chatarchive.py`（测试连接）。

### P3-10 小缺陷
- `contacts.py` 成员接口整批失败分支 `return tracker.task` → `return "failed"`（函数契约 `-> str`）。

### 存量测试修正（非本次缺陷）
- `tests/test_w10_delta.py` D4：W11 加了 `sync_group_stat_daily` cron 但断言还是 3 个 job → 更新为 4 个并补 05:30 断言。

## 2. 回归验证（本地，全部绿）

| 套件 | 结果 |
|---|---|
| test_w8_stats.py（脚本式，含 E2E/FE/SEC） | 17 PASS / 0 FAIL |
| test_w11_group_stats.py（pytest） | 8 passed |
| test_w10_delta.py（脚本式） | 11 PASS / 0 FAIL（含 D4 修正） |
| test_w10_events.py | 12 PASS / 0 FAIL |
| test_member_skip.py | 19 PASS / 0 FAIL |
| test_wecom_sync.py / test_wecom_config.py（E2E） | PASS |
| 冒烟：共享 pacer 10 请求/双任务合计 span=0.91s（≈10 QPS）；TokenStore 3 个独立 loop 连续取 token 无跨 loop RuntimeError | PASS |

存量已知问题（与本次无关，git stash 基线复核一致）：`test_w10_init.py::test_engine` SQLite「cannot commit transaction - SQL statements in progress」，基线同样失败。

## 3. 行为变化与影响

1. **合计出站 QPS 上限 10**（此前 5 任务并发 = 合计最高 50）。单任务独跑时吞吐不变（stats 3781 次仍 ≈6-15 分钟）；多任务重叠时互相分让节奏，45009 风险根除 → stats 熔断连锁的触发条件消失。
2. **05:00–06:00 重叠窗口**：stats ↔ member 回填、group_stats ↔ group 回填、客户类四任务互斥，谁在跑谁优先，另一方触发被拒（409 / 调度 warning / worker 跳过），不再有同表同接口裸奔。
3. 手动触发互斥失败时**不再产生卡死的 running 任务行**（校验先于建行）。
4. event_consume 在客户类任务运行期间自动延后（事件 pending 不丢失，消费幂等）。

## 4. 发布注意

- 涉及 13 个 py 文件（无静态文件、无迁移）→ **必须重启才生效**，按惯例需用户当次授权；重启前查 `wecom_sync_task` 有无 running（尤其回填/客户群同步）。
- 发布模式：以服务器 current 为底叠加本次替换文件（见 `git show` 文件清单），非直接推本地仓。
- 回滚：按发布前 current 目录切回即可（本次无数据结构变更，无回填清理需求）。
- 可选 env：`SCRM_API_MIN_INTERVAL`（默认 0.1）调全局出站节奏。
- 遗留（路线图未做）：#4 有界并发化（stats 逐成员 Semaphore(2~3) 等，需先联调 92132/92133 实际频控阈值）；#6 chatarchive 当日聚合增量/节流；P1-4 跨进程 token 互踢（Redis 阶段二）。
