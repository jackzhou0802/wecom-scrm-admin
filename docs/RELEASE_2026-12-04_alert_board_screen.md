# 发布说明 · 预警大屏（独立一级菜单 + 全屏 + 规则命中分布）

> 准备日期：2026-12-04 ｜ 来源：GitHub `main` @ `ddd0746`（merge `feat/alert-board-screen` @ `ff96861`）
> 状态：**已部署服务器**（releases/20261205-0005，前端 v=20261204h，2026-12-05 00:05）。

## 一、需求

预警看板数据好但只能「趴着看」，缺投屏/值守场景。本次新增 **「预警大屏」独立一级菜单**（位于「触达运营」之前），点击进入即全屏深色大屏，并在原有 9 类预警卡片基础上，新增 **「规则命中分布」** 可视化，聚焦预警风险数据汇总。

## 二、改动内容

### 前端（全部，零后端改动）

1. **`static/js/admin.js`**：`MODULES` 新增一级菜单模块 `alertwall`（「预警大屏」），`MOD_ICONS` 加 `i-screen` 图标；`onPageShown` 接 `alertscreen` 页面 → `loadAlertBoard()` + `abEnterScreen()`。
2. **`static/index.html`**：新增 `#page-alertscreen` 大屏独立页（深色顶栏 + 6 项汇总 KPI + 卡片墙 + 规则命中分布）；新增 `i-fullscreen` 图标符号；`#ab-screen-bar` 大屏顶栏从 alertboard 移到 alertscreen。
3. **`static/js/alert-board.js`**：
   - `abRenderSummary` / `abRenderCards` 增加可选 `targetId` 参数，支持渲染到不同容器（预警看板 + 大屏两处复用同一份数据）。
   - 新增 `abRenderDist`：规则命中分布横向条形图（9 类规则待处置+已认领降序、分级色），点击行下钻明细弹层。
   - `loadAlertBoard` 拉一次 `/cards` 接口，同时渲染预警看板 + 大屏三容器，**零额外请求**。
   - `abEnterScreen` / `abExitScreen` 适配独立页面：进入即请求浏览器全屏（不支持时降级为页面内全屏）；「退出大屏」退出全屏并返回 alertboard。
4. **`static/css/admin.css`**：新增 `.as-screen` 深色皮肤（独立作用域，不污染现有浅色后台）+ `as-main` 左右分栏 + `as-panel`/`as-dist` 分布图样式。

### 关键设计（遵循 PRD/DESIGN 定稿）

- **形态切换，非第二份实现**：大屏复用同一份 `abState` 数据与 `abRenderSummary`/`abRenderCards` 渲染函数，数据/处置逻辑只维护一份。
- **全屏降级**：`requestFullscreen` 失败/被拒 → 降级为 `position:fixed` 页面内全屏，功能不变。
- **无自动刷新**：预警数据每天一次更新（定时评估），大屏仅保留手动「刷新」按钮。
- **涨绿跌红**：待处置数环比上涨绿色、下降红色（数据驾驶舱惯例，用户已确认）。

## 三、叠加文件（相对线上 `releases/20261204-1710`）

| 文件 | 动作 |
|---|---|
| `static/index.html` | 替换 |
| `static/js/admin.js` | 替换 |
| `static/js/alert-board.js` | 替换 |
| `static/css/admin.css` | 替换 |

无后端改动、无迁移、无新权限点、无 env 变更。仅静态文件叠加，重启即可生效。

**前端版本号**：`admin.css` / `admin.js` / `alert-board.js` 由 `20261204g` → **`20261204h`**（`config-page.js` 未改，保持 `20261124c`）。

## 四、部署步骤

1. `git archive` 限定路径解包（铁律：禁止无路径整树解包，本次只用 `static/`）。
2. static 四道门：`node --check` → 整文件加载冒烟 → 交互回归 → 线上拉回比对；备份 tarball 后 `sudo install` 逐文件 md5（本地暂存 vs 服务器）。
3. 确认 `wecom_sync_task` 无 `status='running'` 后重启，healthz 200（服务器本地 curl 127.0.0.1）。
4. 回滚：恢复备份 tarball 或 `ln -sfn releases/20261204-1710 current` 后重启。

## 五、切换后怎么验收

- 侧栏「触达运营」之前出现「预警大屏」一级菜单，点击进入即全屏深色大屏。
- 大屏顶栏显示品牌名 + 实时时钟 + 含历史积压/刷新/退出按钮。
- 顶部 6 项汇总 KPI（待处置总数/高级/中级/低级/今日新增/最近命中日期）正常显示。
- 卡片墙三域三列并排（客户 3 / 操作 2 / 朋友圈 4），右侧「规则命中分布」条形图按待处置数降序、分级配色。
- 点击分布图某行 → 弹层明细（5 状态页签 + 分页）；点击卡片 → 明细弹层。
- 「退出大屏」/ Esc → 退出全屏并返回浅色预警看板。
