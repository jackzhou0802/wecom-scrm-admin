# 发布台账（DEPLOY_LEDGER）

> 用法见 docs/RELEASE_POLICY.md 第二节。**每发布一次追加一行，最新在上。**
> 「漏发布」检查：main 最新功能 commit 是否出现在本表；线上 static v= 是否 == main 中 index.html 的 v=。

| 日期 | main commit | release 目录 | 前端 v= | 验证 | 操作人 |
|---|---|---|---|---|---|
| 2026-12-08 | 83f78ae（a0a36d1 fix/export-soft-delete-terminal：软删导出任务状态必须收敛到终态） | releases/20261208-1730 | 20261208b（前端未改） | **纯后端无 alembic**（0027 不变）/ md5 3/3 一致（LF 基准 engine.py 69b84ae + 两个 QA 脚本）/ stage1 compileall 语法门禁通过 / RUNNING=0 / healthz 200 / is-active active / 新 PID 389221（17:25:21 启动）/ auth/me 401 / 静态 6 资源 200 / stderr 零 Traceback / 定时任务 10 个 / **生产实证：启动期 recover_crashed 一次性把 id=1/6/11（软删 + running，存活 6h+）置 failed，全库已无 pending/running 记录（failed 15 / success 2）** / QA tests/qa_export_stale_reap.py **41/41 PASS**（原 [5] 断言反向已按新口径改写 + 新增 [5b]）+ tests/qa_export_deleted_leak.py **34/34 PASS**（新增 [6] 终态断言与 [6b] 执行前已软删用例）/ 备份 backup_20261208-1730.tar.gz / 回滚 `ln -sfn releases/20261208-1610` + 重启 | 小周 |
| 2026-12-08 | 7a6caf9（e47be4a fix/qa-p2-p3：质检 P2-1 软删导出产物泄漏 / P2-2 oper_log 越权 403→404 / P3 alert_board 死代码） | releases/20261208-1520 | 20261208b（前端未改） | **纯后端无 alembic**（0027 不变）/ md5 3/3 一致（LF 基准 engine.py d44f80a + oper_log.py 9c4734b + alert_board.py 7474000）/ healthz 200 / is-active active / 新 PID 373105（15:14:18 启动）/ auth/me 401 / 静态 6 资源 200 / stderr 零 Traceback / 定时任务 10 个 / **生产实证：cleanup_expired 已去掉 deleted==0、_run_task 含 db.refresh 中途删除复查、oper_log 越权已返 404、alert_board 无本地副本、导出目录文件数 0** / QA tests/qa_export_deleted_leak.py **27/27 PASS**（修前 13 FAIL 精准命中三处缺陷）+ qa_export_stale_reap.py 34/34 PASS 回归 / 备份 backup_20261208-1520.tar.gz | 小周 |
| 2026-12-08 | 05a0628（b288208 fix/export-stale-reap：导出任务运行期僵死回收，每 10 分钟巡检，running/pending 超 30 分钟置 failed） | releases/20261208-1420 | 20261208b（前端未改） | **纯后端改动无 alembic**（0027 不变）/ md5 2/2 一致（LF 基准 engine.py ff57d3b + main.py 772810d）/ healthz 200 / is-active active / 新 PID 369986（14:26:03 启动）/ /api/v1/auth/me 401 / 静态 6 资源 200 / exports/logs 与 exports/types 均 401（非 404）/ stderr 零 Traceback / **10 个定时任务注册（新增「导出任务僵死回收（每 10 分钟，阈值 30 分钟）」）**/ **生产库实证 reap_stale_tasks() 返回 0 且 deleted=0 记录数=0（验证残留 8 条已软删，备份 /backup/wecom-admin/export_task_stale_backup_20261208.json）**/ QA tests/qa_export_stale_reap.py **34/34 PASS**（QA MySQL）/ stage1 RUNNING 守卫曾拦下（客户增量 1216 在跑），等其完成后才切换 / 备份 backup_20261208-1420.tar.gz | 小周 |
| 2026-12-08 | 7ef3722（a8087a8 异步导出中心 + 54d32e6 导出日志页与性能优化 5.7x） | releases/20261208-1050 | 20261208b（css/admin.js/export-center.js/export-log.js） | **alembic 0025→0027 已执行**（生产库，wecom_export_task 23 列 + 5 索引）/ **env 新增 SCRM_EXPORT_DIR=/opt/apps/wecom-admin/var/exports**（备份 conf/.env.bak_export_20261208）/ **权限点 wecom:export:log 已补录**（admin 39→40、ops_manager 28→29）/ md5 25/25 一致（LF 基准）/ static diff 仅 3 改 + 2 新增（零服务器独有文件）/ healthz 200 / is-active active / 新 PID 357600（10:49:52 启动）/ /api/v1/auth/me 401 / 静态 6 资源 200 / 线上 index v=20261208b = main v= / stderr 零 Traceback / 9 个定时任务注册（新增导出文件过期清理 03:30）/ RUNNING=0 / 备份 backup_20261208-1050.tar.gz / **生产 HTTP 端到端实测：全量 431,216 行导出 12.43s（34,680 行/s，相对基线 69.4s 提速 5.6x），文件 74.1MB，逻辑行数 431,217 = total+1，12 列全一致，0 异常行** / 验证数据已清理（task 9~17 软删 + 临时会话物理删 + 导出文件删除） | 小周 |
| 2026-12-07 | a20eec1（0fdcb86 feat/loss-type-classify：流失解除原因落库判定 transfer/employee_delete/unknown + 迁移 0025 加 3 列 + 前端三态标签） | releases/20261207-1450 | 20261207f(js) | **alembic 0024→0025 已执行**（生产库） / 存量回填 213 条（employee_delete 147 / transfer 64 / unknown 2）/ healthz 200 / is-active active / 新 PID 335838（14:47:55 启动） / /api/v1/auth/me 401 / 静态 4 资源 200 / md5 10/10 一致（LF 基准）/ stderr 零 Traceback / 8 个定时任务按原时间注册 / RUNNING=0 / 备份 backup_20261207-1450.tar.gz + 表备份 /backup/wecom-admin/fle_pre_0025_20261207.json | 小周 |
| 2026-12-07 | acc9e4c（fix/store-trend-responsive：三线趋势图 viewBox 按容器实测宽度 1:1 渲染 + getScreenCTM 反变换 hover 跟手 + 竖线连续跟随 + 移出清零） | releases/20261207-1356 | 20261207e(css/js/alert-board) | healthz 200 / is-active active / 新 PID 331225（13:57:11 启动） / /api/v1/auth/me 401 / 静态 4 资源 200 / md5 3/3 一致（LF 基准，差值 2849/869/9616 = 各自行数，无 CRLF 残留）/ 线上 index v= = main v= / stderr 零 Traceback / 8 个定时任务按原时间注册 / RUNNING=0 / 备份 backup_20261207-1356.tar.gz / 纯前端无 alembic | 小周 |
| 2026-12-07 | f5859f5（8d06b20 feat/store-inflow-outflow-trend 门店三线趋势 + f5859f5 fix/moment-alert-no-disposition 朋友圈预警去处置） | releases/20261207-1156 | 20261207d(js)/20261207c(css) | healthz 200 / is-active active / 新 PID 327712（11:55:33 启动） / /api/v1/auth/me 401 / 静态 4 资源 200 / md5 3/3 一致（LF 基准，差值=行数确认无 CRLF 残留）/ 线上 index v= = main v= / stderr 零 Traceback / 8 个定时任务按原时间注册 / RUNNING=0 / 备份 backup_20261207-1156.tar.gz / 纯前端无 alembic | 小周 |
| 2026-12-07 | 4496b55（459393b 弹窗自适应 fix/modal-responsive + 4496b55 看板/大屏自适应 fix/alert-board-responsive） | releases/20261207-1056 | 20261207b | healthz 200 / is-active active / 新 PID 325373（10:57:25 启动） / /api/v1/auth/me 401（鉴权守卫正常）/ 静态 4 资源 200 / md5 4/4 一致（LF 基准）/ 线上 index v= = main v= / stderr 零 Traceback / 8 个定时任务按原时间注册 / RUNNING=0 / 备份 backup_w47_20261207-1056.tar.gz / 纯前端改动无 alembic | 小周 |
| 2026-12-05 | 4173997（ff96861 feat/alert-board-screen 预警大屏独立菜单+全屏+规则命中分布 + ddd0746 版本号 + 4173997 发布说明） | releases/20261205-0005 | 20261204h | healthz 200 / is-active active / 新 PID 246588 / alert-board/cards 401（非 404）/ 静态 4 资源 200 / md5 4/4 一致 / static diff 仅 admin.css+index.html+admin.js+alert-board.js / 线上含 page-alertscreen+alertwall+abRenderDist / stderr 零 Traceback / RUNNING=0 / 备份 backup_alert_screen_20261205-0005.tar.gz | 小周 |
| 2026-12-04 | fbeb39d（f9b8c76 统一预警看板 + a03e720 CSS 版本号 + 0fcbe47 枚举口径 + fbeb39d docstring） | releases/20261204-1710 | 20261204g | healthz 200 / alert-board 三端点 401（非 404）/ 静态 4 资源 200 / md5 22+1 文件全一致 / static diff 仅 admin.css+index.html+admin.js+新增 alert-board.js / 9 卡全返回 / oper-types 18 种 alerted=(2,4,21) / 规则 3 记录已插并评估命中（11-15 门店58 SUM=63>50）/ 8 个定时任务按原时间注册 / stderr 零 Traceback / RUNNING=0 | 小周 |
| 2026-12-04 | a6b0502（99ead39 feat/loss-detail-handover-tag） | releases/20261204-1450 | 20261204c | healthz 200 / loss-detail 401 / static diff 仅 index.html+admin.js / QA MySQL 交接标注 7/7 + 新增口径 10/10 PASS / stderr 无异常 / RUNNING=0 | 小周 |
| 2026-12-04 | bcc3253（abc4960 feat/new-contact-local-caliber） | releases/20261204-1100 | 20261204b | healthz 200 / stats 六端点 401 / QA MySQL 10/10 PASS / stderr 无异常 / RUNNING=0 | 小周 |
| 2026-12-04 | 41f33c3 | releases/20261204-0955 | 20261204a | healthz 200 / oper-log 六端点 401 / stderr 无异常 / RUNNING=0 | 小周 |
| 2026-12-03 | （本地分支发布，未经 GitHub main） | releases/20261203-1710 | 20261203n | healthz 200 | 前会话 |

## 待发布（合并入 main 但未上线的 commit）

（无。main = 83f78ae 已全部上线至 releases/20261208-1730。）

## 发布前置动作（2026-12-04 W49）

1. **已执行**：`wecom_alert_rule` 插入规则 3 记录（id=1，`metric=negative_feedback` / `dimension=store` / `threshold=50` / `compare='>'` / `stat_period='day'` / `notify_targets='*'` / `status=1`）。表原为空，不插则「客户拉黑/删除」卡片恒 0。
2. **无需动作**：线上 `conf/.env` 无 `SCRM_MOMENT_ALERT_PUBLISH_RATE` 键 → 代码默认值 80 自动生效（原默认 70）。

## 口径备忘（W49 实证）

- `wecom_stat_daily` 是**成员粒度**（member_userid + store_dept_id + stat_date）。规则 3「单门店 >50」须 `SUM(negative_feedback_cnt) GROUP BY stat_date, store_dept_id` 后比阈值；按单行 `>50` 筛选会严重低估（实测近 90 天：单行口径 4 日 vs 门店 SUM 口径 **52 门店日**；近 30 天 **18** 个）。
- 阈值合理性（近 30 天 780 个门店日）：均值 6.77、最高 296；`>50` 命中 18（2.3%）、`>30` 命中 32、`>20` 命中 39。
- HO 哨兵（`store_dept_id=0`）近 90 天命中 0 日，规则 3 排除 HO 的实现无实际影响。
- 规则 3 名下历史预警**不会自动回填**：05:00 定时任务只评估 T-1；补拉历史须手动调 `POST /api/v1/wecom/alert-rules/evaluate?stat_date=YYYY-MM-DD`（幂等，去重约束兜底）。
