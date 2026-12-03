# 发布记录：客户群数据统计（92133）+ 运营看板改造

| 项 | 内容 |
|---|---|
| 发布时间 | 2026-11-26 08:15:21（重启窗口：等 #304 customer_delta 结束后执行，避开 08/38 定时增量） |
| 发布版本 | `releases/20261126-0810`（current 已切换），回滚目标 `releases/20261125-2200` |
| 分支 | `feature/group-stat-92133`（本地，HEAD `d1f46d9` 含静态版本号 20261126a） |
| 改动范围 | 18 个文件（新建 8 / 修改 10），以服务器 `20261125-2200` 为底覆盖；12 个被覆盖文件已备份至 `/backup/wecom-admin/pre-groupstat-20261126-081055.tar.gz` |

## 1. 发布前基线核验

- 12 个覆盖文件逐一 md5 对比：10 个与本地基线完全一致；runner.py / wecom_sync.py 差异仅为换行符；models.py 差异 = 基线含 moment WIP（服务器独有 0 行，覆盖安全）。
- 服务器 alembic 版本 0003；`0004_moment.py` 未在服务器 → 随本包一并上传打通迁移链（moment 三表为休眠表，运行代码不读写）。

## 2. 数据库迁移

- `0003 → 0004`（moment 三表 + idx_momr_* 索引）→ `0005`（`wecom_group_stat_daily`，17 列）。
- 迁移在切换版本前执行，旧代码不读新表，零风险。

## 3. 上线验证（全部通过）

- 手动触发 stats-group #307：success，38 批落库 3781 行（T-1 = 2026-11-25）。
- 查询端点出数：group-overview（近 7 日 chat_total=85,861 / 活跃群 448）、group-trend（points 结构正常）、group-owner-rank（首行带 owner_name「宝创客户经理李莲」+ store_name「长沙宝创」）。
- 05:30 定时任务 `sync_group_stat_daily` 注册成功（stderr 日志 08:15:23）。
- HTTP 探针：GET 三端点 401（鉴权正常）、POST 两端点 405（路由注册正常）、静态页 200（版本 20261126a 生效）。

## 4. 数据回填（group 先行）

- 任务 #309（group × 180 天，05-30 ~ 11-25）08:18 起跑，约 35 秒/天，预计 ~10:10 完成；幂等覆盖，中断重跑即续。
- **member 回填被 T10 结论阻塞，禁止执行**（见下节）。

## 5. T10 结论（R1 拍板，超出预期）

线上只读探针（92132 `get_user_behavior_data`，T-1 窗口）：
- 单成员调用：1 行，**无 userid 字段**（键：chat_cnt/message_cnt/new_contact_cnt/new_apply_cnt/negative_feedback_cnt/stat_time）
- 双成员调用：1 行总体聚合，无 userid 字段
- **线上 `wecom_stat_daily` 总行数 = 0**：W8 的 stats 任务自上线以来从未真正落库，但任务 status=success、remark 显示「3781 成员落库完成」——按返回行 userid 归属时代码把无 userid 的行全部跳过，形成 0 行假成功。
- 影响：看板成员统计页无数据（存量缺陷，与本次发布无关）。
- 待拍板修复方向：① W8 改逐成员单查（3781 次/日，量级可接受，逐行归属明确）；② 与企微确认批量调用返回格式（防腐层 docstring「联调固化：返回含 userid」与实测矛盾）；③ 修复前不做 member 回填。

## 6. 遗留与已知问题

1. **回填任务运行中 status 提前显示 success**：`run_group_stat_sync` 经 count_task=False 的 tracker 仍逐日覆盖 task.status/remark —— 运行中显示 success、且重启 guard（查 status='running'）看不到回填任务。建议下个版本修复（count_task=False 时不写 status/remark）。修复前纪律：**回填运行期间（约 2 小时）不要重启服务**。
2. 历史日期（约 2026-06 中旬以前）企微返回全零行（带群主归属、指标全 0）并如实落库——建议与企微管理后台「客户群数据」对账确认企微侧该时段确无数据；若是「企微开通群聊数据统计较晚」所致属预期。
3. 会话存档每 5 分钟 failed：存量已知问题，未处理。
