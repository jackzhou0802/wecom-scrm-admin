# 发布记录 · 2026-11-27 门店页区间筛选 + 客户存量指标（release 20261127-1345）

- **时间**：2026-11-27 13:59（用户授权「发布」，含重启）
- **提交**：`9c3f1c7` feat(store-page)（分支 `feat/month-filter`，wecom-admin-dual worktree）
- **release**：`releases/20261127-1345`（current 已切换，服务 active）；无迁移；前端版本 `20261127g`

## 上线内容

### 后端（`GET /api/v1/wecom/stats/store-daily`）

1. 新增 `start_date` / `end_date` 参数（区间模式，跨度 ≤366 天）：
   - 流量类指标 = 区间合计；环比对比上一等长周期（`mom_*`，Optional[float]）
   - 群快照类指标 = 区间末日值（当日无数据回退最近有数据日）
   - 趋势 = 区间逐日点（升序、缺日补 0）
2. 新增 `store_dept_id` 参数（单店模式）：
   - 查询按门店列过滤，命中 `(store_dept_id, stat_date)` 复合索引——**原「拉全门店前端筛行」是门店页加载慢的主因**
   - 仅单店模式计算客户存量：`follow_total`（有效跟进关系数）、`customer_total`（`COUNT(DISTINCT customer_id)` 去重纯客户数），`_store_customer_snapshot`
3. 越权防护：非可见门店请求返回哨兵空集（`_store_guard`，DEPT 档只放行归属门店）

### 前端（门店分析页，每店独立菜单页）

1. 区间筛选 chip：最近 7 天（默认）/ 按周（近 8 周，周一起点，本周截昨日）/ 按月（近 12 整月，当月截昨日）/ 按年（**自然年度**，近 3 年，本年截昨日）/ 自定义起止 + 应用按钮
2. KPI 升级为 12 指标卡（新增客户关系总数、纯客户数、跟进关系数等存量指标），区间趋势卡（sparkSVG 迷你折线）+ 环比徽章 `momBadgePeriod`
3. 前端版本 `20261127g`

## 发布过程

| 步骤 | 结果 |
| --- | --- |
| 预检 | customer_delta #684 running（13:43 启动）→ **先完成准备工作，轮询等任务跑完**（13:58 success，3886/3886 0 失败）→ 二次预检无 running 后才切换 |
| 基线比对 | 服务器 current（=5d1bf06）4 文件 md5（去 CR）与本地基线 4/4 一致，无漂移 |
| 备版叠加 | `cp -aL current/.` 复制到 releases/20261127-1345 + `git archive` 叠加 7 文件（stats.py / schemas.py / index.html / admin.js / test_store_daily.py / 2 份 docs），去 CR md5 与本地 9c3f1c7 一致 |
| 静态验证 | py_compile 通过；`import stats/groups/schemas` OK |
| 切换重启 | chown svc-wecom → `ln -sfn` → `systemctl restart` → active |
| 冒烟 | `store-daily`、`store-options?for_menu=1` 未登录均 401（路由已注册）；index.html 200 且含 `20261127g` |
| 测试 | `tests/test_store_daily.py` ST-D1~D6 共 5/5 通过（区间模式 ST-D5 手工核算 17/1/48/16/2、群 6/12/120、快照 25/80/19） |

## 回滚

```bash
sudo -n ln -sfn /opt/apps/wecom-admin/releases/20261127-1312 /opt/apps/wecom-admin/current
sudo -n systemctl restart wecom-admin   # 需授权
```

## 版本链

… → 20261127-1251 →（热更 1256-static）→ **20261127-1312 → 20261127-1345（=线上现状）**，前端 `20261127g`。分支 `feat/month-filter` @ `9c3f1c7` + 本档 = 线上全量。

## 遗留

- 成员页签（stat-days）按月筛选未做（后端仅支持 days 参数）。
- 趋势图今日点未出数仍画 0；门店流失表今日新增/流失列仍「待更新」（本地按门店拆需复用 `_resolve_store_dept`）。
- 报表图表 tooltip / ECharts 决策等沿用既有待办清单。
