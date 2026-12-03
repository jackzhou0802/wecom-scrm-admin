# 朋友圈门店日报 + 完整口径预警 —— 产品需求文档（PRD）

> 版本：v1.0 定稿｜日期：2026-11-30｜分支：`feat/moment-alert-dashboard`
> 文档定位：朋友圈展示数据从「外部智能表格自动化」产品化为「wecom-admin 站内功能」的完整规格。

---

## 1. 背景与目标

### 1.1 背景
现有「朋友圈门店日报」依赖 WorkBuddy 自动化脚本（`moment_daily/`），产物为智能表格《朋友圈门店日报》+ 离线大屏 HTML + 监控群群发。这套链路：
- 数据不落业务库，无法与朋友圈任务、客户、门店权限体系关联；
- 依赖外部脚本与 `wecom-cli`，运维不稳、可观测性差；
- 无行级数据权限，全员见全量门店数据。

### 1.2 目标
把参考任务的**数据获取方式**（逐店逐日拉取 + 三规则预警）搬进 wecom-admin，重构为站内功能：
1. **数据落库**：门店×日期聚合表，纳入现有 MySQL 与同步任务体系；
2. **看板**：独立「朋友圈门店日报」页，12 指标 + 趋势 + 明细，内建门店权限；
3. **预警**：完整口径（送达率/触达骤降/触达大增），落预警表，看板内展示；
4. **任务联动**：朋友圈任务列表加汇总卡片，与门店日报/预警打通。

### 1.3 非目标
- 不搬智能表格、离线大屏 HTML、监控群群发、发送日志（用户明确「仅作数据获取方式参考」）。
- 不回填历史数据（看板趋势自上线日起积累）。
- 不新增权限点（复用 `wecom:stat:read` / `wecom:moment:read`）。

---

## 2. 用户与场景

| 角色 | 场景 | 诉求 |
|---|---|---|
| 总部运营（admin/ops_manager，`wecom:stat:read`） | 看全门店朋友圈触达效果 | 全部门店日报 + 趋势 + 预警总览 |
| 店长（DEPT 档） | 看本店朋友圈表现 | 仅本店数据，环比涨跌，命中预警 |
| 成员（SELF 档） | 看自己参与的门店 | 仅归属门店，无跨店泄露 |

---

## 3. 功能范围（In / Out）

**In Scope**
- F1：朋友圈展示数据每日拉取与落库（门店×日聚合）
- F2：朋友圈门店日报看板页（`page-momentdaily`）
- F3：完整口径预警（三规则）与其在看板的展示
- F4：朋友圈任务列表汇总卡片 + 命中预警角标
- F5：手动补拉（指定日期重跑，幂等）

**Out of Scope**
- 逐条朋友圈/成员级明细下钻（仅门店×日聚合）
- 智能表格写回、离线大屏、群发
- 历史回填

---

## 4. 用户故事与验收标准

### F1 数据拉取与落库
- **US-1**：作为系统，我每天 08:50 自动拉取昨日的朋友圈展示数据（可见/送达/评论/点赞），按门店聚合后 upsert 入库，确保重复运行不产生重复行。
  - **AC**：`wecom_moment_store_daily` 每 `(stat_date, store_dept_id)` 唯一；重跑同日期不新增行、只覆盖。
  - **AC**：入库列数与同步任务 `wecom_moment_store_daily_task` 计数一致（落库行数佐证）。
- **US-2**：作为运营，我可在看板点「立即拉取昨日」手动补拉，拉取结果提示成功/失败及落库行数。

### F2 门店日报看板
- **US-3**：作为总部运营，我进入「朋友圈门店日报」，能按门店+日期区间筛选，看到 12 项指标卡与逐日趋势。
- **US-4**：作为店长，我进入看板，下拉仅显示本店（门店列表 scope 感知），指标与趋势仅本店数据。
  - **AC**：越权传其他门店 `store_dept_id` 返回空（哨兵，与 store-daily 一致）。
- **US-5**：作为运营，我可导出当前筛选结果 CSV。

### F3 完整口径预警
- **US-6**：作为运营，我在日报看板看到命中预警的门店/日期高亮，含三规则：送达率偏低、触达骤降、触达大增。
  - **AC**：送达率偏低 = 企业发表条数(曝光)>0 且 可见>0 且 送达/可见<70%（2026-11-30 用户裁决：与参考任务 `warn_calc.py` 一致，纯个人发表日不触发）。
  - **AC**：触达骤降 = 当日可见 ≤ 前7个有数据日均值×40%，且均值≥100；**均值计算剔除 0 值日**（2026-11-30 用户裁决：与参考任务 `warn_calc.py:69` 一致；「前7日」= 该店前 7 个有数据的日期，非自然日历周）。
  - **AC**：触达大增 = 当日可见 ≥ 前7日均值×4，且均值≥1000。
  - **AC**：触达大增与触达骤降互斥（同日同店只判其一，大增优先）；送达率偏低可与任一叠加（参考任务同口径）。
  - **AC**：同规则同日同门店去重，首评固化不重复推送。

### F4 任务列表汇总
- **US-7**：作为运营，我在朋友圈任务列表看到顶部汇总卡片（平均发表率/送达率/触达变化），命中预警的任务行有角标。

---

## 5. 页面功能设计（紧密结合现有产品）

### 5.0 现有产品可复用资产（实测定位，非假设）

| 现有能力 | 代码位置 | 复用方式 |
|---|---|---|
| 菜单注册与权限过滤 | `static/js/admin.js:129` `MODULES` 对象 + `filterModulesByPerms()`（:168） | `stat.subs` 增加一项 `{page:"momentdaily", name:"朋友圈门店日报", perm:"wecom:stat:read"}` |
| 门店动态菜单 | `admin.js:181` `DYN_PAGES` + `registerStorePages`（门店 `store-<dept_id>` 共用 `page-stores` section） | 看板**不需要**每家门店独立菜单页，用「单页 + 门店下拉」即可，故不新增 DYN_PAGES |
| 门店分析页（chip 区间 + 指标卡 + 趋势） | `index.html:660` `page-stores`；`admin.js:4199` chip 事件 | 看板页 `page-momentdaily` 整体照 `page-stores` 结构复制，替换数据源 |
| 操作日志页（T-1 日粒度看板最贴近模板） | `index.html:694` `page-operlog`（区间 chip + 预警卡 + 明细卡 + CSV 导出） | 看板三卡结构（指标卡/预警卡/明细卡）参照 `page-operlog` |
| 门店下拉（scope 感知） | `GET /groups/store-options?for_menu=1`（`groups.py:190`）；`admin.js:1544` 加载 | 看板门店筛选用同接口（`for_menu=1` 统计域口径，`wecom:stat:read`） |
| 门店行级权限 | `app/routers/stats.py:120` `_visible_store_ids`；`:826` `_store_guard` 越权恒空 | 看板接口复用同一函数做行级过滤 + 哨兵 |
| 操作预警内嵌区块 | `index.html:843` `page-operalert`（KPI + 预警列表 + 「立即评估/同步」按钮） | 朋友圈预警区块沿用此交互（规则筛选/状态/去重/标记处理） |
| 指标卡/趋势渲染 | `page-stores` 的 12 指标卡 + `store-daily` 趋势卡（前端 20261127g 起） | 看板 12 指标卡 + 逐日趋势直接复用渲染逻辑 |

### 5.1 菜单与路由
- `MODULES.stat.subs` 新增：`{ page: "momentdaily", name: "朋友圈门店日报", perm: "wecom:stat:read" }`（`admin.js:139` 数组内，插入到「统计看板」之后）。
- 页面 section：`index.html` 新增 `<section class="page" id="page-momentdaily">`，与 `page-stores`（:660）、`page-operlog`（:694）并列。
- 无新增一级/二级模块、无新增权限点、无 DYN_PAGES 动态门店页。

### 5.2 页面「朋友圈门店日报」

```
page-momentdaily（结构照 page-operlog 三卡范式，#id 前缀 momentd- 防撞）

卡1 标题「朋友圈门店日报」+「立即同步昨日」按钮（同 page-operlog 的 btn-oper-sync）
  ├ 区间 chip 行：最近7天|按周|按月|按年|自定义（复用 page-stores chip 交互）
  └ 门店下拉 .sel#momentd-store（复用 store-options?for_menu=1）

卡2 指标卡（kpi-grid，同 page-stores 12 指标卡 + 等长环比）：
  个人发表条数│企业发表条数│发表员工数│客户可见人次│企业可见│个人可见
  客户送达人次│客户未送达人次│送达率%│评论数│点赞数│触达较前7日变化

卡3 趋势卡：可见/送达人次双线 + 送达率折线（逐日，同 page-stores trend）

卡4 预警卡（复用 page-operalert 预警区块）：
  规则/状态筛选 + 汇总条 + 列表（日期/门店/规则/触发值vs阈值/状态/操作）+ 标记处理

卡5 门店×日期明细表（分页 + 导出 CSV，同 page-operlog 明细卡）：
  日期│门店│个人发表│企业发表│发表员工│可见│送达│未送达│送达率│评论│点赞│预警标记
```

### 5.3 朋友圈任务列表汇总卡片（`page-momentlist` 顶部）

```
┌──────────────────────────────────────────────────────────────┐
│ 汇总（当前筛选集）：                                          │
│  平均发表率 82%   平均送达率 76%   触达较前7日 +12%  ↓导出    │
│  ⚠ 命中预警任务：3 条（送达率偏低 2 · 触达骤降 1）            │
└──────────────────────────────────────────────────────────────┘
```
- 任务行增「⚠」角标；点击弹详情抽屉展示该任务关联的预警记录。

---

## 6. 数据字段映射（门店日报表 12 指标）

| 页面指标 | 表字段 | 参考任务口径 |
|---|---|---|
| 个人发表条数 | `personal_cnt` | create_type=1 的 成员×任务 对数（creator 单成员，值=条数） |
| 企业发表条数(曝光) | `corp_cnt` | create_type=0 的 **成员×任务 对数（口径B）**：每个发表成员对每条企业任务计 1，≠任务条数 |
| 发表员工数 | `sender_cnt` | 去重 userid |
| 客户可见人次 | `visible_cnt` | Σ visible（企业+个人） |
| 企业客户可见人次 | `corp_visible` | Σ corp visible |
| 个人客户可见人次 | `personal_visible` | Σ personal visible |
| 客户送达人次 | `delivered_cnt` | Σ delivered |
| 客户未送达人次 | `undelivered_cnt` | Σ max(0, visible−delivered) |
| 评论数 | `comment_cnt` | Σ comment |
| 点赞数 | `like_cnt` | Σ like |
| 送达率(%) | 派生 | delivered / visible（实时算，不入库） |
| 触达较前7日变化(%) | 派生 | (今日可见 − 前7日均值)/均值（**前7日均值剔除 0 值日；均值≥100 才输出**，参考任务同口径） |

**聚合边界（2026-11-30 用户裁决）**：
- 无门店归属成员的 reach 数据**不落表**（不生成「未归属」虚拟门店行，避免与行级权限体系冲突）；同步台账 `remark` 记 `unassigned` 计数备查。
- reach 缺失的任务（如全组未发表）不补条数，台账 `remark` 记 `missing_personal` / `missing_corp` 计数（参考任务 meta 同口径）。

---

## 7. 接口设计

### 7.1 新增 `GET /api/v1/wecom/stats/store-moment-daily`
> 与现有 `GET /api/v1/wecom/stats/store-daily`（`stats.py:766`）同前缀、同权限、同行级过滤。
- 入参：`store_dept_id?`、`start_date`、`end_date`（区间 ≤366 天）、`page`、`page_size`。
- 出参：
  - `summary`：12 指标区间合计 + 等长环比 + `today_data_ready`（口径对齐 `store-daily`）。
  - `trend`：逐日 `{date, visible_cnt, delivered_cnt, rate}`。
  - `items`：门店×日期明细（分页）。
  - `warnings`：命中预警的门店×日期（供高亮/定位）。
- 权限：`wecom:stat:read`；行级按 `_visible_store_ids`（`stats.py:120`）+ `_store_guard`（`:826`）过滤，越权恒空。

### 7.2 朋友圈列表 `GET /api/v1/wecom/moments` 扩展
- 响应 `MomentTaskListResponse` 增 `summary`：平均发表率、平均送达率、触达变化、命中预警任务计数。
  > 注：上一版 `@76ed252` 已实现 `summary` 看板汇总（整筛选集聚合）；本次在既有字段上**补充门店日报口径的送达率/触达变化**，不另起新字段。

### 7.3 手动补拉 `POST /api/v1/wecom/moments/sync-store-daily`
- 入参 `date?`（默认昨日）；触发五阶段拉取+落库+评估；幂等。
- 同步任务表 `wecom_moment_store_daily_task` 登记（复用 `wecom_sync_task` 同构）。

---

## 8. 非功能需求

- **性能**：区间查询命中 `(store_dept_id, stat_date)` 索引；明细分页 ≤100/页。
- **权限**：越权门店查询恒空；secret 仅内存解密；不存 external_userid 明细（仅计数，无 PII）。
- **幂等**：拉取 upsert；预警去重首评固化。
- **可观测**：同步任务表记录拉取计数/耗时/失败阶段（参考「任务 success ≠ 有数据」教训，落库行数佐证）。

---

## 9. 里程碑与回滚

| 阶段 | 内容 | 产出 |
|---|---|---|
| M1 后端 | 拉取模块 + 模型 + 迁移 0011 + 看板接口 + 预警口径升级 + 定时任务 | `app/sync/moment_display.py` 等 |
| M2 前端 | 看板页 + 列表汇总卡片（版本 20261201a） | `admin.js` / `index.html` |
| M3 测试 | W20 新增 + W18/W19 回归 | tests/ |
| M4 发布 | 迁移带保护执行 + 授权重启 + 冒烟 | release |

回滚：切回 `releases/20261130-1415` + 重启；新建表保留无害。