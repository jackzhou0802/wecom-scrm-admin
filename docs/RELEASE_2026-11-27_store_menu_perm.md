# 发布记录 · 2026-11-27 门店菜单权限对齐（release 20261127-1312）

- **时间**：2026-11-27 13:13（用户授权「按你的建议执行发布」，含重启）
- **提交**：`5d1bf06` fix(store-menu)（基于 86899ec 热更后的线上现状）
- **release**：`releases/20261127-1312`（current 已切换，13:13:33 重启，服务 active）；无迁移

## 上线内容（门店菜单权限补齐）

1. `GET /wecom/groups/store-options` 新增 `for_menu` 参数：
   - 菜单模式权限按 `wecom:stat:read` 校验（此前复用 `wecom:group:read`，角色去掉客户群权限时门店菜单会静默消失）
   - 非 ALL 档改按「可见成员归属门店」口径（复用 `_member_store_depts`），店长名下无可见群时门店菜单项保留
   - 默认模式（客户群筛选下拉）行为与权限完全不变
2. rbac 权限目录文案「统计看板」→「统计看板/门店分析」（角色权限配置页经 `/roles/perms` 自动同步）
3. 前端门店菜单注入改用 `?for_menu=1`；前端版本 `20261127f`

## 发布过程

| 步骤 | 结果 |
| --- | --- |
| 预检 | `wecom_sync_task` running=0（chatarchive 每 5 分钟 failed 为已知存量） |
| 基线比对 | 本地 86899ec vs 服务器 current，4 文件 md5（去 CR）4/4 一致 |
| 备版叠加 | current 为底复制到 releases/20261127-1312 + 叠加 4 文件，去 CR md5 与本地 HEAD 一致 |
| 静态验证 | py_compile 通过；import 验证 `for_menu` 已在 `list_group_store_options` 源码中 |
| 切换重启 | chown svc-wecom → `ln -sfn` → `systemctl restart`（13:13:33）→ active |
| 冒烟 | `store-options?for_menu=1` / 默认模式 / `store-daily` 未登录均 401（路由已注册）；启动日志无 error/traceback |

## 踩坑记录

- 路由函数直调（测试）时 `Query()` 默认值是 FieldInfo 实例、恒为真值——`for_menu` 改用普通标量默认 `False`（FastAPI 等价）；`stat_store_daily` 的 `trend_days` 仍是 `Query()`，其测试已显式传参。
- SSH 远程执行含多层嵌套引号的 `python -c` 会引号爆炸，改用 heredoc 从 stdin 喂脚本。
- 一次 `sudo bash -c ... python -` heredoc 调用 SIGTERM 无输出，重试即恢复（连接抖动）。

## 回滚

`sudo -n ln -sfn /opt/apps/wecom-admin/releases/20261127-1251 /opt/apps/wecom-admin/current` + `sudo -n systemctl restart wecom-admin`（需授权）。

## 版本链

… → 20261126-2135 → 20261127-0830 → 20261127-1251 →（热更 1256-static）→ **20261127-1312（=线上现状）**，前端 `20261127f`。分支 `feat/month-filter` @ `5d1bf06` = 线上全量。
