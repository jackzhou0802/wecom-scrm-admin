# 发布说明 · P1 轻量操作预警独立页（预警中心一期）

> 发布日期：2026-11-30 14:22 ｜ 发布版本：`releases/20261130-1415`（current）｜ 分支：`feat/alert-center`（@48d6656，基于 20261130-1330 = 1385a87）

## 一、背景

20261130-1110 上线的成员操作日志（M1+M2）只把预警做成了操作日志页内区块：预警「只能看、不能处理」，无独立入口，阈值不可见。本版本按用户裁决的三项决策补齐轻量闭环：

1. **新增独立权限点**（`wecom:alertcenter:read` / `wecom:alertcenter:manage`，与旧 W8 `wecom:alert:*` 数据预警体系分离）
2. **阈值只读展示**（DB 热配置留待完整 P1）
3. **本期加「标记已处理/退回」**（PATCH 状态流转）

页面命名定为「**操作预警**」（挂「数据统计」二级菜单），避免与既有 W8「预警中心」页重名混淆。

## 二、改动范围（6 文件，无迁移）

| 文件 | 改动 |
|---|---|
| `app/rbac.py` | 新增 `PERM_ALERTCENTER_READ/MANAGE` + ALL_PERMS + 权限点目录（数据统计与预警组） |
| `app/schemas.py` | 新增 `OperLogAlertStatusUpdate`（status: pending/done，pattern 校验） |
| `app/routers/oper_log.py` | 新增 `GET /alert-rules`（env 阈值只读，复用 `app.sync.member_oper_log` 默认常量）+ `PATCH /alerts/{id}`（行级 scope 收敛，R3 哨兵并入可见域，幂等 changed 标记） |
| `static/index.html` | 新增 `page-operalert` 页面区块（KPI 三卡 + 阈值说明条 + 列表含操作列）+ 版本升 20261130q |
| `static/js/admin.js` | MODULES.stat 加 `operalert` 子页 + `loadOperAlertCenter()` 全套（阈值/概览/列表/流转）+ 版本 20261130q |
| `tests/test_w18_operalert_center.py` | 新增 W18（W17 已被 1385a87 流失事件流水占用，改名 W18） |

**无迁移**：复用 0008 的 `wecom_oper_log_alert`（只有 status 字段，本期不记处理人/时间）。

## 三、验证证据

- **W18 新增测试（服务器 QA 库 wecom_admin_qa_roleperm 实测）：15/15 PASS**——阈值默认/env 覆盖/非法值回退、PATCH 流转/幂等/404、SELF 档行级（本人可处理、他人 403、R3 哨兵并入）
- **W16 回归：36/36 PASS**（oper-log 既有接口无回归）
- **线上 E2E 冒烟（发布后）**：`/alert-rules` 200（R2=3 / R3=50）；`/alerts` 200（**pending 96 条真实数据**，11-29 数据评估产物）；PATCH 404/422 边界正确；index 含 `page-operalert` 且版本 20261130q
- **权限补录（官方 API `PUT /auth/roles/{code}`，GET 复验通过）**：
  - `wecom:alertcenter:read` → admin(33→35)、ops_manager(22→24)、store_leader(16→17)、ops_specialist(15→16)、viewer(11→12)
  - `wecom:alertcenter:manage` → admin、ops_manager

## 四、发布记录

- 14:14 构建发布目录（cp -aL current + 叠加 6 文件，md5 六处 100% 一致）
- 14:22 重启预检 running 任务 0 → `ln -sfn releases/20261130-1415 current` → `systemctl restart wecom-admin` → active，健康检查通过（经用户授权）

## 五、回滚

- 代码：`sudo ln -sfn /opt/apps/wecom-admin/releases/20261130-1330 /opt/apps/wecom-admin/current && sudo systemctl restart wecom-admin`
- 权限：新权限点残留无害（旧代码不识别）；如需清理经同一 API 移除
- 数据：PATCH 只改 status 位，无删除操作；无需数据回滚

## 六、遗留 / 后续

- 阈值调整仍走 `conf/.env`（`SCRM_OPERLOG_ALERT_MEMBER_DAILY` / `SCRM_OPERLOG_ALERT_TYPE_DAILY`）+ 重启；DB 热配置属完整 P1
- `wecom_oper_log_alert` 无 handled_by/handled_at 列（本期 PATCH 不记处理人），需审计时加迁移
- 明早 04:00 oper-log 首次自动同步后观察 R2/R3 评估与 op_type 枚举校准（M3 依赖一周真实数据）
