# RELEASE 2026-12-01 V1.0 — 工作台首页 / KPI 时序快照 / 操作审计

## 内容（feat/v1-dashboard-audit @ 51cdd96，基线 d557df1 + 热更 cfde589）

> 注：51cdd96 = 93c0ec7（M3 完成提交）+ 前端排版美化（--border-3 等坏变量修复，仅 static 3 文件）。

- **M0 迁移 0012**：`wecom_kpi_snapshot`（uk_snap_metric_date_store 幂等）+ `wecom_audit_log`；新增权限点 `system:audit:read`
- **M1 快照**：每日 06:00 固化全司 5 项存量 KPI（口径复用 stats.py，`kpi_snapshot_daily` 任务），失败任务置顶告警
- **M2 工作台首页**：`GET /api/v1/wecom/dashboard/summary` 聚合接口 + page-dashboard（权限 wecom:stat:read）
- **M3 操作审计**：`app/audit.py` 独立会话埋点 + rbac deny 埋点 + 7 处 view 埋点；`/wecom/audit/logs|export` 只追加台账（`system:audit:read` 仅 admin/ops_manager）；前端 page-audit
- 前端版本 20261201e（包含热更 cfde589 20261201d 中文化）

## 测试

W23 33/33、W21 24/24、W22 18/18（服务器 QA 库 wecom_admin_qa_roleperm，QA 目录 /tmp/msd_qa/wecom-admin 已同步 93c0ec7）。

## 发布记录（2026-12-01）

- diff 基准：current=20261130-2125（后端 7 文件 md5 = d557df1；静态 2 文件 = cfde589 热更，已含于 93c0ec7 历史）→ 23 差异文件（20 个上服务器 + 3 tests 本地）
- release 目录 `releases/20261201-0835`（cp -aL current 为底 + 20 文件叠加 + 清 pycache），20/20 md5 一致
- 迁移 0012 在新 release 目录内 guarded 执行（lock_wait_timeout=10）：0011→0012 成功，两表 + uk 索引就位
- **发布顺序修正**：权限补录必须在切换重启后做（`_validate_perms` 校验依赖运行代码的 ALL_PERMS，旧代码会拒绝新权限点）
- 等待定时增量 #1051 完成后切换 + 重启（用户 08:26 授权「发布」）
- **发布后自查纠偏**：发现分支头部 51cdd96（前端排版美化，static 3 文件）未含在 93c0ec7 archive 中 → sudo cp 补叠 + 3/3 md5 验证（静态 no-cache 即时生效，无需重启）。教训：**搭 release 前先确认分支头部 = 目标提交，git archive 必须用分支 HEAD 而非记忆中的里程碑号**。

## 发布后 checklist

- [ ] 权限补录：admin / ops_manager 增 `system:audit:read`（官方 API PUT roles/{code}）
- [ ] 冒烟：dashboard/summary、audit/logs、scheduled-jobs 含 kpi_snapshot_daily、前端 20261201e
- [ ] 12-02 早看 06:00 快照首跑

## 回滚

切回 `releases/20261130-2125` + 重启；0012 两表保留无害。
