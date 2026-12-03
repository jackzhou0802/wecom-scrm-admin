# 朋友圈门店日报 + 完整口径预警 —— 交接文档

> 交接日期：2026-11-30｜分支：`feat/moment-alert-dashboard`
> 交接对象：开发团队｜状态：**需求已定稿，部分代码已提交未发布，待继续开发后统一发布**
> 配套文档：`docs/PRD_2026-12-01_moment_store_daily.md`（PRD）、
> `docs/RELEASE_2026-11-30_moment_alert_dashboard.md`（已提交功能发布说明）

---

## 0. 一分钟摘要

把 WorkBuddy「朋友圈日报每日刷新与大屏更新」自动化**只搬「数据获取方式」**，产品化为 wecom-admin 站内功能：

- **数据获取**（照抄参考任务口径）：每日 08:50 拉昨日，`get_moment_list → get_moment_task → 逐成员(get_moment_customer_list 可见 / get_moment_send_result 送达 / get_moment_comments 评论点赞) → 按成员归属门店聚合` → 落 MySQL。
- **产物重构**（不搬智能表格/离线大屏/群发/发送日志）：门店×日期聚合表 + 独立看板页 + 完整口径三规则预警 + 朋友圈列表汇总卡片。

**当前进度**：代理口径预警已实现并提交（`76ed252`，未发布）；本期要把它**升级为完整口径**并**新增门店日报看板**——这两块**尚未开发**。

---

## 1. 版本状态与边界（务必先读，避免回头踩坑）

### 1.1 分支与提交

| 项 | 内容 |
|---|---|
| 分支 | `feat/moment-alert-dashboard`（worktree `wecom-admin-moment-alert`） |
| 基线 | `feat/alert-center @7d7f348`（= 线上现状 20261130-1415 操作预警独立页） |
| HEAD | `76ed252`（已提交，**未发布**） |
| 工作区 | 仅有未跟踪文件 `docs/PRD_2026-12-01_moment_store_daily.md`（本次交接产物，待一并提交） |

### 1.2 已做（`76ed252` 提交内容）——**代码已写完，测试已过**

| 模块 | 内容 |
|---|---|
| `app/moment_alerts.py` | **代理口径**预警引擎（publish_low / reach_drop / reach_spike） |
| `migrations/versions/0010_moment_alert_store.py` | 新表 `wecom_moment_task_store`（任务↔门店）、`wecom_moment_alert`（预警记录） |
| `app/models.py` / `app/schemas.py` | 两表 ORM + MomentTaskItem 扩展、MomentListSummary、MomentAlert* |
| `app/routers/moments.py` | 列表进详情数据+summary+门店列+门店筛选；行级 `_store_hit_cond`；/alerts、/evaluate-alerts、/alerts/{id}/ack |
| `app/sync/scheduler.py` | `register_moment_alert_job`（每日 08:50） |
| `app/main.py` | 挂载定时任务 + `bootstrap_moment_store_backfill()` 启动幂等回填 |
| `static/index.html`/`admin.js` | 朋友圈页内嵌预警区块、门店下拉、新列；版本 20261130r |
| `tests/test_w19_moment_alert.py` | W19 36/36、W18 回归 15/15（服务器 QA 库通过） |

### 1.3 待做（本期开发目标，按 PRD 执行）——**尚未开工**

1. **新增数据拉取模块** `app/sync/moment_display.py`：五阶段拉取（`get_moment_customer_list`、`get_moment_comments` 的 client 方法已存在，仅需接线）+ 门店×日聚合 + upsert。
2. **新增模型/迁移 0011**：`wecom_moment_store_daily`（门店×日聚合）、`wecom_moment_store_daily_task`（同步台账）。
3. **看板接口** `GET /api/v1/wecom/stats/store-moment-daily`（对齐现有 `store-daily`）。
4. **预警口径升级**：`moment_alerts.py` 从代理口径 → 完整口径（数据源改门店日报表；三规则口径见 §4）。
5. **看板页** `page-momentdaily` + 菜单项 + 朋友圈列表汇总卡片（版本 20261201a）。
6. **测试 W20** + 回归；发布。

---

## 2. 需求来源与关键决策（已定稿，勿再返工）

用户原始诉求：朋友圈数据增加预警分析，详情数据进主列表做看板，加门店列控权限与筛选，支持模糊/下拉查询；定时任务参考 WorkBuddy 现有自动化。

| 决策点 | 结论（用户拍板） |
|---|---|
| 参考对象 | WorkBuddy「朋友圈日报每日刷新与大屏更新」（`C:\Users\Jack\WorkBuddy\2026-11-10-14-07-54\moment_daily\`） |
| 搬什么 | **仅数据获取方式**（取数口径），不搬产物 |
| 数据落库 | 仅门店×日期聚合表（不存逐成员×逐条明细） |
| 预警口径 | **完整口径**（升级自代理口径，数值可直接对照参考任务） |
| 看板形态 | 独立门店日报看板 + 朋友圈列表汇总卡片（两者都要） |
| 定时节奏 | 每日 08:50 拉昨日 |
| 历史回填 | 不回填（趋势自上线日起积累） |
| 表格/大屏/群发 | 全停，看板替代 |

---

## 3. 数据获取方式（照抄参考任务 `moment_pipeline.py`）

参考任务五阶段（开发时逐阶段复刻，适配项目已有 client）：

| 阶段 | 参考接口 | 本项目现状 |
|---|---|---|
| list | `get_moment_list`（filter_type=2 企业+个人） | 已有（回执 `moment_receipt.py`，filter_type=0 近 30 天，需补 filter_type=2 口径） |
| task | `get_moment_task` 展开成员 | 已有（`moment_receipt.py` 阶段 B） |
| reach | `get_moment_customer_list`（可见） | **缺，需新增调用** |
| | `get_moment_send_result`（送达） | 已有 |
| | `get_moment_comments`（评论+点赞） | **缺，需新增调用** |
| agg | 成员→门店（部门上溯 `is_store=1`）→ 按门店×日聚合 | 复用 `_member_store_depts` |

**12 项指标**（与参考任务字段完全一致）：个人发表条数、企业发表条数(曝光)、发表员工数、客户可见人次、企业/个人客户可见人次、客户送达人次、客户未送达人次、评论数、点赞数；另有「送达率(%)」「触达较前7日变化(%)」为**派生列**（实时算，不入库）。

**注意（口径契约）**：
- 企业发表（create_type=0）有完整可见/送达链路；个人发表（create_type=1）按 creator 单成员估算（参考任务同口径）。
- 评论/点赞对已删除朋友圈可能返回空，按 0 计。
- `get_moment_customer_list` 数据保留约 30 天（不回填历史的原因）。

---

## 4. 完整口径预警（三规则，数据源 = 门店日报表；口径已按参考任务对齐并经用户 2026-11-30 裁决）

| rule_code | 规则 | 触发条件 | 维度 |
|---|---|---|---|
| 送达率偏低 | deliver_rate_low | **企业发表条数(曝光)>0** 且 可见>0 且 送达/可见 < 70%（纯个人发表日不触发，参考 `warn_calc.py:85` 同口径） | 门店×日 |
| 触达骤降 | reach_drop | 当日可见 ≤ 前7个有数据日均值×40%（**均值剔除 0 值日**，参考 `warn_calc.py:69`；「前7日」=该店前 7 个有数据日期），且均值≥100 | 门店×日 |
| 触达大增 | reach_spike | 当日可见 ≥ 前7日均值×4，且均值≥1000 | 门店×日 |

- **大增与骤降互斥**（大增优先，elif 结构）；送达率偏低可与任一叠加（参考任务同口径）。
- 阈值环境变量 `SCRM_MOMENT_ALERT_*` 可调；同规则同日同门店去重首评固化（复用已建 `wecom_moment_alert` 表，`moment_task_id=0` 门店级哨兵）。
- 评估时机：每日 08:50 拉取落库后**紧接评估**（同一定时任务顺序执行）。
- **未归属成员**（部门上溯无 is_store=1 命中）：不落门店日报表，台账 remark 记 unassigned 计数；reach 缺失任务只记 missing_personal/missing_corp 计数不补条数。
- **client 层无需新增接口**：`wecom_client/moment.py:330 get_moment_customer_list`、`:394 get_moment_comments` 已存在（原注释「预留不调用」），本期仅接线。

---

## 5. 数据模型（新建，迁移 0011）

### 5.1 `wecom_moment_store_daily`（门店×日聚合）
`stat_date / store_dept_id / personal_cnt / corp_cnt / sender_cnt / visible_cnt / corp_visible / personal_visible / delivered_cnt / undelivered_cnt / comment_cnt / like_cnt / api_calls / source / create_time / update_time`
- 唯一约束 `(stat_date, store_dept_id)`；索引 `(store_dept_id, stat_date)`；upsert 幂等。

### 5.2 `wecom_moment_store_daily_task`（同步台账）
复用 `wecom_sync_task` 同构：`stat_date / status / total / success / fail / start_time / end_time / remark`。用于「任务 success ≠ 有数据」落库行数佐证。

---

## 6. 产品呈现（紧密结合现有产品，复用资产见 PRD §5.0）

### 6.1 菜单
`admin.js:129` `MODULES.stat.subs` 增 `{page:"momentdaily", name:"朋友圈门店日报", perm:"wecom:stat:read"}`；`index.html` 增 `page-momentdaily` section。**无新增权限点、无 DYN_PAGES 动态店页**。

### 6.2 看板页 `page-momentdaily`（结构照 `page-operlog` 三卡范式）
1. 标题卡 + 「立即同步昨日」按钮（同 `btn-oper-sync`）
2. 区间 chip（复用 `page-stores` chip）+ 门店下拉（`store-options?for_menu=1`）
3. 12 指标卡（复用 `page-stores` kpi-grid）
4. 趋势卡（可见/送达双线 + 送达率折线）
5. 预警区块（复用 `page-operalert` 交互）
6. 明细表（分页 + CSV 导出，同 `page-operlog`）

### 6.3 朋友圈列表汇总卡片
`GET /api/v1/wecom/moments` 响应补 summary（平均发表率/送达率/触达变化 + 命中预警计数）；任务行 ⚠ 角标。

---

## 7. 接口契约（对齐现有 store-daily）

- `GET /api/v1/wecom/stats/store-moment-daily`：入参 `store_dept_id? / start_date / end_date(≤366天) / page / page_size`；出参 `summary(12指标合计+等长环比+today_data_ready) / trend / items / warnings`。权限 `wecom:stat:read`，行级 `_visible_store_ids` + `_store_guard` 越权恒空。
- `POST /api/v1/wecom/moments/sync-store-daily`：手动补拉（默认昨日），幂等。

---

## 8. 开发清单（M1→M4，含验收要点）

| 里程碑 | 产出 | 验收 |
|---|---|---|
| M1 后端 | `app/sync/moment_display.py`、模型、迁移 0011、看板接口、预警口径升级、定时任务 | py_compile 过；upsert 幂等；落库行数佐证 |
| M2 前端 | `page-momentdaily` + 菜单 + 列表汇总卡片（20261201a） | `node --check` 过；门店下拉 scope 感知；越权恒空 |
| M3 测试 | W20 新增 + W18/W19 回归 | 服务器 QA 库全绿 |
| M4 发布 | release | 迁移带保护执行 + 授权重启 + 冒烟 |

---

## 9. 验收标准（关键 AC 摘录）

- 门店日报表 `(stat_date, store_dept_id)` 唯一，重跑不新增行只覆盖。
- 送达率偏低 = 企业发表条数>0 且 可见>0 且 送达/可见<70%；触达骤降 = 可见≤前7日均值×40%（**均值剔除 0 值日**）且均值≥100；触达大增 = 可见≥前7日均值×4 且均值≥1000；大增/骤降互斥（大增优先）。
- 同规则同日同门店去重，首评固化。
- 越权门店查询恒空；店长下拉仅本店；成员仅归属门店。
- external_userid 只计数不存明细（无 PII）。

---

## 10. 发布与回滚

- **发布**：以服务器 current 为底 + 叠加变更 + 迁移 0011 带保护执行（先确认无 running 同步任务）→ 切 current → **授权重启**（本项目铁律：重启需用户当次明确授权）→ 验证定时任务注册 + 门店日报落库。
- **回滚**：切回 `releases/20261130-1415` + 重启；新建表保留无害。

---

## 11. 遗留与风险提示

1. 企微展示接口数据保留约 30 天，历史不可补，趋势自上线日起增长（已与用户确认）。
2. 个人发表（create_type=1）话术口径弱于企业发表，属参考任务原始口径，不额外优化。
3. 评论/点赞接口对已删朋友圈可能为空，按 0 计。
4. 已提交 `76ed252` 的代理口径预警（publish_low 等）在本次升级后**部分规则语义变化**（reach 类改读门店日报表可见人次而非送达明细行数），升级时需同步更新 W19 既有断言，避免新旧口径测试打架。
5. 本项目运维铁律：重启、写操作、跑迁移前均需先出方案确认；`current/conf/.env` 才是真实配置路径。

---

## 附：关键文件索引

| 文件 | 作用 |
|---|---|
| `docs/PRD_2026-12-01_moment_store_daily.md` | PRD + 页面功能设计（含 §5.0 现有产品复用资产对照表） |
| `docs/RELEASE_2026-11-30_moment_alert_dashboard.md` | 已提交功能（代理口径预警）发布说明 |
| `app/moment_alerts.py` | 预警引擎（待升级完整口径） |
| `app/routers/moments.py` / `stats.py` | 列表/看板路由 |
| `app/sync/moment_receipt.py` | 现有朋友圈回执链路（复用其 get_moment_task/get_moment_send_result） |
| `app/sync/scheduler.py` | 定时任务注册 |
| 参考任务 | `C:\Users\Jack\WorkBuddy\2026-11-10-14-07-54\moment_daily\`（`moment_pipeline.py` / `warn_calc.py` / `daily_refresh.py`） |