# 成员操作日志 · 技术方案（开发文档）

> 文档编号：TECH-OPERLOG ｜ 版本 v1.1 ｜ 2026-11-27
> 关联：《需求文档》PRD-OPERLOG、《原型设计思路》PROTO-OPERLOG
> 分支：`feat/member-oper-log`（**v1.1 勘误：原分支停在 01a5bbd 旧点，开工时从 `refactor/mysql-only` 最新（bb1332e，含 R2 + 排序修复）重新拉取**）

---

## 1. 总体架构

```
APScheduler (04:00 cron, task_type=oper_log)
        │ sync_runner.trigger("oper_log")
        ▼
runner._execute ──► OperLogClient(ContactsClient 扩展 POST)  ──► 企微 security/member_oper_log/list
        │                    │
        │                    └──► ContactsClient GET（department/list + user/simplelist，成员快照独立刷新）
        ▼
app/sync/member_oper_log.run_member_oper_log_sync
  ① 成员快照 upsert（wecom_member_oper_log_member，独立表）
  ② T-1 切 12 片（2h）× Semaphore(4) 并发拉取 + cursor 翻页
  ③ 明细 detail_hash 幂等 upsert（wecom_member_oper_log）
  ④ 日汇总重算（wecom_member_oper_log_daily：DELETE 日期 + INSERT）
  ⑤ 预警评估 R2/R3（wecom_oper_log_alert，独立 try/except 不反噬任务）
        ▼
前端看板 ──► /api/v1/wecom/oper-log/{overview,trend,types,alerts,detail,members}
```

**自包含原则（用户裁决）**：模块对存量代码的改动收敛为 5 个挂载点（scheduler 注册、runner 分发、main.py 挂路由、菜单注册、迁移 0008），不读写 wecom_member/部门树等业务表；成员姓名/部门用独立快照表。

## 2. 企微接口封装（wecom_client/oper_log.py）

```python
class OperLogClient(ContactsClient):
    """成员操作日志客户端：继承 ContactsClient（scope=app 自建应用 token，
    复用 token 获取/频控/40014/42001 失效重放），新增 POST 通道。"""

    OPER_LOG_PATH = "/cgi-bin/security/member_oper_log/list"

    async def _request_post(self, path, body) -> dict:
        # 镜像 contacts._request 的 token→频控→出站→errcode 分类→失效重放流程，
        # _do_post 用 httpx.AsyncClient.post(json=body)
        ...

    async def get_member_oper_log(self, start_time: int, end_time: int,
                                  cursor: str = "", limit: int = 400) -> dict:
        # 前置强制：end-start ≤ 7 天；limit ≤ 400
        # 返回 {"has_more": bool, "next_cursor": str, "op_list": [...]}（兼容 log_list 键名）
```

接口约束（官方文档 100178）：跨度 ≤7 天、回溯 ≤180 天、limit ≤400/页、限频 600 次/分钟（出站走进程级共享 pacer `get_shared_api_pacer()` 收敛）。

**前置配置（部署 checklist）**：企微管理后台 →「使用分析」→ API → 把应用加入「获取成员操作记录」可调用列表；应用可见范围 = 全员。未配置时接口返回权限类 errcode，任务 fail 并落台账（不算静默失败）。

## 3. 数据模型（迁移 0008）

四张新表，零外键（与全库一致）；MySQL 走 guarded alembic（`lock_wait_timeout=10`）。**v1.1 勘误：MySQL-only 重构（2543b47）后已无 SQLite 兜底，开发/QA 环境同样直连 MySQL，开发期建表走 create_all。**

### 3.1 wecom_member_oper_log（明细）
| 列 | 类型 | 说明 |
|---|---|---|
| id | BigIntPK | |
| oper_time | DateTime | 操作时间（行内 time 字段） |
| oper_date | Date | 冗余日期列（=oper_time.date，供日汇总/区间过滤） |
| userid | String(64) | 操作成员 |
| oper_type | Integer | 操作类型码（枚举映射接入后校准） |
| detail_hash | String(32) UK | `md5(userid|time|oper_type|payload排序JSON)`，幂等键 |
| payload | Text | 原始 payload JSON（脱敏后落库，异常消息走 sanitize） |
| creator/create_time/updater/update_time/deleted | 审计五件套 | |

索引：`uk_ol_detail_hash(detail_hash)`、`idx_ol_time(oper_time)`、`idx_ol_date_type(oper_date, oper_type)`、`idx_ol_user_date(userid, oper_date)`。

### 3.2 wecom_member_oper_log_daily（日汇总，看板聚合唯一数据源）
| 列 | 说明 |
|---|---|
| oper_date + userid + oper_type | UK `uk_old_date_user_type` |
| cnt | 当日该成员该类型次数 |
索引：`idx_old_date(oper_date)`。体量 = 成员×类型×天，聚合查询毫秒级。

### 3.3 wecom_member_oper_log_member（独立成员快照）
| 列 | 说明 |
|---|---|
| userid UK / name / dept_names / sync_date | 每日同步前经 ContactsClient 全量刷新（dept simplelist 去重 upsert） |
**不与 wecom_member 建立任何读写关系**（用户裁决）。

### 3.4 wecom_oper_log_alert（预警，按 P1 预警中心口径）
| 列 | 说明 |
|---|---|
| oper_date / rule_code(R2,R3…) / userid / level(high/mid) / detail(Text JSON) / status(pending/done) | 同日同规则同成员去重（UK：date+rule+userid） |

## 4. 同步引擎（app/sync/member_oper_log.py）

### 4.1 主流程
```python
OPERLOG_CONCURRENCY = int(os.getenv("SCRM_OPERLOG_CONCURRENCY", "4"))
OPERLOG_PAGE_LIMIT = 400          # 接口上限
OPERLOG_SLICE_HOURS = 2           # T-1 切 12 片
OPERLOG_LOOKBACK_MAX = 180        # 回溯上限（天）

async def run_member_oper_log_sync(db, client, task_id, target_date=None) -> str:
    # target_date：None → 昨日（cron）；指定 → 补拉该日（手动）
    # 1) _refresh_member_snapshot(db, client)   # 独立成员快照，失败仅 warning 不阻断
    # 2) 12 片并发：await asyncio.gather(*[_pull_slice(...)])，Semaphore(OPERLOG_CONCURRENCY)
    #    每片：cursor 翻页至 has_more=0；行归一化(time→oper_time/oper_date, userid, oper_type, payload)
    # 3) 明细 upsert：按 detail_hash 批量查存 → insert 新行 / update 旧行（审计字段刷新）
    # 4) 日汇总重算：DELETE WHERE oper_date=目标日 → INSERT GROUP BY (userid, oper_type)
    # 5) _evaluate_alerts_safe(target_date)     # 独立 try/except
    # 6) 任务计数：total=拉取行数, success=upsert 行数, fail=失败片数（remark 记失败片）
```

### 4.2 关键设计点
- **并发**：片级 Semaphore(4)；每片内部 cursor 串行翻页；出站速率由共享 pacer 收敛（600 次/分钟限频下 12 片×几页 远低于阈值）。
- **限频兜底**：捕获限频类 errcode（如 45009）→ 指数退避重试一次，仍失败记该片 fail。
- **幂等**：detail_hash 覆盖 (userid, time, oper_type, payload)；重复拉取 insert 冲突走 update。
- **部分失败**：失败片记入 fail 计数与 remark，任务状态 = fail>0 ? "failed" : "success"；补拉任意次均安全。
- **崩溃恢复**：复用 sync_runner 的 running 超时恢复口径（task 行 status 检查），无需独立 shard 表（片是纯内存概念，重跑即可）。

### 4.3 预警评估（v1 先 R2/R3）
```python
ALERT_RULES_V1 = [
    {"code": "R2", "desc": "单成员单日同一操作类型次数超阈值", "threshold_env": "SCRM_OPERLOG_ALERT_MEMBER_DAILY", "default": 3,  "level": "high"},
    {"code": "R3", "desc": "某操作类型全公司单日总量超阈值",   "threshold_env": "SCRM_OPERLOG_ALERT_TYPE_DAILY",   "default": 50, "level": "mid"},
]
```
- 评估源 = 日汇总表当日数据；同日同规则同成员去重 upsert；评估异常只记日志。
- R1/R4（敏感类型锚点）留 rule_code 占位，op_type 枚举校准后启用。

## 5. 任务注册与分发（存量文件挂载点）

| 文件 | 改动 |
|---|---|
| `app/sync/scheduler.py` | `SYNC_JOBS` 追加 `{"id":"sync_member_oper_log","task_type":"oper_log","hour":4,"minute":0,"desc":"成员操作日志拉取（每日 04:00，T-1）"}` |
| `app/sync/runner.py` | ① `TASK_TYPES` + `"oper_log"` ② `TASK_TYPE_LABEL["oper_log"]="操作日志"` ③ `TASK_SECRET_FIELD["oper_log"]="app_secret_enc"` ④ `_execute` 分发：`client = ContactsClient(...)`；`status = await run_member_oper_log_sync(db, client, task_id, target_date=stat_date)` |
| `app/main.py` | `from app.routers import oper_log` + `app.include_router(oper_log.router)` |
| `app/rbac.py` | `PERM_OPERLOG_READ = "wecom:operlog:read"`；三处登记（常量、ALL_PERMS、PERM_GROUPS「数据统计与预警」组）；角色集随 `PERM_STAT_READ` 同步（ops_manager/store_leader/ops_specialist/viewer） |

手动触发：`POST /api/v1/wecom/sync/oper-log?date=YYYY-MM-DD`（复用 sync_runner.trigger("oper_log", stat_date=…)，触发前 `has_running_task("oper_log")` 防重，冲突 409）。

## 6. 查询 API（app/routers/oper_log.py，前缀 /api/v1/wecom/oper-log）

| 接口 | 方法 | 说明 |
|---|---|---|
| `/overview?start&end` | GET | 日汇总聚合：total/操作人数/预警数/高风险数/人均 + 等长环比（(start-Δ, start-1) 对比）；行级 scope 注入 |
| `/trend?start&end` | GET | GROUP BY oper_date：all_cnt / risk_cnt 双序列 |
| `/types?start&end` | GET | GROUP BY oper_type：cnt + 涉及人数 |
| `/alerts?start&end&page` | GET | 预警列表（status 筛选） |
| `/detail?start&end&type&userid&page&page_size` | GET | 明细 LEFT JOIN 成员快照取 name/dept_names；`(oper_time)` 索引分页；CSV 导出复用现有 export 口径 |
| `/members` | GET | 成员快照下拉（筛选器数据源） |

行级权限：`userid ∈ scope.wecom_userids`（`get_visible_scope` 注入，与 stats 同口径）。所有接口 `require_perm(PERM_OPERLOG_READ)`；触发接口另要求 `PERM_SYNC_TRIGGER`。

## 7. 前端（static/index.html + static/js/admin.js）

- `index.html`：iconbar 新增一级菜单项（data-mod="operlog"）+ `<section class="page" id="page-operlog">` 区块（复用 card/kpi-grid/filters/chip/tag/table 组件，零新增 CSS）。
- `admin.js`：`MODULES.operlog = { name:"操作日志", subs:[{page:"operlog", name:"成员操作日志", perm:"wecom:operlog:read"}] }`；`onPageShown("operlog")` 钩子加载看板；逻辑含周期 chip（复用门店页模式）、趋势 sparkSVG（传 dates+label，悬浮 tooltip 为 20261127j 已修好的能力）、类型分布条形（div 宽度百分比）、预警表、明细表分页、同步按钮、CSV 导出。
- 版本号：**v1.1 勘误：20261127k 已被门店页 R2 占用，N1 发布时前端版本顺延为 20261127l（后续按发布顺序递增）。**

## 8. 测试方案

| 层 | 用例 |
|---|---|
| client 单测 | 跨度>7 天/limit>400 前置拦截；has_more 多页翻页；40014 失效重放；限频退避 |
| runner 单测 | 12 片并发结果合并；重跑幂等（同数据两次拉取 detail 行数不变）；失败片计数；成员快照失败不阻断 |
| 预警单测 | R2 阈值命中/边界（=3 命中、=2 不命中）；R3 全公司口径；同日去重 |
| API 单测 | 行级 scope 注入（SELF 只见本人）；环比等长区间计算；分页 |
| 迁移 | QA 库 up/down 演练（guarded 脚本 `.workbuddy/tmp-run-alembic-guarded.py`） |
| 语法 | `py_compile` 全量 + `node --check` |
| 联调 | 企微后台配置后手动拉 1 天，核对真实返回结构与 op_type 枚举 |

测试 mock 必须带真实响应键名（op_list/log_list 兼容）；本地跑测试用 `wecom-admin/.venv/Scripts/python.exe`。

## 9. 发布与回滚

1. 迁移 0008 guarded 执行（查 `wecom_sync_task` 无 running 后执行）；
2. 发布套路：服务器 current 为底（`cp -aL current/.`）+ 叠加本次文件 + 清 pycache + chown svc-wecom → `ln -sfn` 切换；
3. **授权重启**（后端改动必须重启生效；重启前查 running 任务）；
4. 重启后手动触发 1 天验证，再等 04:00 cron 自动跑；
5. 回滚 = 切回上一 release 目录 + 重启；0008 downgrade 仅 drop 四张新表。

## 10. 风险与校准项

| # | 风险/待办 | 处置 |
|---|---|---|
| 1 | 企微后台未配置可调用列表 → 全部任务 fail | 发布 checklist 第 0 步；任务台账可见错误码 |
| 2 | op_type 枚举未知 → 类型分布显示「类型 N」 | 首次真实数据后固化映射表（constants 集中一处） |
| 3 | R1/R4 锚点未定 | v1 仅启用 R2/R3，rule_code 占位 |
| 4 | 可见范围≠全员 → 部分成员日志缺失 | 页面数据范围提示（FR-B8） |
| 5 | 离职成员不在快照 → 明细姓名空 | 明细显示原 userid，快照表保留历史行（不物理删） |
