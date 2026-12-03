# RELEASE 2026-11-30 朋友圈预警分析 + 主列表看板化（feat/moment-alert-dashboard）

> 分支 `feat/moment-alert-dashboard`（基于线上现状 `feat/alert-center @7d7f348` = 20261130-1415）。
> 迁移 0010；前端版本 20261130r；测试 W19 36/36 PASS + W18 回归 15/15 PASS（服务器 QA 库 wecom_admin_qa_roleperm）。

## 1. 需求与口径裁决（2026-11-30 用户拍板）

| 决策点 | 结论 |
|---|---|
| 预警数据口径 | **本地数据代理**：wecom-admin 已落库的任务/回执/送达明细三表，不新增企微展示数据接口 |
| 预警规则参考 | WorkBuddy「朋友圈日报每日刷新与大屏更新」定时任务（每日 08:50，`moment_daily/warn_calc.py`）三规则 |
| 门店行级权限 | **任一执行成员命中可见门店即可见**（任务门店 = 执行成员归属门店集合，与创建人可见域取并集） |
| 预警展示位置 | **朋友圈任务页内嵌预警区块**（独立 card，不并入操作预警页） |
| 主列表 | 详情数据（三要素+发表率）进列表 + summary 看板汇总 + 门店列 + 门店筛选（下拉） |

## 2. 预警规则（逐店逐日 + 逐任务，参考 warn_calc 口径的本地代理）

| rule_code | 规则 | 触发条件（阈值 env 可调） | 去重键 |
|---|---|---|---|
| `publish_low` 发表率偏低 | 任务已发表占比 <70%（需已发表 ≥1，对齐参考「有企业曝光且送达率<70%」） | `SCRM_MOMENT_ALERT_PUBLISH_RATE=70`、`SCRM_MOMENT_ALERT_PUBLISH_MIN_SENDERS=1` | (rule, 日期, store=0, task_id) |
| `reach_drop` 触达骤降 | 门店当日送达客户人次 ≤ 前 7 个有数据日均值 ×40%（**含 0 人次日**——「当日无企业任务」本身就是主要形态，口径对齐参考任务）且均值 ≥100 | `SCRM_MOMENT_ALERT_REACH_DROP_RATIO=40`、`..._DROP_BASELINE=100` | (rule, 日期, store, task=0) |
| `reach_spike` 触达大增 | 门店当日送达 ≥ 前 7 日均值 ×4（涨超 300%）且均值 ≥1000 | `SCRM_MOMENT_ALERT_REACH_SPIKE_RATIO=400`、`..._SPIKE_BASELINE=1000` | 同上 |

数据口径：
- 任务数据日期 = `wecom_create_time.date()`（对账回填），缺省回退 `create_time.date()`
- 门店送达人次 = 送达明细行数按「送达成员归属门店」归集（成员多门店重复计，人次口径）
- 门店归属 = 成员部门树上溯最近 `is_store=1`（与 groups/stats `_member_store_depts` 同源）
- 前 7 个有数据日 = 回看窗口 30 天（`SCRM_MOMENT_ALERT_LOOKBACK_DAYS`）内送达人次>0 的最近 7 个日期均值

## 3. 评估时机（定时任务，参考 WorkBuddy 任务节奏）

- **每日 08:50**（`SCRM_MOMENT_ALERT_HOUR/MINUTE` 可调），评估 **[T-2, T-1]**（回执 24h 窗口迟到数据补评，口径同成员统计 2135 回看前一日）
- 注册：`app/sync/scheduler.py register_moment_alert_job`（main.py lifespan 挂载；独立 SessionLocal，非 sync_runner、不占互斥组）
- 去重：同规则同日同维度只一条（先查后插 + `uk_malert_rule_date_store_task` 唯一约束兜底，口径同 W8 预警引擎；首评固化，重跑不覆盖）
- 手动：`POST /api/v1/wecom/moments/evaluate-alerts`（创建权限），`POST /alerts/{id}/ack` 标记已处理（幂等）

## 4. 变更清单

**新增**：
- `app/moment_alerts.py`：预警引擎（evaluate_moment_alerts / sync_task_stores / resolve_store_ids / bootstrap_moment_store_backfill）
- `migrations/versions/0010_moment_alert_store.py`：新表 `wecom_moment_task_store`（任务↔门店关联）、`wecom_moment_alert`（预警记录）
- `tests/test_w19_moment_alert.py`：36 项（引擎 3 规则+去重+门店归属+bootstrap+列表详情/汇总/筛选/行级+预警接口行级/幂等/404 防探测）

**修改**：
- `app/models.py`：两新表 ORM
- `app/routers/moments.py`：GET / 列表进详情数据+summary+门店筛选；行级改 `_store_hit_cond`（创建人域 ∪ 门店命中，列表/详情/预警三处共用）；新增 /alerts、/evaluate-alerts、/alerts/{id}/ack 三端点（声明在 /{task_id} 之前）；创建任务时同事务写门店关联
- `app/schemas.py`：MomentTaskItem 扩展（published/unpublished/touched/publish_rate/store_names/store_dept_ids）、MomentListSummary、MomentAlert* 系列
- `app/sync/scheduler.py`：register_moment_alert_job
- `app/main.py`：挂载定时任务 + 启动引导 `bootstrap_moment_store_backfill()`（幂等回填存量任务门店关联，只补缺、绝不覆盖，失败不阻断启动）
- `static/index.html`：朋友圈页新增数据预警区块卡（规则/状态/关键字/日期筛选+汇总+列表+立即评估/标记处理）、任务表加门店/成员(已发表)/送达客户列、门店下拉筛选；版本 20261130r
- `static/js/admin.js`：loadMomentAlerts/renderMomentAlertRows/ackMomentAlert/evaluateMomentAlerts、门店下拉 scope 感知填充（store-options）、renderMomentSummary、列表行渲染扩展；node --check PASS

## 5. 权限与行级

- **无新权限点**（复用 wecom:moment:read / create）→ 无「权限 seed 不回填」发布坑
- 行级（列表/详情/预警统一 `_store_hit_cond`）：ALL 全量；其余 = 创建人 ∈ 可见创建者域 **或** EXISTS 任务门店 ∈ 可见门店（可见门店 = 可见部门 ∩ is_store=1，与 stats 口径一致）；无可见门店退化为纯创建人条件（与 1415 版行为一致）
- 门店筛选越权传参 → 恒空哨兵（口径同 stats 下钻）

## 6. 发布步骤（需用户授权后执行）

1. 服务器 `releases/<时间戳>`：以 current 为底（`cp -aL` 解引用）+ 叠加本分支变更文件 + 清 pycache + chown svc-wecom
2. 迁移 0010（带保护执行：`.workbuddy/tmp-run-alembic-guarded.py`；执行前确认无 running 同步任务）
3. `ln -sfn` 切 current → 授权重启（重启前确认无 running 任务；预警定时任务不自动续跑但为幂等评估，无风险）
4. 启动验证：日志确认「朋友圈任务门店关联回填完成」「已注册朋友圈预警每日评估任务」；`wecom_moment_task_store` 行数 > 0
5. 前端验证：朋友圈页预警区块加载、门店下拉、列表新列

回滚：切回 `releases/20261130-1415`（1415 版目录）+ 重启；两张新表保留无害；0010 downgrade 仅 drop 新表。

## 7. 测试证据

- W19 36/36 PASS（QA 库重置后全量；含 0 人次日骤降口径、多门店任务、无门店成员排除、行级 404 防探测、ack 幂等、评估去重）
- W18 操作预警回归 15/15 PASS（本变更未触碰 oper-log 域，冒烟确认）
- `node --check static/js/admin.js` PASS；后端 py_compile PASS
