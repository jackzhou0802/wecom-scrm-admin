# 发布说明 · 操作日志/预警 按日/按月/按门店筛选 + HO 归属

> 准备日期：2026-12-04 ｜ 来源：GitHub `main` @ `1c844ea`（merge `feat/operlog-alert-filters` @ `4e8c9f1`）
> 状态：**已合并 GitHub，未部署服务器**。部署时从本说明第三节叠加文件。

## 一、需求

成员操作日志与操作预警需要按 **日 / 月 / 门店** 筛选，操作明细同样；成员未匹配到门店时归属为 **HO**（Head Office）。

## 二、改动内容

### 后端（`app/routers/oper_log.py`）

- `/overview` `/trend` `/types` 新增 `store_dept_id` 门店下钻参数（此前仅预警和明细支持）。
- 门店筛选口径统一为共用 helper `_store_filter_userids`：
  - `store_dept_id=0` = **HO 哨兵**（未匹配任何门店的成员）；
  - `>0` 为本地部门自增 id 的真实门店；
  - 门店 ∩ 可见域守卫（`_group_store_guard`）：域外门店 id → 恒空响应，不报错（设计 §8.4 双保险不变）。
- `/alerts` 与 `/detail` 响应新增 `store_name` 列：匹配门店显门店名，未匹配显 `HO`；R3「全公司」哨兵无门店（空串）。
- `/store-options` 首项固定返回 `{dept_id: 0, name: "HO"}`，其余为可见域内 `is_store=1` 门店。
- R3 全公司哨兵记录不归属任何门店，门店筛选下自然排除。

### 前端（`static/index.html` + `static/js/admin.js`）

- 操作日志页区间 chip 新增「**按日**」模式：单日选择、上限钳制到昨日（T-1 口径）。
- 看板级门店下拉（`oper-store`）：概览 / 趋势 / 类型分布 / 预警 / 明细五块共用；明细区原独立门店下拉上移合并，避免双重筛选。
- 预警表新增「门店」列；明细 CSV 导出补「所属门店」列（含 HO 归属）。
- 静态版本：`admin.js` / `admin.css` `20261203n` → `**20261204a**`。

### 测试（`tests/test_operlog_store_ho_qa.py`，新增）

- QA MySQL 回归 **14/14 PASS**（服务器 `/tmp/operlog_qa` + `/opt/apps/wecom-admin/venv/bin/python` 执行，SCRM_KEK 用 `/tmp/msd_qa/.kek_test`）。
- 覆盖：overview/trend/types/alerts/detail 的 HO 与真实门店筛选、月+门店组合、类型+HO 组合、R3 哨兵在门店筛选下排除、域外门店恒空、store_options 含 HO、明细 store_name=HO、CSV 门店列。
- 种子数据踩坑（复用时注意）：本仓 `wecom_department.id` 为自增本地 id，`parent_id` 必须回填本地 id（企微部门号会断链）；成员-部门为 `wecom_member_dept` 多对多关系表，门店归属从关系表上溯 `is_store=1`。

## 三、叠加文件（相对线上 `releases/20261203-1710`）

| 文件 | 动作 |
|---|---|
| `app/routers/oper_log.py` | 替换 |
| `static/index.html` | 替换 |
| `static/js/admin.js` | 替换 |
| `tests/test_operlog_store_ho_qa.py` | 新增（不影响线上运行时） |

无迁移、无新权限点、无 env 变更。重启即可生效（无独立迁移步骤）。

## 四、部署步骤（未执行，供后续发布参考）

1. `git archive main app` 限定路径解包（铁律：禁止无路径整树解包；本仓 main 含 static/ 但本次只用 app + tests 叠加）。
2. static 四道门：`node --check` → smoke_full_load → 交互回归 → 线上拉回比对；备份 tarball 后 `sudo install` 逐文件 md5。
3. 确认 `wecom_sync_task` 无 `status='running'` 后重启，healthz 200（服务器本地 curl 127.0.0.1）。
4. 回滚：恢复备份 tarball 或 `ln -sfn releases/20261203-1710 current` 后重启。

## 五、切换后怎么验收

- 操作日志页区间 chip 出现「按日」，选单日后概览/趋势/类型分布/预警/明细都收敛到该日。
- 门店下拉首项为 HO；选 HO 时只显示未匹配门店的成员；选真实门店时只显示该店成员；预警表出现「门店」列且未匹配成员显 HO。
- 域外门店 id 直接访问 API 返回空数据不报错。
