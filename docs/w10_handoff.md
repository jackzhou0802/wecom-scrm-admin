# W10 项目任务交接文档

> 生成时间：2026-11-22 19:45 · 生成人：team-lead（齐活林）
> 状态：T1~T4 已交付结项，T5 压测进行中（批量优化实施阶段）

## 一、项目介绍

**项目名称**：企业微信 SCRM 客户运营系统 · W10 规模化改造
**代码位置**：`D:/WorkBuddy/SCRM监控台/wecom-admin/`（FastAPI + SQLAlchemy 2.0 + httpx + cryptography，Python 3.13）
**团队**：software-scrm-w10（齐活林·主理人 / 高见远·架构师 / 寇豆码·工程师 / 严过关·QA）

**业务目标**：系统需承载 **60 万客户联系关系**（约 600 成员 × 1000 客户），原 SQLite 单文件方案无法支撑，W10 完成「MySQL 迁移 + 初始化/增量同步体系」改造。60 万数据为**一次性初始化**，日常运营走 **30 分钟定时增量**（list diff + 差异详情落库）+ 事件回调实时补充。

**关键环境事实**：
- MySQL 8.4.9 本机就绪（Windows 服务 MySQL84，端口 3306）：
  - 业务库 `scrm`、测试库 `scrm_qa`、压测库 `scrm_bench`（均 utf8mb4）
  - 账号 `scrm_app / Scrm2026!App`（三库各自 ALL 权限，无全局建库权限）
  - root 密码 `Scrm2026!Root`
- 设计文档：`docs/w10_design.md`（八章 + 末尾「八、裁决结论」）
- 企微 API 无增量拉取接口 → 官方路线 = change_external_contact 事件回调 + 定时 list diff 兜底；batch/get_by_user（cursor 分页，每页 100）使初始化 API 调用从 60 万次降至 ~6000 次
- 旧 POST /sync/customers 全量接口保留不动

## 二、进度总览

| 任务 | 状态 | 验收 |
|---|---|---|
| 架构设计（高见远） | ✅ 完成 | 设计文档 + 7 项裁决归档 |
| T1 MySQL 迁移 + 后台数据库连接配置页 + 搬迁脚本 | ✅ 交付结项 | QA 验收通过：19 套件 MySQL 全量回归 192/192，零源码 bug |
| T2 初始化分片断点续跑 | ✅ 交付结项 | QA 独立验证通过（resume 语义 / 崩溃恢复 / 共享 upsert 逐列一致） |
| T3 定时增量 list diff | ✅ 交付结项 | QA 独立验证通过（零写库断言 / 失败豁免 / 四方向互斥 409） |
| T4 事件接收端（回调 URL 主路径） | ✅ 交付结项 | QA 独立验证通过（验签三变体 / 并发幂等 / 5s 约束余量 39 倍） |
| **T5 60 万压测** | 🔨 **进行中** | 见第三节 |

**架构要点（T1~T4 交付的系统能力）**：
- 三级连接优先级：env > system_db_config（status=1）> sqlite 兜底；配置表存本地 SQLite 元库与业务库解耦；热切换 v1 = 保存 + 重启生效
- 共享落库层 `app/sync/customer_common.py`：upsert_contact_details / release_stale_follows（全量+显式双模式）/ refresh_customer_tags——全量、初始化、增量、事件四条路径单一落库口径
- 初始化引擎 `app/sync/customer_init.py`：100 成员/片分片、失败重试 2 次指数退避、resume 只重跑非 done 分片、启动期崩溃恢复（running→pending）
- 增量引擎 `app/sync/customer_delta.py`：list diff 三态（新增对 batch 详情 / 解除对软删 / 无变化零写库且 sync_time 不动）、单成员 list 失败豁免防误删
- 事件端 `wecom_client/callback_crypto.py + longconn.py + app/sync/events.py`：验签+AES 解密+receive_id 校验、先落 wecom_event 再回 success（65~124ms）、dedup_key 唯一防重放、change_type 全分派、replay 端点；长连接 SDK 为联调确认占位
- 调度：AsyncIOScheduler 挂 lifespan（增量 30 分钟 interval + W8 stats 每日 05:00 cron + 通讯录 03:00）
- 搬迁脚本 `scripts/migrate_sqlite_to_mysql.py`：拓扑序复制 + 三段校验（行数/抽样/唯一键），DATETIME 毫秒截断到秒防进位

## 三、T5 当前断点（交接重点）

**已完成**：
- 压测基建三件套 `tests/w10_sim/`：mock_wecom.py（内存企微后端：600 成员 + 60 万关系 + cursor 分页 + 频控 + 故障注入）、seed.py（确定性 seed，digest 可重放；unionid 走 EnvelopeCipher 真加密 + HMAC 真盲索引）、run_init_bench.py（init/resume/delta/query/all 五模式 harness）
- 6 万 dry-run 全通：init 665s（标签 N+1 优化后 -50%）、行数对账精确、batch 600 页、delta 0 变化轮 66.8s 零写库、kill -9 续跑不重复不遗漏
- **baseline 已锁定**：MySQL 60 万实测单片 ≈1986s（33 分钟，两片均值），瓶颈 = 逐行 ORM upsert（~5ms/行）+ 每对象一行 wecom_sync_log 审计；**96% 时间在写库，API 拉取仅 ~50s/片**
- 压测期间抓出并修复 3 个真实缺陷：
  1. kill -9 后主任务永久卡 running → 互斥组全 409 死锁（已补 recover_crashed_tasks 启动期崩溃恢复，挂 lifespan startup）
  2. W7 回执 upsert 竞态偶发 500（SAVEPOINT + with_for_update 锁定读修复，双库竞态脚本 4/4）
  3. refresh_customer_tags N+1 查询（分块批量化，行为等价）

**正在进行（寇豆码，恢复指令已下发）**：
落库批量优化——`upsert_contact_details` 逐行 upsert → 分块 bulk（select_many + executemany），幂等 skip/insert/update 判定语义逐行等价为红线。QA 审查已通过（9 点行为等价红线清单逐条对照），4 项实施确认点：
1. add_way 聚合内存计算明确保留
2. follow update 分支 member_id 仅空时补（`frow.member_id or member_map[uid]`），skip 分支不触发补全
3. 占位行预建在脏数据边缘场景（follow 行存在但 member 无行）会多建占位——允许，交付报告备案
4. tuple in_ 双方言渲染由三重回归覆盖，任一 dialect 报错打回

**已裁决事项（接手者必知）**：
1. **shard 并发不做**——60 万仅一次性初始化，不为省半小时引入永久并发复杂度（用户已确认）
2. sqlite 60 万轮降级为「6 万实测 + 外推标注」，MySQL 实测为准
3. 优化目标 init ≤30 分钟；若仍超标如实呈现，不做第二轮优化
4. 压测库 = scrm_bench（seed 代码级拒绝写 scrm/scrm_qa 防误伤）；scrm_app 无全局建库权限，scrm_bench 已由 lead 手动建好
5. **长跑压测必须在回合内阻塞等待全程**——后台 Bash 任务随回合结束被系统清理（已踩过两次坑）
6. 套件判定以报告文件「失败 0」为准（沙箱 safe-delete 偶拦 db unlink，exit code 噪音）

## 四、剩余工作（按序）

1. **工程师完成优化链路**：bulk 实施 → 三重回归（W4/W5/W10 套件双库）→ 6 万 dry-run 对账 + 幂等重跑全 skip → 60 万 MySQL 全序重跑（scrm_bench：init → kill -9 resume [--kill-shard 1] → delta → query P95）→ 双库对照报告（baseline 1986s/片 vs 优化后实测）
2. **QA 最终独立验证**：对账（60 万 follow / 45 万 customer，含软删/NULL 口径）+ 并发幂等复跑 + kill -9 收敛 + P95 口径审查 → T5 验收结论
3. **W10 结项汇报**（team-lead 执行）：实测指标汇总、本包修复清单（累计 6 个真实缺陷均由压测/审查抓出）、遗留项、用户操作指引
4. **用户操作项**：业务库 scrm 数据已搬迁完成（27 表校验全过），待在「系统管理 → 数据库连接」页激活并重启：
   `mysql+pymysql://scrm_app:Scrm2026!App@127.0.0.1:3306/scrm?charset=utf8mb4`
   （或启动时设 DATABASE_URL 环境变量；SQLite 原库保留作回退兜底，备份在 `data/scrm_backup_20261122.db`）

## 五、遗留风险与后续建议

| 项 | 说明 | 建议 |
|---|---|---|
| 长连接 EventReceiver | 设计占位（NotImplementedError），适配层已隔离 | 企微长连接 SDK 联调确认后实现，切 EventReceiver 实现 |
| receive_id 校验 | 生产环境需配置真实 corp_id 才生效 | 生产部署检查项 |
| 事件端点无登录鉴权 | 企微协议约束，安全靠验签+解密+receive_id 三层 | 生产部署暴露公网前复查 |
| wecom_sync_log 写放大 | 每对象一行审计，60 万初始化产生 ~20 万行 | 观察表膨胀，必要时归档策略 |
| mysql LIKE 大小写 | collation utf8mb4_unicode_ci 大小写不敏感，与 sqlite 行为有差 | QA 断言已双库一致，业务无感知 |
| 优化不达标兜底 | 若 bulk 后 init 仍 >30 分钟 | 如实呈现实测，附下一步建议（如 shard 并发、审计采样） |

## 六、关键文件索引

| 文件 | 说明 |
|---|---|
| `docs/w10_design.md` | 架构设计 + 裁决结论（含 §1.3 初始化 / §1.5 增量 / §1.6 事件 / §3.1 DDL） |
| `app/sync/customer_common.py` | 共享落库层（四路径单一口径） |
| `app/sync/customer_init.py` / `customer_delta.py` / `events.py` | 初始化 / 增量 / 事件消费引擎 |
| `app/sync/runner.py` / `scheduler.py` | 任务壳 + 互斥组 + 调度注册 |
| `app/db.py` | 三级连接优先级 + build_engine_from_config |
| `wecom_client/callback_crypto.py` / `longconn.py` | 回调加解密 / EventReceiver 适配层 |
| `scripts/migrate_sqlite_to_mysql.py` | 存量搬迁（已对 scrm 执行成功） |
| `scripts/verify_receipt_race.py` | 回执竞态时序验证脚本 |
| `tests/w10_sim/` | 压测基建三件套 |
| `tests/test_w10_*.py` | 工程师自测套件（mysql_eng / init / delta / events） |
| `tests/qa_w10_*.py` | QA 独立验证脚本（t2_t3_verify / t4_verify） |
| `tests/_qa_db_hook.py` | QA 双库抽象层（占位符方言转换） |
| `tests/qa_logs/` | 回归与压测日志、报告文件 |
