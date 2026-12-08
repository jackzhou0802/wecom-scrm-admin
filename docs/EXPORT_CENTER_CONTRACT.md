# 异步导出中心契约（feat/async-export-center，2026-12-08）

> 需求：解决大批量导出（如导出全部客户数据）时前端卡顿/卡死。数据整理、加工、
> 文件生成全部移到后端；前端只收集筛选条件、展示范围/状态/进度、下载。

## 一、改造前的问题（证据）

改造前 6 处导出全部是「前端循环分页拉取 + 内存 concat + 前端拼 CSV/Excel + Blob 下载」：

| 位置 | 行为 | 后果 |
|---|---|---|
| `btn-cust-export-filter` | 每页 100 循环拉全量 | 62 万客户 = **6200 次串行请求** + 全量驻留内存 |
| `lossExportExcel` | 1 万行上限，前端拼 Excel XML | 截断 + 页面阻塞 |
| `storeExportCsv`（rank/owner/loss） | 循环拉页 | 阻塞 |
| `operExportCsv` | 5000 行上限 | 截断 |
| `msdExportCsv` | 5000 行上限 | 截断 |
| `audit.py::/export`（后端同步） | 一次性 `limit(20000)` 内存生成 | 阻塞 worker |

## 二、架构

```
前端                     后端 API                    后端引擎（线程池）
─────                   ────────                    ─────────────────
收集筛选条件
  │
  ├─ POST /preview ────► count() ─────────────────► 展示「将导出 N 条」
  │
  ├─ POST /  ──────────► 校验权限+可见域
  │                        落 wecom_export_task(pending)
  │                        submit(task_id) ─────────► 独立线程执行
  │   ◄── task_id ─────                               ├ 按 user_id 重解析可见域
  │                                                   ├ 游标分批取数
  ├─ GET /{id} 轮询 ──► 读 processed/total ◄──────── ├ 流式写 CSV
  │                                                   ├ 每批回写进度
  │                                                   └ success/failed + error_msg
  └─ GET /{id}/download ► FileResponse（流式，不占内存）
```

### 关键设计决策

| 决策 | 理由 |
|---|---|
| **任务表持久化** | 进程重启/崩溃后任务不丢，进度可查 |
| **独立 ThreadPoolExecutor** | 导出是同步 DB 密集型；跑在事件循环上会拖死全站响应 |
| **游标分批（keyset）** | 62 万行 OFFSET 深翻页呈 O(n²)；实测 OFFSET 0→30 万 耗时 43→558ms |
| **流式写盘** | 内存峰值只与 batch 成正比，与总量无关（实测 5 万行仅 +23MB） |
| **可见域不落库快照** | 执行时按 `user_id` 重新解析，权限回收即时生效，杜绝「提交后越权导出」 |
| **权限点二次校验** | 引擎内再校验一次，防绕过路由层直投任务 |
| **并发闸门** | 默认同时 2 个，队列上限 10，防止多人导出打满 DB |
| **CSV + UTF-8 BOM** | Excel 直接打开中文不乱码；统一格式（流失明细由 .xls 改 .csv） |
| **外部联系人脱敏** | `mask_euid` 与前端同口径，导出文件不落明文 |

## 三、API（前缀 `/api/v1/wecom/exports`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/types` | 可用导出类型 + 所需权限（前端按权限隐藏按钮） |
| POST | `/preview` | 预览待导出行数（不落任务、不生成文件） |
| POST | `/` | 提交任务，立即返回 task_id |
| GET | `/` | 我的任务列表（最近 N 条） |
| GET | `/{id}` | 单任务进度（前端轮询） |
| GET | `/{id}/download` | 下载文件（流式） |
| DELETE | `/{id}` | 删除任务 + 清理文件 |

**鉴权**：全部端点 `require_auth`；提交/预览按导出类型的权限点校验；
**任务只能被提交人本人访问/下载**（非本人一律 404，防任务 id 猜测越权）。

### 状态机

`pending` → `running` → `success` / `failed`；`success` 文件过期后 → `expired`

## 四、导出类型注册表

| export_type | 中文名 | 权限点 | 数据源 | 改造前前端位置 |
|---|---|---|---|---|
| `customers` | 客户列表 | `wecom:customer:read` | `wecom_customer` + 跟进/标签 | `btn-cust-export-filter` |
| `loss_detail` | 客户流失明细 | `wecom:stat:read` | `wecom_follow_loss_event` | `lossExportExcel` / `storeExportCsv('loss')` |
| `member_rank` | 成员排行 | `wecom:stat:read` | `wecom_stat_daily` + 本地新增 | `storeExportCsv('rank')` |
| `group_owner_rank` | 群主排行 | `wecom:stat:read` | `wecom_group_stat_daily` | `storeExportCsv('owner')` |
| `oper_log` | 操作明细 | `wecom:operlog:read` | `wecom_member_oper_log` | `operExportCsv` |
| `moment_store_daily` | 朋友圈门店日报 | `wecom:stat:read` | `wecom_moment_store_daily` | `msdExportCsv` |

### 口径一致性（硬约束）

- 客户导出**复用** `app/routers/customers.py::build_customer_query`（列表筛选逻辑已抽函数），
  与列表**逐条同口径**——禁止导出另写一份筛选拼装。
  回归证据：`tests/qa_customers_refactor_regression.py` 31 组参数组合新旧实现结果集完全一致。
- 其余导出器复用对应路由的 helper（`_scoped_stat_stmt` / `_scoped_group_stmt` /
  `_group_store_guard` / `_store_filter_userids` / `_page_store_names` / `loss_type_name` /
  `oper_type_name`）。

### 已知口径差异（有意为之）

**客户导出的行顺序**按主键游标（`id desc`），**不是**列表的「最早跟进时间 desc」。
原因：按跟进时间排序无法走游标，62 万行会退化成全表物化。
**行集合完全一致**，仅顺序不同。

## 五、配置（env）

| 变量 | 默认 | 说明 |
|---|---|---|
| `SCRM_EXPORT_DIR` | `<项目根>/var/exports` | 导出文件目录（生产建议挂独立数据盘） |
| `SCRM_EXPORT_MAX_CONCURRENT` | `2` | 同时执行的任务数 |
| `SCRM_EXPORT_MAX_PENDING` | `10` | 队列上限（超出返回 429） |
| `SCRM_EXPORT_BATCH_SIZE` | `2000` | 单批取数行数 |
| `SCRM_EXPORT_MAX_ROWS` | `2000000` | 单任务导出行数上限 |
| `SCRM_EXPORT_TTL_HOURS` | `24` | 文件保留时长 |
| `SCRM_EXPORT_PROGRESS_EVERY` | `1` | 每 N 批回写一次进度 |

## 六、定时任务

- **导出文件过期清理**：每日 03:30（`export_cleanup` job），清理过期文件并置 `expired`。
- **启动期崩溃恢复**：残留 `running`/`pending` 任务置 `failed`（否则前端永远显示「执行中」）。

## 七、数据库

迁移 **0026**：`wecom_export_task`（20 列 + 3 索引）。

⚠️ MySQL 8 不允许 TEXT 列带 DEFAULT → `params` 无 `server_default`，由应用层显式写入。

## 八、前端

- 新增 `static/js/export-center.js`（v=20261208a）+ 顶栏「导出任务」入口 + 任务面板弹层。
- 6 处导出按钮全部改为提交后端任务；`admin.js` 移除 `downloadXls`（前端不再拼 Excel XML）。
- `_downloadCsv` 仅保留给「导出所选」小批量场景，并加 **2000 行硬上限**保护，
  超限引导改用「导出筛选结果」。
- **标签库/标签分布导出仍在前端**（数据量千级，已有 2.5 万行上限，非大批量场景）。

## 九、验证记录（2026-12-08）

| 项目 | 结果 |
|---|---|
| 功能冒烟（QA MySQL） | `tests/qa_export_center.py` **36/36 PASS** |
| 客户列表重构回归 | `tests/qa_customers_refactor_regression.py` **4/4 PASS**（31 组参数对拍） |
| 规模压测（QA，5 万合成客户） | 19.0s / 2,630 行/秒 / 内存增量 **+23MB** / 进度单调 / 文件 50,000 行无漏重 |
| 生产只读性能探针（43.2 万客户） | keyset 稳定 ~42ms/批；OFFSET 0→30 万 劣化 43→558ms；count 53ms；加工 ~1 万行/秒 |

**全量 43 万客户导出预估**：约 2~3 分钟，内存峰值与总量无关。

## 十、扩展方式

新增导出类型：
1. 在 `app/exports/exporters.py` 实现 `count` + `iter_batches`（**必须游标分批**）+ `headers` + `filename`，`register(Exporter(...))`
2. 权限点用既有 `PERM_*` 常量
3. 前端调 `startExport("<type>", params)`
4. 补 `tests/qa_export_center.py` 的口径一致性断言

## 十一、回滚

- 代码回滚：`ln -sfn releases/<上一版> current && systemctl restart wecom-admin`
- 新表 `wecom_export_task` 保留无害（旧代码不读它）；如需彻底清理：`alembic downgrade 0025`
- 回滚后前端导出按钮会调用不存在的端点 → 必须**同时回滚前端静态文件**
