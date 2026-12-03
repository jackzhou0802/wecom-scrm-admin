# 开发交接文档：客户群数据统计（92133）+ 运营看板改造

| 项 | 内容 |
|---|---|
| 文档用途 | 开发团队实施交接（产品方案与原型已评审通过，按此直接开工） |
| 交接日期 | 2026-11-25 |
| 项目 | SCRM 监控台（wecom-admin） |
| 需求提出人 | 产品（2026-11-25 拍板：① 接入 92133；② 历史数据初始化回填；③ 看板门店筛选 + 分档权限） |
| 权威设计文档 | `wecom-admin/docs/group_stat_design_2026-11-25.md`（v1.1，**已评审通过**，字段/接口/流程以它为准，本文档是执行导读） |
| 视觉基准原型 | `wecom-admin/docs/demo_group_stat_dashboard.html`（单文件假数据演示页，**前端视觉与交互的唯一基准**） |
| 明确排除 | 朋友圈（P-01～P-03）本轮**不做**；群维度预警本期不做（仅落数据） |

---

## 1. 项目背景（一句话版）

当前系统运营数据只覆盖**成员维度**（92132 联系客户统计，W8 已上线），客户群只有存量快照（W6 群列表/详情），没有群维度的运营数据。本期接入企微 92133「群聊数据统计」，落库本地（突破企微 180 天保留限制），并在运营看板新增「客户群」页签（指标卡/趋势/门店对比/群主排行），同时完成两项历史欠账：**180 天数据回填**与**看板分档数据权限**。

- 官方接口：https://developer.work.weixin.qq.com/document/path/92133
- 参照实现（必须先读懂再动手）：`wecom_client/statistics.py` + `app/sync/stats.py`（W8，成熟模式照抄）+ `app/data_scope.py`（权限唯一注入点）

## 2. 硬性约束与红线（开发/发布必读）

1. **禁止擅自重启服务器服务**（172.29.107.83，wecom-admin.service）。后端改动打包到 `releases/<时间戳>` 待命，**重启必须产品当次授权**；重启前查 `wecom_sync_task` 无 running 任务，避开定时增量（每小时 08/38 分）与群全量同步。
2. **静态文件（static/ 下）覆盖 current 即生效，无需重启**——前端可以先发后端。
3. 发布前先到服务器 `releases/` 目录确认当前 current 基线目录名（此前记录未核实），**以 current 为底、只叠加本次改动文件**构建发布包。
4. 92133 接口三个硬限制：**day_begin_time 只能取「昨天至前 180 天」**（拉不到当日 → 定时任务必须 T-1 口径）；**单次群主 ≤100**；**窗口跨度 ≤30 天**。前置校验超限不出站。
5. 数据库变更仅限新增表 `wecom_group_stat_daily`（迁移 0005），**不改既有表**；迁移回滚保留无害（旧代码不读新表）。

## 3. 任务分解（WBS，建议按序执行）

> 依赖关系：T1→T2→T3 串行；T4/T5/T6 依赖 T3；T8 依赖 T6；T9 伴随 T2~T7；T10 独立（需线上环境，回填前必做）。

| # | 任务 | 内容摘要 | 涉及文件 | 对应设计章节 |
|---|---|---|---|---|
| T1 | 建表迁移 | `0005_group_stat.py`（revises 0004），表结构/唯一键/索引按设计 §3.1；本地 SQLite 由 create_all 建表 | `migrations/versions/0005_group_stat.py` | §3 |
| T2 | 企微客户端封装 | `GroupChatClient.groupchat_statistic()`：前置强制（≤100 人/≤30 天/秒级时间戳/limit 1~1000）+ 返回归一（total/next_offset/items，脏数据剔除，migrate_trainee_chat_cnt 缺失容错→0） | `wecom_client/groupchat.py` | §4 |
| T3 | 同步引擎 | `run_group_stat_sync()`：白名单（get_follow_user_list）→ 100/批 → offset 分页 → **群主级失败隔离（复用 call_members_with_degrade 二分降级，离职跳过不计失败）** → 门店上溯（复用 stats.py 的 _load_dept_index/_resolve_store_dept，import 不复制）→ 覆盖式 upsert → 按批次成败判定收尾 | `app/sync/group_stats.py`（新建） | §5 |
| T4 | 调度接入 | TASK_TYPES 增 `group_stats`；_execute 分支（contact scope，复用 GroupChatClient）；_resolve_credentials 纳入；定时任务 05:30（错开 05:00 成员统计） | `app/sync/runner.py`、`app/sync/scheduler.py` | §6 #4/#5 |
| T5 | 触发路由 | `POST /api/v1/wecom/sync/stats-group`（支持 stat_date 历史补拉）；`POST /api/v1/wecom/sync/stats-backfill`（回填总控，见 §5 本文）；tasks 筛选说明补新 task_type | `app/routers/wecom_sync.py` | §6 #6、§7.1 |
| T6 | 查询端点 | `GET /group-overview`（指标卡）、`/group-trend`（日趋势 + 门店维度序列）、`/group-owner-rank`（排行，分页排序）；行级权限一律经 get_visible_scope 注入 owner_userid ∈ scope.wecom_userids，门店参数叠加取交集，**禁止路由内自拼门店条件** | `app/routers/stats.py` | §7、§8.4 |
| T7 | store-options 改造 | `GET /groups/store-options` 改 scope 感知：ALL 档返回全部，DEPT/SELF 档仅返回可见门店（None=ALL）；SELF 无门店 → 仅「全部」 | `app/routers/groups.py` | §8.2 |
| T8 | 前端看板 | 运营看板 page-statboard 扩双页签（成员存量原样迁入 + 客户群新增）；客户群页签四区块按原型实现；门店下拉 scope 感知、store_leader 锁定本门店（前端交互约束，后端交集兜底）；静态文件即改即生效 | `static/index.html`、`static/js/admin.js`（如需 CSS 则 admin.css） | §8、原型页 |
| T9 | 单元测试 | test_w11_group_stats.py 覆盖 UNIT-A~E（客户端前置 / 同步流程 / 行级可见域 / 回填 / store-options），镜像 test_w8_stats.py 风格 | `tests/test_w11_group_stats.py` | §9 |
| T10 | 92132 粒度验证 | **回填阻塞项，需线上环境**：单成员 vs 多成员各调一次 92132，对比返回行数与 userid 字段；多人调用若为「总体单行」则 W8 存量落库口径需修正。**结论未出前不执行 92132 回填**（92133 无此阻塞） | 只读验证 + 结论文档 | §7.1 ⚠️ |

## 4. 数据回填（stats-backfill）实施要点

- 触发接口：`POST /api/v1/wecom/sync/stats-backfill`，body `{object: "member"|"group", days: int=180, end_date: date=昨日}`；建一条 task_type=`stats_backfill` 总账任务，remark 记参数。
- 逐日循环（begin=end=该日 0 点）串行调用现有同步函数（复用 run_stats_sync / run_group_stat_sync 传 stat_date）；**不引入分片断点**——全量约几百次调用分钟级，中断重跑幂等覆盖即可。
- 单日失败记对象日志继续；收尾按失败日数判 success/partial/failed。tracker.add_total 按日累计，前端任务页可见进度。
- 重复触发防护：同 task_type running 时拒绝（复用 has_running_task）。
- 上线后执行顺序：**group 先行**（无阻塞）→ member 等 T10 拍板 → 跑完与企微后台「客户群数据」对账。

## 5. 关键技术坑位清单（Top 6，全部已写入设计文档）

1. **T-1 坑位**：92133 按群主聚合拉不到当日数据，定时任务与回填 end_date 一律对齐昨日。
2. **成功批 0 行**：某群主当日无群数据时企微不返回该群主行——空行是正常现象，不落 0 行；收尾状态判定按批次成败，不能按落库行数（W8 踩过的坑）。
3. **81017 群主超限**：单次 ≤100 人，前置校验不出站。
4. **statistic_group_by_day 不接**：每群唯一群主，按群主求和即可加出日趋势，省一半调用；仅当发现某指标不可加时再补。
5. **越权双保险**：前端锁下拉只是交互约束；后端「行级 owner ∈ 可见成员 ∩ 所选门店」取交集，越权门店 id 传参只会拿到空数据不报错。
6. **任务表列名**：`wecom_sync_task` 时间列是 `start_time/end_time`；服务器查库走应用 venv + SQLAlchemy 读 DATABASE_URL（mysql 命令行无凭据）。

## 6. 验收标准（QA 清单，照搬设计 §11）

- [ ] 每日 05:30 自动拉取昨日群统计数据，任务 success；批次失败时 partial 且可重跑补齐。
- [ ] `wecom_group_stat_daily` 与企微后台「客户群数据」按群主抽查一致（T-1 同日对账）。
- [ ] 回填 180 天完成，两个维度历史趋势无断层；重复执行幂等。
- [ ] 看板「客户群」页签：门店筛选联动指标卡/趋势/门店对比/群主排行。
- [ ] 分档权限：store_leader 仅见本门店且下拉锁定；ops_specialist 仅见本人；越权门店 id 返回空数据不报错；wecom_member 无页签。
- [ ] store-options 按 scope 裁剪（成员页签门店下钻同步受益）。
- [ ] 单测 UNIT-A~E 全过。

## 7. 待拍板 / 风险项（开工前同步给产品）

| # | 事项 | 说明 | 影响 |
|---|---|---|---|
| R1 | 92132 多成员调用粒度 | 官方文档「多 userid 返回总体数据」与 W8 现行逐成员落库矛盾，T10 实测拍板 | 阻塞 member 回填，不阻塞其余全部任务 |
| R2 | 群主白名单覆盖度 | 群主取 get_follow_user_list（与 92132 同源），若实际群主超出会漏数据 | 首次回填时对账确认 |
| R3 | 发布重启授权 | 后端上线需产品当次授权重启窗口 | 前端部分可先行交付 |
| R4 | 服务器 current 基线 | 发布前先核实 releases/ 最新 current 目录名 | 构建发布包的前提 |

## 8. 交付物与参考文件索引

| 文件 | 用途 |
|---|---|
| `docs/group_stat_design_2026-11-25.md` | 权威设计文档 v1.1（已评审通过） |
| `docs/demo_group_stat_dashboard.html` | 视觉/交互唯一基准原型（内含 5 角色权限视角切换演示） |
| `docs/feature_gap_analysis_2026-11-25.md` | 功能差距盘点背景（本期需求的来源） |
| `app/sync/stats.py`、`wecom_client/statistics.py` | W8 参照实现（模式照抄对象） |
| `app/data_scope.py` | 数据权限唯一注入点（禁止绕过） |
| `tests/test_w8_stats.py` | 单测风格镜像对象 |
| `docs/fix_member_skip_2026-11-25.md`、`docs/RELEASE_2026-11-25.md` | 近期发布与坑位记录（失败隔离/脏字节背景） |
