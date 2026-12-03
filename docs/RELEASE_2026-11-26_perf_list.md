# RELEASE 2026-11-26 列表/看板慢查询修复（迁移 0006 + 客户列表两段式取页）

- 分支：`perf/list-query-index` @ `0936b11`（基线 `f0f45ca`；发布代码基线对位 `feature/group-stat-92133` @ `547a09e`）
- release 目录：`/opt/apps/wecom-admin/releases/20261126-1440`（current）
- 用户授权：2026-11-26「按你的意见执行」+「回填结束后重启」
- 分析与基准：`docs/perf_list_query_2026-11-26.md`

## 1. 执行时间线

| 时间 | 动作 |
|---|---|
| 14:21–14:40 | 发布前冲突复核：perf 3 个提交叠到 `547a09e` / `feature/moment` 均 0 冲突；合并结果上 W4×2/W6×2/W12/member_skip/tag_contract/W9/W10×2（服务器）+ W8/W11（本地）全过 |
| 14:39 | 构建 `releases/20261126-1440`：`cp -aL current/.` 解引用复制 + 叠加 6 个文件，清 `__pycache__`，属主 svc-wecom；与 current 的差异恰为 2 替换 + 4 新增 |
| 14:40:33–41 | 业务库 `alembic upgrade head`：0005 → 0006（带保护启动器，见 §4），服务未重启 |
| 14:57:11 | 回填 #373 于 14:51:55 结束后，切换 current 并 `systemctl restart`，中断 < 1s；14:57:13 调度与轮询器全部挂载，重启后 0 条 ERROR |

## 2. 叠加文件（相对 `20261126-1330`）

| 文件 | 类型 |
|---|---|
| `app/routers/customers.py` | 替换（取页抽 `_fetch_customer_page`，两段式等价改写；+52/−13 行） |
| `app/models.py` | 替换（仅 +7 行：两个覆盖索引定义与注释） |
| `migrations/versions/0006_customer_follow_covering_index.py` | 新增 |
| `tests/test_w12_list_perf.py`、`tests/qa_w12_report.txt` | 新增 |
| `docs/perf_list_query_2026-11-26.md` | 新增 |

## 3. 实测效果（admin 实测，单位秒）

| 接口 | 优化前（12:37） | 仅加索引（14:41，#373 回填运行中） | 新代码（14:58） |
|---|---|---|---|
| `GET /wecom/customers` 客户列表首页 | 9.1 ~ 9.6 | 4.4 ~ 4.6 | **0.85 ~ 1.6** |
| `GET /stats/overview` 看板指标卡 | 5.4 ~ 6.4 | 2.8 ~ 3.3 | **1.55 ~ 3.33** |
| `GET /wecom/groups` 客户群列表 | 0.15 | 0.15 | 0.15 |

- 客户列表响应体 5594B，与旧代码 4 次测量逐字节同大小 → 返回数据未变。
- 库里各条 SQL 分开计时（14:43，业务库真实表）：看板·客户总数 1.9~2.4 → **0.19**（执行计划确认走 `idx_cf_status_customer_add` 覆盖索引）；客户列表旧取页 2.2~2.7、新取页 **0.49**。
- 写入锁冲突：朋友圈回填脚本 PID 71278 已于 14:35 前结束，之后 20s 采样行锁等待 +0。

### 预估更正（留档）

发布前预估「仅加索引后看板 ≈0.2s、列表 ≈2.2s」。实测看板为 2.8~3.3s：**预估把整个接口耗时都算在了「客户总数」一条 SQL 上，是错的**。`overview` 还包含对 `wecom_stat_daily` 的 4 条聚合，其中 30 天趋势序列单条就要 0.88s（见 §6 遗留）。

## 4. 迁移执行方式（带保护）

`lock_wait_timeout` 实例默认 31536000s：DDL 若遇事务占表会无限等待并把后续查询全部堵在后面。本次用带保护的启动器执行（`.workbuddy/tmp-run-alembic_guarded.py` 口径，未入库）：

- 连接建立后校验 `SELECT DATABASE()` 必须是 `wecom_admin`，否则断开；
- 会话级 `SET SESSION lock_wait_timeout=10`，拿不到 MDL 即失败退出；
- 在待命 release 目录内以 svc-wecom 运行，先 `current`（只读）试运行确认保护生效，再 `upgrade head`。

## 5. 回滚

- 代码：`ln -sfn /opt/apps/wecom-admin/releases/20261126-1330 /opt/apps/wecom-admin/current && systemctl restart wecom-admin.service`（需授权；先确认 `wecom_sync_task` 无 running）。
- 索引（一般不需要，纯增益）：在 `20261126-1440` 目录内 `alembic downgrade 0005`，或直接 `DROP INDEX idx_cf_status_customer_add, idx_cf_member_status_customer ON wecom_customer_follow`。
- 两步互相独立：旧代码 + 新索引可运行（14:40–14:57 即此状态）；新代码 + 无索引也能运行（仅慢）。

## 6. 遗留与后续

1. **看板 `overview`/`trend` 仍 1.1~3.3s**：30 天序列按 `stat_date` 取约 19 万行再逐行回表求和（0.88s），buffer pool 仅 128MB。候选：`wecom_stat_daily` 加覆盖索引 `(stat_date, new_contact_cnt, negative_feedback_cnt)`；需先在影子表验证。`member-rank` 约 2.0s 未分析。
2. **接口耗时波动大**（同一接口 0.85~1.6s / 1.55~3.33s）：各条 SQL 合计仅约 0.55s（列表）/1.2s（看板），差额在服务进程内——回执轮询器等后台协程与请求争用（重启后服务 CPU 50~60%）。未定位，未处理。
3. 全量可见域（3700 成员）计数仍 3.5s+（需改 `apply_follow_member_scope`）。
4. 客户增量同步（每 30 分钟）：#373 运行期间 14:38 的那一次被互斥跳过（未产生任务，已核实）；重启后 interval 自 14:57:13 重新计时，下一次为 15:27。属预期。
5. 会话存档同步每 5 分钟仍 failed（`企微响应非 JSON`，历史遗留，本次未处理）。
