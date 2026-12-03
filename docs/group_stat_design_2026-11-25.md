# 客户群数据统计同步与看板设计（92133）

| 项 | 内容 |
|---|---|
| 文档 | 客户群数据统计（groupchat/statistic）同步引擎与运营看板设计 |
| 版本 | v1.1 · 2026-11-25（v1.1：新增 §7.1 历史数据初始化、§8 看板重写为门店筛选 + 分档权限版） |
| 状态 | **已评审通过（2026-11-25 用户确认，按本文档直接实施）** |
| 官方接口 | 联系客户统计 92132（已上线）/ 群聊数据统计 92133（本文档范围） |
| 依赖模式 | 完全复用 W8 统计同步（app/sync/stats.py）的成熟模式：白名单 → 100 一批 → 成员级降级 → 覆盖式 upsert |

---

## 1. 背景与目标

- 现状：运营数据只覆盖**成员维度**（92132 联系客户统计，W8 已上线），客户群只有存量快照（W6 群列表/详情），**没有任何群维度的运营数据**。
- 目标：接入企微 92133「群聊数据统计」，落库本地、不受 180 天保留限制，并在运营看板补「客户群」维度（群新增/活跃/规模趋势 + 群主排行）。
- 范围外：朋友圈（P 系列，本轮明确不做）；预警规则扩展群指标（暂不做，模型已预留扩展空间）。

## 2. 接口契约（官方口径固化）

### 2.1 按群主聚合 `POST /cgi-bin/externalcontact/groupchat/statistic`

| 请求参数 | 约束 |
|---|---|
| day_begin_time | 必填，当日 0 点时间戳。**取值范围：昨天至前 180 天——拉不到当日数据（T-1 口径，关键坑位）** |
| day_end_time | 可选，默认同 begin（取一天）。窗口 [begin, end] 闭区间，**跨度 ≤30 天** |
| owner_filter.userid_list | 群主列表，**单次 ≤100**（不指定且可见范围 >1000 人报 81017，同群列表坑位） |
| order_by / order_asc | 排序（统计同步无需关心，不做排序依赖） |
| offset / limit | 分页，limit 取值 1~1000，返回 `total` + `next_offset`，`next_offset == total` 取完 |

返回 `items[]`：`owner`（群主 userid）+ `data`：
- `new_chat_cnt` 新增客户群数量
- `chat_total` 截至当天客户群总数
- `chat_has_msg` 截至当天有发过消息的群数量
- `new_member_cnt` 客户群新增群人数
- `member_total` 截至当天群总人数
- `member_has_msg` 截至当天有发过消息的群成员数
- `msg_total` 截至当天群消息总数
- `migrate_trainee_chat_cnt` 新增迁移群数（**仅教培行业返回**，解析容错缺失→0）

权限：客户联系 secret（contact scope），群主须在应用可见范围。

### 2.2 按自然日聚合 `statistic_group_by_day`

**本设计不接入**。理由：每个群有且仅有一个群主，「按群主聚合」逐群主求和即全局日汇总（指标均为可加量，无重复计数），本地 `GROUP BY stat_date` 即可得到日趋势，省一半 API 调用。若后续发现某指标不可加再补接。

## 3. 数据模型

### 3.1 新表 `wecom_group_stat_daily`（迁移 0005）

```
id                BigIntPK 自增
stat_date         Date        统计日期（T-1）
owner_userid      String(64)  群主企微 userid
store_dept_id     BigInteger  群主归属门店本地部门 id（上溯 is_store=1，复用 W8 解析；无 → NULL）
new_chat_cnt      Int         新增客户群数量
chat_total        Int         群总数
chat_has_msg      Int         有消息群数
new_member_cnt    Int         新增群人数
member_total      Int         群总人数
member_has_msg    Int         有消息群成员数
msg_total         Int         群消息总数
migrate_trainee_chat_cnt Int   新增迁移群数（非教培恒 0）
creator/updater/create_time/update_time  同全库审计列
```

- 唯一键 `uk_gsd_date_owner (stat_date, owner_userid)`：幂等可重入，重复拉取覆盖当日（同 `wecom_stat_daily` 口径）。
- 索引：`idx_gsd_store_date (store_dept_id, stat_date)`、`idx_gsd_date (stat_date)`、`idx_gsd_owner (owner_userid)`。
- 不设外键（全库零外键现状）；迁移只做 schema，SQLite 本地由 `create_all` 建表。
- 日趋势（全公司/门店）= `SELECT stat_date, SUM(...) GROUP BY stat_date`，**不建第二张日表**。

## 4. wecom_client 扩展

在 `wecom_client/groupchat.py` 的 `GroupChatClient` 上新增两个方法（不建新类，群统计与群列表同属 contact scope，直接继承 `ExternalContactClient` 的 token/频控/失效重放）：

```python
GROUPCHAT_STATISTIC_PATH = "/cgi-bin/externalcontact/groupchat/statistic"

async def groupchat_statistic(self, owner_userids, day_begin, day_end=None,
                              offset=0, limit=1000) -> dict
```

- 前置强制（超限不出站直接抛 `WeComApiError`，同 W8 `STAT_USERID_LIMIT` 风格）：
  - `owner_userids` 非空且 ≤100；
  - `day_end >= day_begin`、窗口跨度 ≤30 天、秒级时间戳；
  - `limit` 收敛到 1~1000。
- 返回归一：`{"total": int, "next_offset": int|None, "items": [{"owner": ..., "data": {...}}]}`，`items` 对脏数据容错（非 dict 剔除）。
- `data` 缺失字段由同步层解析兜底（`_int_field` 同款），客户端不做字段级补 0。

`statistic_group_by_day` 本期不封装（§2.2）。

## 5. 同步引擎 `app/sync/group_stats.py`

`run_group_stat_sync(db, client, task_id, stat_date=None)`，默认 `stat_date = 今天 - 1 天`（T-1 坑位）。流程镜像 `run_stats_sync`：

1. `get_follow_user_list` → 成员白名单（与 92132 同源；群主 ⊆ 白名单）。失败 → 任务 failed。
2. 白名单按 **100 人一批**（`GROUP_OWNER_LIMIT`）分批。
3. 逐批调 `groupchat_statistic(batch, stat_date 0点)`；带 offset 分页循环直到 `next_offset == total`。
4. **群主级失败隔离**：复用 `call_members_with_degrade`（批失败二分降级到单群主）；群主已离职/不在可见范围（60111 类）→ 跳过不计失败（同 W8）。
5. 门店解析：复用 `stats.py` 的 `_load_dept_index` / `_resolve_store_dept`（抽为公共函数或直接 import，避免复制两份）。
6. upsert `wecom_group_stat_daily`（存在则 diff 更新、无变化记 skip，同 W8 逐行日志）。
7. 收尾状态判定按**批次**成败（`batch_ok/batch_fail`，不能按落库行数——成功批次可能 0 行，W8 踩过的坑）：0 失败 = success、部分 = partial（可重跑覆盖补齐）、全失败 = failed。
8. 对象日志 `object_type = "stat_group"`，`object_key = f"{stat_date}:{owner}"[:64]`。

**注意**：某群主当日无任何群数据时企微**不返回该群主**的行（只返回有数据的群主）——空行是正常现象，不落 0 行，避免污染「有数据群主数」统计。

## 6. 接入点清单

| # | 文件 | 改动 |
|---|---|---|
| 1 | `wecom_client/groupchat.py` | 新增 `groupchat_statistic` + `GROUPCHAT_STATISTIC_PATH` + `GROUP_OWNER_LIMIT = 100` |
| 2 | `app/models.py` | 新增 `WeComGroupStatDaily` |
| 3 | `app/sync/group_stats.py` | 新建，`run_group_stat_sync` |
| 4 | `app/sync/runner.py` | `TASK_TYPES` 增 `"group_stats"`；`_execute` 增分支（复用 `GroupChatClient`，contact scope）；`_resolve_credentials` 的 contact 类型集合纳入 `group_stats` |
| 5 | `app/sync/scheduler.py` | `SYNC_JOBS` 增 `{id: "sync_group_stat_daily", task_type: "group_stats", hour: 5, minute: 30}`（错开 05:00 成员统计） |
| 6 | `app/routers/wecom_sync.py` | 新增手动触发路由 `POST /api/v1/wecom/sync/stats-group`（支持 `stat_date` 历史补拉参数）；新增初始化回填路由 `POST /api/v1/wecom/sync/stats-backfill`（§7.1）；tasks 列表筛选说明补 `group_stats`/`stats_backfill` |
| 6a | `app/routers/groups.py` | `store-options` 改造为 scope 感知（§8.2：DEPT/SELF 档仅返回可见门店） |
| 7 | `app/routers/stats.py` | 新增三个查询端点（§7） |
| 8 | `static/` 前端 | 运营看板加「客户群」页签（§8） |
| 9 | `migrations/versions/0005_group_stat.py` | 建表迁移（revises 0004） |
| 10 | `tests/test_w11_group_stats.py` | 单测（§9） |

## 7. 查询 API（stats.py 扩展，前缀 /api/v1/wecom/stats）

| 端点 | 说明 |
|---|---|
| `GET /group-overview` | 指标卡片：群总数/今日新增群/新增群人数/群消息总数（当日或近 N 日合计）+ 近 N 日趋势序列 |
| `GET /group-trend` | 近 N 天（≤180，受本地数据限制）每日新增群 vs 消息总数序列 + 环比；门店下钻（store_dept_id） |
| `GET /group-owner-rank` | 群主排行（按新增群数/群总数/群人数/消息数排序，分页 + 日期范围） |

行级数据权限（对齐 W4/W8 口径）：`wecom_group_stat_daily.owner_userid ∈ scope.wecom_userids`（admin=ALL / ops_manager=SUB / store_leader=DEPT / 其他=SELF）；门店下钻取可见部门交集。权限点沿用 `wecom:stat:read`（不新增权限点，五角色口径不变）。

### 7.1 历史数据初始化（回填）

> 用户需求（2026-11-25）：92132 成员统计与 92133 群统计**都需要初始化**——企微侧仅保留 180 天，当前库内只有 W8 上线以来的日增量，历史断层必须回填。

**补拉参数与可行性**：两个接口均支持窗口 ≤30 天、保留 180 天。回填采用**逐日窗口 × 分批调用**（begin=end=该日 0 点，与 W8 现行模式一致），不做 30 天大窗口——两个接口的多日窗口返回语义均为「截至 end 当天」的快照口径，拆日才能拿到逐日序列。

| 项 | 92132 成员统计 | 92133 群统计 |
|---|---|---|
| 回填对象 | 成员白名单（100/批） | 群主白名单（100/批） |
| 调用量级 | 180 天 × ⌈成员数/100⌉ 批 | 180 天 × ⌈群主数/100⌉ 批 |
| 幂等 | (stat_date, member_userid) 覆盖 upsert | (stat_date, owner_userid) 覆盖 upsert |
| 断点 | 无需分片断点：全量约几百次调用（分钟级），中断后重跑幂等覆盖即可，不引入 customer_init 式分片 | 同左 |

**接口设计**（wecom_sync.py）：
- `POST /api/v1/wecom/sync/stats-backfill`：body `{object: "member"|"group", days: int=180, end_date: date=昨日}`；建一条总账任务（task_type=`stats_backfill`，remark 记录 object/days/end_date），内部逐日循环调用现有同步函数（复用 `run_stats_sync` / `run_group_stat_sync`，传 stat_date）。
- 逐日循环在任务函数内串行执行；单日失败记对象日志（`object_key=该日`）继续，收尾按失败日数判 success/partial/failed。
- 进度：tracker.add_total 按日累计，前端同步任务页可见进度（复用现有任务列表/SSE）。
- 重复触发防护：同 task_type running 时拒绝（复用 `has_running_task`）。
- 回填完成前，看板端点对「数据起点之前」的日期自然无数据，前端空档不报错。

**⚠️ 92132 粒度待验证（回填前必做）**：官方文档注明「传入多个 userid，则表示获取这些成员**总体**的联系客户数据」，而 W8 现行实现按批传入并按返回行逐成员落库。回填前先用 1 个成员 vs 100 个成员各调一次对比返回行数与 userid 字段：若多人调用确为「总体单行」，则 W8 存量落库口径需要修正（改为逐成员单查或按总体行落库），**此项未拍板前不得执行 92132 回填**（92133 无此问题，官方示例明确按群主逐行返回）。

## 8. 运营看板规划（门店筛选 + 分档权限）

### 8.1 位置与结构

`page-statboard`（运营看板）扩展为双页签：**「成员」**（现有 overview/trend/member-rank/store-loss/loss-detail 原样迁入）+ **「客户群」**（本节新增）。不新建一级菜单，权限点仍为 `wecom:stat:read`（wecom_member 角色无权限，页签不渲染）。

### 8.2 顶部筛选条（两个页签共用）

| 筛选器 | 行为 | 权限约束 |
|---|---|---|
| 门店下拉 | 单选，含「全部门店」；选择后所有指标卡/图表/表格即时刷新 | 选项**按可见域裁剪**（§8.4）；越权门店 id 直接传参也拿不到数据（行级条件取交集兜底） |
| 日期范围 | 近 7 / 30 / 90 天快捷 + 自定义起止（≤180 天，受本地数据起点限制） | 无 |
| 成员下钻（成员页签沿用） | 现有逻辑不变 | 同现有 |

门店选项数据源：现有 `GET /api/v1/wecom/groups/store-options` 需**改造为 scope 感知**——当前返回全部门店（25 家），DEPT/SELF 档应仅返回 `scope.dept_ids` 集合内的门店（None=ALL 档返回全部）；SELF 档用户所在门店无 is_store 节点时下拉仅「全部」。

### 8.3 「客户群」页签内容

| 区块 | 内容 | 数据来源 |
|---|---|---|
| 指标卡 ×5 | 群总数（期末）/ 新增群数（区间+环比）/ 新增群人数（区间+环比）/ 群消息总数（区间）/ 活跃群数（区间内 chat_has_msg 均值） | `/stats/group-overview`（date range + store_dept_id） |
| 趋势图 | 每日新增群数 + 新增群人数（双序列，面积图）；可切「消息总数」序列 | `/stats/group-trend` |
| 门店对比 | 横向条形图：区间内各门店新增群数 / 消息总数（两指标切换），按值降序 | `/stats/group-trend` 携带 group by store（端点返回 store 维度序列） |
| 群主排行表 | 列：群主（通讯录姓名映射）、门店、群总数、新增群、群人数、消息总数；排序切换、分页 | `/stats/group-owner-rank` |

门店对比与门店筛选联动规则：已选门店时对比区隐藏（单门店无对比意义），趋势/指标卡随筛选收窄。

### 8.4 权限矩阵（数据展示分级）

| 角色 | 数据档位 | 门店下拉可选 | 看板可见数据 |
|---|---|---|---|
| admin（系统管理员） | ALL | 全部 25 家门店 | 全公司全部群主 |
| ops_manager（运营经理） | SUB | 可见部门子树内的门店 | 下属成员名下群主 |
| store_leader（店长） | DEPT | **仅本门店，默认锁死本门店**（可看不可换） | 本门店群主 |
| ops_specialist（运营专员） | SELF | 仅本人归属门店（无则仅「全部」） | 仅本人名下群主 |
| viewer（查看者） | SELF | 同上 | 仅本人名下群主 |
| wecom_member | — | 页签整体不渲染 | 无 wecom:stat:read |

实现纪律（`data_scope.py` 唯一注入点）：三个新端点行级条件一律经 `get_visible_scope` + `wecom_group_stat_daily.owner_userid ∈ scope.wecom_userids` 注入（镜像 stats.py `_scoped_stat_stmt`），**禁止路由内自行拼门店条件**；门店参数过滤在行级条件之后叠加，两个条件取交集，天然防越权（传越权门店 id → 交集为空 → 无数据）。store_leader「锁死本门店」为前端交互约束（默认选中且禁用切换），后端仍以 DEPT 可见域为准。

### 8.5 「成员」页签存量改造点

- 现有 trend 的门店下钻选项同步接入 §8.2 的 scope 感知 store-options（替换前端写死来源）。
- 其余不动；回填完成后成员页签趋势历史自然补齐。

## 9. 测试要点（test_w11_group_stats.py，镜像 test_w8_stats.py 风格）

- UNIT-A 客户端前置强制：owner >100 / 窗口 >30 天 / end<begin / 非秒级时间戳 / limit 越界 → 不出站抛错；正常请求体与归一（含 `migrate_trainee_chat_cnt` 缺失容错）。
- UNIT-B 同步流程（mock client）：分页循环（total/next_offset）、100 一批、群主级降级（整批失败二分 → 单群主跳过）、离职跳过不计失败、upsert 幂等（重跑 diff 覆盖）、批次成败状态判定（成功批 0 行不误判 partial→failed）、T-1 默认日期、指定历史日期补拉。
- UNIT-C 行级可见域：owner_userid ∈ scope、门店交集。
- UNIT-D 初始化回填（§7.1）：days/end_date 参数解析与上限钳制、逐日循环调用现有同步函数、单日失败继续（partial）、重复触发拒绝（has_running_task）、task_type=stats_backfill 总账落库。
- UNIT-E store-options scope 感知：ALL 档全量、DEPT/SELF 档仅可见门店、SELF 无门店 → 仅「全部」。

## 10. 实施顺序与发布口径

1. 迁移 0005 → `alembic upgrade head`（业务库；执行前备份）。
2. 后端代码（§6 #1~#7、#10）→ 本地跑通单测。
3. **92132 粒度验证**（§7.1 待确认项）：单成员 vs 多成员对比调用，拍板成员统计回填口径；92133 无此阻塞。
4. 前端静态文件（§6 #8）——静态文件覆盖 current 即生效，无需重启。
5. **发布**：打包 `releases/<时间戳>` 切软链 + 重启 wecom-admin——**须用户当次授权**（硬性约束：不允许擅自重启服务），重启前确认无 running 同步任务（避开定时增量每小时 08/38 分与群全量）。
6. **初始化回填**：发布后手动触发 `stats-backfill`（group 先行，member 视第 3 步拍板结果），逐日 180 天幂等覆盖；跑完与企微后台对账（`wecom_group_stat_daily` 抽查群主与「客户群数据」一致）。
7. 回滚：切回上一 current（0005 迁移保留无害，旧代码不读新表）。

## 11. 验收标准

- [ ] 每日 05:30 自动拉取昨日群统计数据，任务状态 success；群主批次失败时 partial 且可重跑补齐。
- [ ] `wecom_group_stat_daily` 与企微管理后台「客户群数据」按群主抽查一致（T-1 同日对账）。
- [ ] 初始化回填 180 天完成，成员/群两个维度历史趋势在看板无断层；重复执行幂等。
- [ ] 看板「客户群」页签：门店下拉可筛选，指标卡/趋势/门店对比/群主排行随筛选刷新。
- [ ] 分档权限验证：store_leader 仅见本门店且门店下拉锁定；ops_specialist 仅见本人；越权门店 id 传参返回空数据不报错；wecom_member 无页签。
- [ ] store-options 按 scope 裁剪生效（成员页签门店下钻同步受益）。
- [ ] 单测覆盖 §9 全部要点并通过。

## 12. 假设与待确认

1. 群主白名单取 `get_follow_user_list`（与成员统计同源）——若实际群主超出该白名单会漏数据，发布后首次回填时对账确认。
2. **92132 多成员调用粒度**（§7.1 ⚠️）：官方文档「传入多个 userid 返回总体数据」与 W8 现行逐成员落库口径冲突，回填前必须实测拍板；未拍板前成员统计不回填。
3. 群维度预警（如「群 7 日无消息」）本期不做，仅落数据；后续做时复用 alerts 框架扩展指标枚举。
4. `migrate_trainee_chat_cnt` 非教培行业恒 0，落库但前端不展示。
5. store_leader「锁死本门店」是前端交互约束，后端一律以可见域交集为准（防绕过前端直接调接口）。
