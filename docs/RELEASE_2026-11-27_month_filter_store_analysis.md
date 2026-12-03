# RELEASE 2026-11-27 · 按月筛选 + 门店分析页（含近7日趋势/环比）

- 发布时间：2026-11-27 12:52（release `20261127-1251`，`current` 已切换并重启）
- 分支：`feat/month-filter`（wecom-admin-dual worktree），提交 `526a9fa` / `fc2f1b4` / `9f9ab72`
- 无迁移（未新增表/列，纯查询）；前端版本 `20261127d`

## 功能清单

| 提交 | 内容 |
|---|---|
| 526a9fa | 5 处筛选区块（客户列表/客户群/触达/朋友圈/统计看板客户群页签）新增「按月」下拉，近 12 个整月，选中自动填充起止日期并查询；重置按钮同步清空；grp 页签 T-1 截止昨日并取消 chip active |
| fc2f1b4 | 「数据统计 → 门店分析」新子页：全部门店平铺、每店 10 指标分区；后端 `GET /api/v1/wecom/stats/store-daily`（成员行为+客户群两表按 store_dept_id 聚合，缺省最近有数据统计日，可见域与 /overview、/store-loss 同源，未归属门店置底） |
| 9f9ab72 | 门店分区增强：流量类 KPI 昨日环比徽章（momFromTrend + momBadge）；每店「新增客户/群消息数 · 近7日」手写 SVG 迷你折线（sparkSVG）；`store-daily` 新增 `trend_days`（缺省 7）返回趋势点（升序、缺日补 0） |

## 发布记录

1. 预检：`wecom_sync_task` running=0（chatarchive 每 5 分钟 failed 为已知存量，与本发布无关）；customer_delta 12:29 已结束，重启 12:52 落在定时窗口间隙。
2. 基线比对：本地分支基线（526a9fa~1）与服务器 current 对 5 个改动文件 md5（去 CR）**5/5 一致**。
3. 以 `cp -aL current/.` 复制底版到 `releases/20261127-1251`，叠加 5 个文件：
   `app/routers/stats.py`、`app/schemas.py`、`static/index.html`、`static/js/admin.js`、`static/css/admin.css`（去 CR 后与本地 HEAD md5 一致；工作区为 CRLF，对 Python/浏览器无影响）。
4. 清 `__pycache__` → `chown -R svc-wecom:svc-wecom` → `py_compile` + `import stats/schemas` 通过。
5. `ln -sfn .../20261127-1251 current` → `systemctl restart wecom-admin`（12:52:12，用户已授权）→ active。
6. 冒烟：`/api/v1/wecom/stats/store-daily` 未登录返回 401（路由已注册，注意前缀是 `/api/v1/wecom/stats` 不是 `/api/v1/stats`）；启动日志无 error/traceback。

## 回滚

```bash
ln -sfn /opt/apps/wecom-admin/releases/20261127-0830 /opt/apps/wecom-admin/current
systemctl restart wecom-admin   # 需授权
```

## 测试

- `tests/test_store_daily.py` 3/3：ALL/SELF/DEPT 可见域手工核算、历史回看、空库、趋势窗口 7 点/末点对齐快照/缺日补 0。
- 存量失败 `test_unit_d_backfill_engine_member` 基线即红，与本次无关。

## 遗留

- 成员页签（stat-days）按月筛选未做（后端仅支持 days 参数，需动后端另排）。
- 趋势图今日点未出数仍画 0、报表图表 tooltip/ECharts 决策等沿用既有待办清单。

## ⚠️ 后续改版（本档部分内容已被取代）

本文档描述的「门店分析」**平铺页**（fc2f1b4 渲染层）已于 2026-11-27 12:56 被改版为**每店一个独立菜单页**（纯前端热更，见 `RELEASE_2026-11-27_store_menu_perm.md` 与服务器环境说明），菜单注入改用 `store-options?for_menu=1`，前端版本已升至 `20261127f`。**本档中仍然有效**的部分：`store-daily` 后端接口设计（含 trend_days）、按月筛选功能、发布流程记录与测试说明。平铺版渲染函数（loadStoreAnalysis/renderStoreSections）已从 admin.js 移除。
