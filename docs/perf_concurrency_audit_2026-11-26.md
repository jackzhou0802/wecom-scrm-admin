# 企微接口层性能与多任务并发同步场景 · 代码审查报告

- 审查人：架构师 高见远（software-perf-audit 团队）｜ 2026-11-26
- 仓库：wecom-admin（分支 feature/group-stat-92133 = 线上 current 代码）
- 性质：只读分析，未改动任何代码
- 背景：成员 ~3781、客户关系 61.7 万、客户群 3.7 万+、会话存档消息 8.5 万+/日；定时任务密集重叠（会话存档每 5 分钟、客户增量每 30 分钟、通讯录 03:00、成员统计 05:00、群统计 05:30）；任务互斥现状仅「同 task_type 拒绝 + init/delta 组」

## 1. 总评

**一句话结论**：单任务内部的幂等/重试/降级/崩溃恢复做得相当扎实（W8/W10/W11 踩坑修复都固化了），但**频控体系是「每任务各自为政」的假共享**——`get_default_rate_limiter()` 定义了却从未被任何 client 使用，5 个并发任务 = 5 倍接口侧 QPS，叠加「同接口跨 task_type 无互斥 + stats 连续 3 败熔断」，在 05:00–06:00 调度重叠窗口存在**当日统计数据大面积缺口的现实风险**。

**风险等级：高（主要是并发窗口确定性风险，不是数据损坏风险）**

---

## 2. 问题清单

### P0-1 频控器非进程共享：每任务各建一个 RateLimiter，合计 QPS 可超企微频控
- **证据**：
  - `wecom_client/rate_limit.py:48-56`：`get_default_rate_limiter()`（5 并发/0.1s）定义后，全仓 grep 只有 `wecom_client/__init__.py:14` 导出声明，**无任何调用点**——设计文档声称的「进程级共享限流器」是死代码。
  - `app/sync/runner.py:474-479`（每次 `_execute` 新建）、`runner.py:423-426`（backfill）、`runner.py:563-566`（init）、`app/sync/chatarchive.py:783-786`：4 处 `RateLimiter(...)` 均为**任务级实例**。注释自述理由：「asyncio 原语不跨事件循环复用」——用「各自新建」回避了「共享」问题。
  - routers 直连 client 无限流器：`app/routers/tags.py:70`、`transfers.py:98`、`contactway.py:65`、`app/sync/msg_receipt.py:414` → 这些调用**连 min_interval 都没有**。
- **影响**：每个限流器吞吐上限 = 1/min_interval = 10 QPS。N 个任务并发 = 合计 10N QPS 打同一个 corp 的接口族（get_follow_user_list 被 stats/group_stats/delta/customers/groups/tags/backfill 全部调用；92132 被 stats+member 回填调用；92133 被 group_stats+group 回填调用）。超限 → 45009。
- **连锁放大**（判 P0 的关键）：`call_with_retry` 对 45009 退避 3 次（1/2/4s，`retry.py:21-23,53-59`）能扛瞬时频控，但持续超限时重试耗尽 → `stats.py:258-263` **连续 3 个成员失败即熔断中止剩余 ~3700 成员** → 当日统计整日缺口，只能手动重跑。回填场景单日熔断 → 该日计为失败日。
- **修复建议**：限流器改为**按「接口组」维度的进程级单例**，用**无 loop 绑定**实现（`threading.Lock` + `time.monotonic`，不用 asyncio.Lock/Semaphore）；任务级只保留「并发度」信号量；routers/msg_receipt 直连点一律注入共享限流器。

### P0-2 同一接口跨 task_type 无互斥（并发写同表 + 互相拖垮）
- **证据**：互斥仅两类——同 task_type（`runner.py:158-167`；路由 409）+ init/delta 组（`runner.py:88`）。以下组合**全部放行**：
  - `stats`（05:00）× `stats_backfill(member)`：都打 92132 + 都 upsert `wecom_stat_daily`；
  - `group_stats`（05:30）× `stats_backfill(group)`：都打 92133 + 都 upsert `wecom_group_stat_daily`；
  - `customer` 全量 × `customer_delta` / `event_consume`：都写 `wecom_customer`/`wecom_customer_follow`。
- **影响**：
  1. 接口面冲突 → 45009 概率陡增 → 触发 P0-1 熔断连锁；
  2. 数据窗口：customer 全量同步的快照解除（`customers.py:250 release_stale_follows`）以「本次拉到的 relations」为基准，若 delta 在全量 list 之后、解除判定之前刚写入新关系，会被误软删（下一轮 delta 才补回）；
  3. select-then-insert 撞唯一键：`uk_stat_date_member`（models.py:753）、`uk_gsd_date_owner`(799)、`uk_external_userid`(376)、`uk_userid_external`(422)——并发双写同一 (stat_date, userid) 时后到者 IntegrityError（stats.py:291-306 无 ON DUPLICATE 兜底）。
- **修复建议**：建「接口组 × 互斥表」：stats↔stats_backfill(member) 互斥、group_stats↔stats_backfill(group) 互斥、{customer, customer_delta, customer_init, event_consume} 整组互斥（复用 `has_running_any`）；统计 upsert 改 `INSERT ... ON DUPLICATE KEY UPDATE`。

### P1-3 TokenStore 的 asyncio.Lock 跨事件循环绑定风险（cron 任务跑在独立 loop 上）
- **证据**：cron job 是同步函数 → `runner.py:135-147` 每次 `asyncio.run()` **新建事件循环**；`token.py:182` 进程单例 TokenStore 的 `_locks`/`_global_lock` 是 **asyncio.Lock**（`token.py:132-136`），Python 3.10+ 原语首次 acquire 绑定 loop，跨 loop 再 acquire 抛 RuntimeError。主 loop（手动触发/msg_poller）与 cron 线程 loop 并发取 token 时即命中。
- **影响**：token single-flight 失效甚至取 token 异常 → 任务 failed。**需实测确认**（依赖 Python 版本与时序）。
- **修复建议**：TokenStore 锁改 `threading.Lock`（fetch 在锁外），或按 (key, loop) 惰性建锁。

### P1-4 跨进程 token 互踢（api 进程 + run_event_worker 进程）
- **证据**：`run_event_worker.py:70` worker 进程内独立 trigger event_consume，持有自己的 token_store 实例（token.py:181-182 注释明示）；两进程各自过期各自 gettoken → 互相顶掉 → 周期性 40014 抖动（有失效缓存重放兜底，contacts.py:172-177）。event_consume 调用量小，实际危害有限。
- **修复建议**：部署约束文档化（event worker 与 api 不同时启 contact-scope 任务），或阶段二 token 下沉 Redis。**需联调确认**是否实际双进程部署。

### P1-5 chatarchive 每轮（每 5 分钟）全量重算当日统计聚合 —— DB 读/写放大热点
- **证据**：`chatarchive.py:473-478` finally 每轮必执行 `_aggregate_stat_daily(db, date.today())`；内部 `635-641` 拉当日全部消息（8.5 万+/日且白天单调增长）逐成员 upsert（674-700）。每 5 分钟一次 = 每天 288 轮 × 8.5 万行扫描。
- **修复建议**：聚合改增量口径（只聚合 `seq > 上次游标` 的新消息并 merge 计数），或节流为 30–60 分钟一次、夜里低峰重算当日全天。

### P2-6 RateLimiter 吞吐被锁内 sleep 钳死在 10 QPS（语义正确但成性能天花板）
- **证据**：`rate_limit.py:30-39`：持锁 sleep 到间距满足 → 请求严格 ≥100ms 间隔（正确防突发），稳态在飞请求数 ≈ 3，吞吐封顶 10 QPS——**与现网观测吻合：stats 3781 次 ≈ 6.3 分钟（实测 6–15 分钟）；38 批群统计 ≈ 8 分钟**。sleep 在锁内且占信号量，等效并发被压低。
- **修复建议**：与 P0-1 一并重构为令牌桶；并发度与速率分离。

### P2-7 逐成员/逐日/逐批串行大循环可并行化
- **证据**：`stats.py:238-274`（3781 次串行单查）、`group_stats.py:136-169`（38 批串行）、`stats_backfill.py:89-111`（180 天逐日串行）。
- **建议**（有界并发，务必先联调确认接口频控）：
  1. stats 逐成员：`asyncio.gather` + `Semaphore(2~3)`，预期 6–15 分钟 → 4–6 分钟；熔断计数需改并发安全；**不要盲目提并发**；
  2. group_stats 批间并行 2：38 批 → ~4 分钟；
  3. backfill 天级并行 2–3：唯一键按 (stat_date, userid) 不相交无行冲突，但**每天独立 Session**（复用 customer_init 的「独立 Session + 主协程串行回写」模式 customer_init.py:240-265,443-511），并行会放大 P0-1，必须先做共享限流；
  4. 二分降级 call_members_with_degrade 为串行设计，**暂不建议并发化降级内部路径**。

### P2-8 统计每行两次同步 DB 往返 + 手动触发路径阻塞主事件循环
- **证据**：`stats.py:291-318`、`group_stats.py:191-221`：每行 select 存在性 → insert/update（同步 SQLAlchemy 跑在协程里）；手动触发 `runner.py:138-141` create_task 挂在 **uvicorn 主 loop** → 2 小时 backfill 期间上百万次同步 DB 调用造成 API 响应毛刺（cron 路径在独立线程 loop 不受影响）。
- **修复建议**：upsert 改 ON DUPLICATE KEY UPDATE（顺带解决 P0-2.3）；手动触发的大任务改独立线程/loop 执行。

### P2-9 无限流器直连 client 清单（低频但零防护）
- `msg_receipt.py:414`（回执轮询，30s tick 最多 200 个逐个 groupmsg/get 无 min_interval）、`routers/tags.py:70`、`routers/transfers.py:98`、`routers/contactway.py:65`。
- **修复建议**：统一注入共享限流器。

### P3-10 小缺陷：contacts 同步成员接口整批失败分支返回值违约
- `contacts.py:466-467`：`return tracker.task`（ORM 对象），函数契约 `-> str`。runner 不消费返回值，无实害，建议改 `return "failed"`。

---

## 3. 并发场景推演（05:00–06:00 重叠窗口 + 手动回填）

| 任务（触发） | client / 限流器 | 出站接口 | 表写入 | 与其他任务冲突点 |
|---|---|---|---|---|
| stats（cron 05:00，6–15min） | StatisticsClient，**独享限流器 10QPS** | get_follow_user_list；92132 逐成员单查（~3781 次） | wecom_stat_daily、wecom_sync_log | 92132 与 member 回填撞；get_follow_user_list 与几乎所有任务撞；05:30 时仍在跑 |
| group_stats（cron 05:30，~8min） | GroupChatClient，**独享 10QPS** | get_follow_user_list；92133 38 批分页 | wecom_group_stat_daily | 92133 与 group 回填撞；与 stats 重叠 ~5–10min |
| customer_delta（每 30min） | ExternalContactClient，**独享 10QPS** | get_follow_user_list；externalcontact/list ×3781；batch/get_by_user | wecom_customer、wecom_customer_follow | **与 customer 全量/事件消费无互斥** |
| chatarchive（每 5min） | MsgAuditClient，**独享 10QPS** | getchatdata、getmedia | wecom_chat_archive_msg、cursor、**每轮全量重算当日统计** | API 侧独立接口族基本无冲突；DB 侧竞争（P1-5） |
| stats_backfill（手动，~2h） | GroupChat/StatisticsClient，**独享 10QPS** | 92132 或 92133 × 180 天 | wecom_stat_daily / wecom_group_stat_daily | **与 stats / group_stats 同接口同表无互斥**（P0-2）；运行在主 loop（P2-8） |
| msg_poller（常驻 30s tick） | GroupMsgClient **无任何限流** | groupmsg/get 等 | 回执表 | 量小但零防护（P2-9） |

**合计峰值**：同一时刻最多 5 个任务各打 10 QPS + poller 无限流；get_follow_user_list 有 5 个调用方、92132/92133 各 2 个调用方。企微侧频控一旦触发，`stats` 的「连续 3 败熔断」最脆弱，最坏后果 = 当日统计整日缺口（可重跑补齐，但无自动补跑）。互斥覆盖面现状：仅 stats↔stats、group_stats↔group_stats、delta↔init——**跨类型同接口的 4 条冲突线全部裸奔**。

---

## 4. 优化路线图（按收益/风险排序）

| # | 改进项 | 涉及文件 | 工作量 | 收益 |
|---|---|---|---|---|
| 1 | **进程级共享限流器（按接口组）**：loop 无关实现（threading.Lock + monotonic），client 默认注入；直连点补注入 | rate_limit.py、runner.py、chatarchive.py、msg_receipt.py、routers/{tags,transfers,contactway}.py | 中 | 消灭 45009 风暴根源，P0-1/P2-6/P2-9 一次解决 |
| 2 | **跨类型互斥表**：stats↔backfill(member)、group_stats↔backfill(group)、{customer,delta,init,event_consume} 整组互斥 | runner.py、routers/wecom_sync.py | 小 | 消灭 P0-2 数据覆盖/误删窗口 |
| 3 | **统计 upsert 改 ON DUPLICATE KEY UPDATE** | stats.py、group_stats.py、（可选）customer_common.py | 小 | P0-2.3/P2-8 部分解决 |
| 4 | **有界并发化**：stats 逐成员 Semaphore(2~3)、group_stats 批间并行 2、backfill 天级并行 2–3（独立 Session 模式）；依赖 #1 先落地 | stats.py、group_stats.py、stats_backfill.py | 中 | stats 6–15min→4–6min；backfill 2h→~45–70min（需联调确认频控） |
| 5 | **TokenStore 跨 loop/跨进程加固**：锁改 threading.Lock；部署约束文档化；阶段二 token 下沉 Redis | token.py、run_event_worker.py | 小 | 消除 P1-3/P1-4 |
| 6 | **chatarchive 当日统计聚合改增量/节流** | chatarchive.py | 小 | 消除 288×8.5 万行/日读放大 |

---

## 5. 查过没问题的点（明确排除）

1. **token 进程内缓存 + single-flight + 双重检查**（token.py:138-165）：同 loop 内正确，提前 600s 刷新，40014/42001 失效缓存重放兜底——同进程并发重复请求 token 不会发生。
2. **call_with_retry 覆盖面**（retry.py）：45009/45033 退避、网络异常重试、auth_error 不重试、token_expired 客户端层重放——分类清晰无遗漏。
3. **call_members_with_degrade 串行正确性**（retry.py:62-112）：串行语义正确；并发化后才需改造。
4. **每任务独立 Session/任务行**：customer_init 的 count_task=False tracker + persist_lock 串行落库设计正确。
5. **门店上溯无每行查库**：_load_dept_index 一次全量 + member_dept_cache。
6. **tracker 写放大**：flush_every=50 批量提交；chatarchive 页级提交——非每行一提交。
7. **长任务崩溃恢复/幂等**：recover_crashed_tasks、覆盖式 upsert 幂等、chatarchive 游标页级原子 + msgid 去重 + 防死循环——**中途重启恢复能力已确认**。
8. **调度防重**：cron 先 has_running_task 再 trigger；路由同型 409；delta 空转互斥跳过。
9. **安全边界**：secret/token 不落日志（httpx 降级、sanitize_errmsg 全链路）。
10. **对象级错误容错**（84061/60111）与 delta 成员 120s 超时隔离——健壮性到位。

**需实测/联调确认**：① P1-3 TokenStore 跨 loop RuntimeError 是否实际出现（Python 版本相关）；② P2-7 并发化前 92132/92133 的实际频控阈值（官方未明示，建议小并发灰度验证）。
