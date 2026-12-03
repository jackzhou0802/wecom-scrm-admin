# RELEASE 20261130-1643 · 操作日志回填提速（快照优化）

- **分支**：`feat/operlog-snapshot-opt` @ `245fb5d`（基线 = feat/alert-center @ 7d7f348 = 线上 1415 现状）
- **发布**：2026-11-30 16:47 重启，`current → releases/20261130-1643`
- **迁移**：无

## 背景与瓶颈（证据）

操作日志历史回填（2026-07-01 → 11-29 共 152 天）单日 ≈210s、全程 ≈8.5h，用户要求提速。
实证（任务 #901，226s）：**每日任务的成员快照全量刷新是主瓶颈**——
`_refresh_member_snapshot` 逐部门 for-await 串行调 `user/simplelist`，全库 867 个部门
+ 1 次 `department/list`，占单日 ~200s 的 ~80%；12 片并发拉日志本身仅 ~20-30s
（Semaphore 4 + 10QPS 共享 pacer，单日仅 ~15 次分页请求）。

## 改动（仅 app/sync/member_oper_log.py）

**A. 快照「每日一次」缓存**：模块级 `_snapshot_done_on`，同日首个任务刷新成功后缓存；
后续任务（含回填/补拉）跳过并记 `skipped`（remark 不标注失败）。快照是「当前状态」
口径，同日重复刷新无意义。失败不写缓存（下次任务自动重试）；重启清零无副作用。

**B. 快照部门拉取并行化**：Semaphore `SNAPSHOT_CONCURRENCY`（env
`SCRM_OPERLOG_SNAPSHOT_CONCURRENCY`，默认 5）+ `asyncio.gather(return_exceptions=True)`；
任一部门异常 = 整体失败（原串行语义不变，不阻断任务）；DB upsert 保持 gather 后串行。

## 测试

- **W19 新增 16/16 PASS**（QA 库实测）：首刷 8 部门全调 / 同日次任务 0 调用 /
  失败不缓存 / 失败后下次重试 / 成员落库正确 / 峰值并发 ≤5 且 >1 / 并发模式失败语义
- **W15 回归 41/41 PASS**（`_run` 加缓存重置防串台）

## 效果

- 提速前 210s/天 → **提速后 ≈9s/天**（08-10 → 08-25 共 16 天实测 146s）
- 回填全程：07-01→08-09 已旧速完成（38+2 天，fail=0）；08-10 起新速续跑，
  剩余 97 天预计 <30 分钟（原预估 23:20 前后 → 提前至 ~17:30）
- 正式 04:00 定时任务同受益：单次任务 ~4min → ~1min

## 运维记录

- 回填续跑流程：kill 脚本（root 启动须 `sudo -n kill`）→ 等在跑日完成 →
  确认 running=0 → 切 symlink 重启 → sed 改 START 日期重跑（幂等）
- 回滚：`ln -sfn releases/20261130-1415 current` + 重启，零数据风险
