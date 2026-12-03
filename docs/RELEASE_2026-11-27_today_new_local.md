# RELEASE 2026-11-27 · 看板「今日新增」卡片改读本地实时口径

| 项 | 内容 |
|---|---|
| 版本目录 | `releases/20261127-0830`（current 符号链接指向） |
| 上线时间 | 2026-11-27 08:29:28（`ln -sfn` + `systemctl restart`，用户当次授权） |
| 分支 / 提交 | `feat/today-new-local` @ c1cdf19（dual 工作区，基线 = 线上 2135 全量） |
| 数据库迁移 | 无（alembic 停留 0006） |
| 上一版 | `releases/20261126-2135` |
| 回滚 | `ln -sfn /opt/apps/wecom-admin/releases/20261126-2135 /opt/apps/wecom-admin/current && systemctl restart wecom-admin`（重启需授权） |

## 1. 背景

企业微信「联系客户统计」（`get_user_behavior_data`，92132）**只能查到前一天**，日内「今日新增 / 今日流失」
两张卡片没有官方值，2135 版起显示「待更新」并改展示昨日口径。

用户同步走的 92994（批量获取客户详情 `externalcontact/batch/get_by_user`）返回每条跟进关系的
`follow_info.create_time`，由客户增量（每 30 分钟）持续写入本地 `wecom_customer_follow.add_time`。
按该字段统计的日新增与官方数几乎一致（11-23：581 / 587；11-24：661 / 664；11-25：553 / 553；
11-26：677 / 683）。

用户决定：**流失保持官方口径（只有前一天的），仅「今日新增」改读本地实时数据。**

流失不做本地口径的依据：`batch/get_by_user` 只返回仍有效的跟进关系、没有删除时间，本地只能按
「增量同步发现关系消失」近似。11-26 实测本地检测到解除 16 条 vs 官方流失 133，不是同一口径。

## 2. 改动（5 个文件）

| 文件 | 改动 |
|---|---|
| `app/routers/stats.py` | 新增 `_today_new_local(db, scope, today)`：统计 `add_time ∈ [今日 0 点, 明日 0 点)` 的跟进关系行数（客户 × 跟进成员，不去重；不按 `status` 过滤；套 `apply_follow_member_scope` 行级可见域）+ 最近一次 success/partial 的 `customer_delta` 任务 `end_time`；`overview` 新增 `today_new_local / today_new_sync_time / mom_new_local` |
| `app/schemas.py` | `StatOverviewResponse` 新增上述 3 个可选字段（旧前端 / 第三方调用不受影响） |
| `static/js/admin.js` | 「今日新增」卡片优先展示 `today_new_local`，副行「本地实时（更新至 HH:MM）· 较昨日全天 N +x%」；后端无该字段时回退原逻辑。流失卡片不变 |
| `static/index.html` | 前端版本号 `20261126e` → `20261126f` |
| `tests/test_w8_stats.py` | E2E-3 新增本地口径断言（临时插入 2 条 `add_time=今日` 的行，覆盖 admin / self / sub / dept 四档可见域，finally 清理）+ 前端关键元素检查 |

口径说明：`mom_new_local` = 本地今日（进行中）vs 官方昨日（全天），卡片文案标注「昨日全天」。

未改动：门店流失表的今日列、`/trend` 今日点（仍为 0，遗留项）、流失卡片、累计流失。

## 3. 验证

| 项目 | 结果 |
|---|---|
| W8 统计测试 | 21 PASS / 0 FAIL |
| 成员跳过测试 | 19 PASS / 0 FAIL |
| 独立 QA（`test_w8_qa.py`） | 8 过 / 3 败（E4/E5/E8 为既有遗留失败，与基线一致） |
| 前端渲染冒烟（node，5 场景） | 全过（线上常态、昨日为 0、旧后端未出数、旧后端已出数、无同步时间） |
| 发布前基线比对 | 线上 `app / wecom_client / static / migrations` 与分支基线 4474134 去换行符后完全一致 |
| 待命目录核对 | 与 current 差异恰为 5 个文件；3 个 py 文件 AST 通过 |
| 服务器实跑新查询 | `_today_new_local` = 1，`sync_time` = 08:13:32，耗时 0.053s |

## 4. 发布过程

- 待命：`cp -aL current/.` → `install -o svc-wecom -m 644` 叠加 5 个文件（LF）→ 清 `__pycache__` → `diff -rq` 核对。
- 第一次执行预检即中止、**线上无任何改动**：预检 SQL 写了不存在的列
  `wecom_customer_init_task.object_type`，查询报错触发「失败即中止」。修正后第二次执行通过。
- 08:29:28 预检运行中任务 0 行 → 切换 → 重启。

## 5. 上线后

- 服务 active（MainPID 105665），`/healthz` 200（4ms），首页版本号 `20261126f` ×2，重启后日志 0 错误。
- 08:29:31 定时调度重新挂载：通讯录 03:00、成员统计 05:00、群统计 05:30、客户增量每 30 分钟、会话存档每 5 分钟。
- 未登录访问 `overview` 返回 401（鉴权未受影响）。

## 6. 顺带复核：11-27 05:00 统计定时任务（2135 后首次自动运行）

- 任务 #567：`stats` / cron / success，05:00:00 → 05:25:34，7560 / 7560（= 3780 成员 × 2 天），0 失败。
- `wecom_stat_daily`：11-25 → 3780 行，新增 553 / 流失 595；11-26 → 3780 行，新增 683 / 流失 133，
  行 `update_time` 落在 05:09 ~ 05:22。**定时任务已按 [T-2, T-1] 正确拉取并入库。**
- 其余定时：通讯录 #538（03:00，4549 / 4549）、群统计 #575（05:30，3780 / 3780）均 success；
  客户增量整夜每 30 分钟一轮，全部 success（每轮约 13 分钟）。

## 7. 已知遗留

- 趋势图最后一个点（今日）在数据未出时仍画成 0；门店流失表的今日新增 / 今日流失列仍显示「待更新」。
- 本地「解除关系」与官方流失不是同一口径（11-26：16 vs 133），流失明细 / 本地流失数不可当官方流失用。
- 独立 QA E4 旧「100 人分批」断言未重写。
