# 发布说明 · 朋友圈日报降 API（批量落库）+ 30 天回填 + 门店明细列排序

> 发布日期：2026-12-01 ｜ 发布版本：`releases/20261201-1115`（09:26 重启）与 `releases/20261201-1145`（11:44 重启，current）｜ 分支：`feat/moment-bulk-upsert`（@eebfd37，基于线上 79c8b60 = releases/20261201-0920）

## 一、背景

1. **API 调用频次过高**（用户裁决）：20261201-0920 版日报 job 稳态每天约 125 次企微 API（五阶段全拉），且「可见客户数/评论/点赞」本地无表，日报未引用本地数据。经 AskUserQuestion 拍板方案 A：补 2 张明细表 + 日报本地聚合 + 回填近 30 天历史。
2. **回填落库过慢**（回填实测暴露）：ORM 逐行 upsert ~400 行/s 且吃满单核 GIL，百万级明细落库需数小时。改造为 MySQL 原生批量 upsert。
3. **门店明细列排序**（新需求）：门店×日明细表点击列头按正/倒序排列。

## 二、改动范围

### 提交 6a7c02f（perf：明细落库批量化，发布 20261201-1115）

| 文件 | 改动 |
|---|---|
| `migrations/versions/0013_moment_visible_interaction.py` | 两新表：`wecom_moment_visible_detail`（可见客户行级，uk: moment_task_id+member_userid+target_key）+ `wecom_moment_interaction`（pair 级评论/点赞数，兼作「该 pair 已完整同步」幂等标记） |
| `app/models.py` | 对应两 model |
| `app/sync/moment_receipt.py` | 新增 `bulk_upsert_visible_details` / `bulk_upsert_send_details`（`INSERT ... ON DUPLICATE KEY UPDATE` 分块 500 行）；`refresh_moment_task` 阶段②-a/②-b 热路径改攒批落库；修潜伏 bug `sanitize_errmsg(exc)` → `sanitize_errmsg(str(exc))`；poller 落库可见/互动明细 |
| `app/sync/moment_display.py` | `_fetch_pair` cursor 分页拉全量（页帽 env `SCRM_MOMENT_REACH_MAX_PAGES` 默认 50）；日报 pair 集改本地 receipt 优先（个人发表仍内存拉取）；稳态 api_calls 125→30 次/天 |
| `tests/test_w24_moment_local_agg.py` | 新增 W24：32 项（本地 0 API / 补拉落库 / poller 幂等 / 失败不写标记 / 稳态 api_calls=4） |

### 提交 eebfd37（feat：门店明细列排序，发布 20261201-1145）

| 文件 | 改动 |
|---|---|
| `app/routers/stats.py` | `/store-moment-daily` 加 `sort_by`（白名单 13 列）/`sort_dir`（pattern 校验）；明细改内存排序+切片分页（rows 汇总本就全量，免二次 SQL）；派生列 `deliver_rate`/`store_name` 支持；非法值静默回退默认；次级键 stat_date 降序+门店升序保证翻页稳定 |
| `static/js/admin.js` | 明细表头复用 `_storeSortTh` 范式（▲▼ 箭头 + `th.sortable` hover）；`msdState` 加 order/dir；同列再点切换方向、异列默认降序、回第一页；翻页保持排序。「命中预警」派生列不参与 |

## 三、验证证据

- **W24 32/32、W20 20/20、W20b 18/18、W21 24/24、W22 18/18、W23 33/33 全绿**（6a7c02f）
- **W19 43/43 全绿**（eebfd37，含 store-moment-daily 默认排序路径无回归）
- **迁移**：0012→0013 成功（在含新迁移文件的 release 目录内跑，吸取 12-01 上午教训）
- **发布 md5**：两次发布均逐文件验证（1115：2 文件；1145：stats.py=76d672e4，admin.js=01bbf064）
- **线上冒烟**：重启后调度器 8 job 挂载、朋友圈对账 fetched=259 matched=259；`sort_by` 参数请求返回 401（鉴权正常拦截，路由已加载）

## 四、30 天回填记录（2026-10-27 ~ 2026-11-29，34 天全部完成、0 失败）

- 明细表 `wecom_moment_visible_detail` 首拉落库至 **330 万行**（一次性成本；之后重跑同一天仅 ~70 次 API，稳态日报 ~30 次/天）
- **调参经验**：8 天并行 × API 并发 5（SCRM_MOMENT_DISPLAY_CONCURRENCY）最优，~650 次/分钟、45033 仅 16 次；10 天并行×并发 12 触发限流风暴反而慢
- **死锁教训（重要）**：多并行天批量 INSERT 在 `wecom_moment_send_detail` 索引 gap lock 冲突 → 7 天 1213/1205 failed；**串行重跑幂等修复**（interaction 标记跳过已落库 pair）。后续大范围回填一律串行或降并行
- 11-30 及当天数据由 08:50 定时 job 正常产出，未回填

## 五、发布记录

- 09:24 搭 releases/20261201-0920（79c8b60）→ 09:26 经授权重启（上一发布）
- 11:15 搭 releases/20261201-1115（6a7c02f）→ 11:14 用户授权「直接打断重启」（打断 running customer_delta 1055，属 30 分钟增量、无状态残留）
- 11:44 搭 releases/20261201-1145（eebfd37）→ 11:44:15 经授权重启（PID 250331）
- admin.js 属 static/ 热更新：11:42 先行覆盖 current/static（排序在 1145 重启后端后生效）
- 12:44 经授权重启发布 d06d148 计数落表版 releases/20261201-1245（迁移 0014 head；重启后验证：300 任务/297 cnt>0/SUM=3,519,725，抽查 8 任务列值 vs send_detail 实时 COUNT 全一致，8 点查 0.117s）

## 六、回滚

- 代码：`ln -sfn releases/20261201-0920 current && systemctl restart wecom-admin`
- 迁移表保留无害（旧代码不读 0013 两表）
- 排序参数旧后端自动忽略，前端先行上线无兼容风险

## 七、遗留 / 后续

- partial 天少量 fail_pairs（每对未完整同步不写 interaction 标记）由 poller/下轮日报自动补
- 12-02 早观察：06:00 KPI 快照首跑、08:50 日报新代码首跑、dashboard 快照空窗应消除
- 命中预警列排序未支持（alert_rules 为派生列表）；如需可按预警规则数排序
- 死锁加固（可选）：批量 upsert 捕获 1213/1205 重试，当前串行重跑流程已可覆盖
