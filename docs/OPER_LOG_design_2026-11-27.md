# 成员操作日志 · 产品文档与开发方案

> 版本 v1.0 ｜ 2026-11-27 ｜ 依据官方文档 developer.work.weixin.qq.com/document/path/100178
> 需求口径（用户裁决）：每日 **04:00** 拉取前一天日志（排在 03:00 通讯录同步之后）；**成员维度独立建表存储，不与 wecom_member 等既有业务表挂钩**；页面按需查看；独立一级大菜单看板（周/月/年/自定义周期）；考虑接口与页面性能，拉取可多并发。

---

## 一、产品文档

### 1.1 背景与目标

企微「获取成员操作日志」记录成员在企微侧的敏感操作（登录设备变更、更换手机号/微信号、添加/删除外部联系人、封禁等），是**账号安全审计 + 客户资产保护**的数据源。本功能目标：

1. **留痕**：每日自动落库前一日全员操作日志，本地持久化不受企微 180 天保留限制；
2. **看见**：独立看板按周期（周/月/年/自定义）查看操作分布、趋势与明细；
3. **预警**：对高风险操作模式自动生成预警（出现即报 + 阈值异常）；
4. **闭环衔接**：预警表按 P1「预警中心」口径设计，后续直接并入。

### 1.2 用户与权限

| 角色 | 权限点 | 行级范围 |
|---|---|---|
| admin / ops_manager | `wecom:operlog:read`（新增） | 全量 / 下属 |
| store_leader / ops_specialist / viewer | 同上（与 `wecom:stat:read` 同步开放） | 本门店 / 本人 |
| 手动触发同步 | `wecom:sync:trigger`（复用现有） | — |

行级过滤口径与统计看板一致：日志 `userid ∈ 可见成员集合`（字面量 IN 注入 SQL）。

### 1.3 页面设计（独立一级菜单「操作日志」，单页四区块）

```
┌──────────────────────────────────────────────────────────┐
│ 成员操作日志看板     [日期输入] [同步前一天] [刷新]          │
├─ 周期筛选 chip：最近7天 / 按周 / 按月 / 按年(自然年) / 自定义(≤180天) ──
│                                                              │
│ ① 指标卡 ×5（附等长环比）                                    │
│   操作总数 · 操作人数 · 预警数 · 高风险操作数 · 人均操作数      │
│ ② 每日趋势（sparkSVG 双线：全部操作 vs 高风险操作，hover tooltip）│
│ ③ 操作类型分布（横向条形，点击类型联动④筛选）                   │
│ ④ 预警列表（时间/成员/规则/级别/状态）                         │
│ ⑤ 明细表（时间/成员/部门/类型/内容摘要；类型·成员筛选；分页；CSV 导出）│
└──────────────────────────────────────────────────────────┘
```

- **按需查看**：明细默认加载当页（50 行），筛选条件变化即查；趋势/分布走日汇总表秒级返回；
- **手动同步**：日期输入留空=拉昨日（T-1）；填历史日期=补拉该日（幂等覆盖，≤180 天）；
- 视觉沿用现有 B 端浅色紧凑规范（card/kpi/chip/tag 组件零新增）。

### 1.4 预警规则（v1，阈值需业务校准）

| 规则 | 判定 | 级别 |
|---|---|---|
| R1 敏感操作出现即报 | 新设备/副设备登录、更换手机号、换绑微信号类操作类型 | 高 |
| R2 单成员单日同类操作超阈值 | 同一成员同一操作类型单日 ≥3 次（env 可调） | 高 |
| R3 单日类型总量异常 | 某操作类型全公司单日 >50 次（批量导流/批量删除嫌疑） | 中 |
| R4 凌晨敏感操作 | 00:00–06:00 的 R1 类操作 | 中 |

> ⚠️ R1/R4 的锚点是具体 op_type 枚举值——**首次接入后按接口真实返回的枚举校准**（见 5.4 校准项）。v1 先落 R2/R3（不依赖枚举语义）。

### 1.5 不做（本期边界）

- 不做实时推送（站内预警列表即可，企微群机器人推送留给 P1 预警中心）；
- 不做日志全文检索/语义分析（依赖会话存档，另行立项）；
- 不与 wecom_member/部门树联动展示（成员名/部门用本模块独立快照）。

---

## 二、开发方案

### 2.1 接口约束（官方文档 100178）

| 项 | 约束 |
|---|---|
| 接口 | `POST /cgi-bin/security/member_oper_log/list`（自建应用 token，scope=app） |
| 时间窗 | start_time/end_time 秒级时间戳，**跨度 ≤7 天**，最早回溯 **180 天** |
| 分页 | cursor 游标 + limit ≤400/页，按 `has_more` 翻页 |
| 限频 | 600 次/分钟（进程级共享 pacer 收敛，足够） |
| 前置配置 | ① 企微后台把应用加入「获取成员操作记录」可调用列表；② 应用可见范围=全员。**只返回可见范围内成员的日志** |

### 2.2 调度与同步设计

| 项 | 方案 |
|---|---|
| 定时 | `SYNC_JOBS` 新增 `{id:"sync_member_oper_log", task_type:"oper_log", hour:4, minute:0}`——排在 03:00 通讯录之后 |
| 时间分片 | T-1 按 2 小时切 12 片，每片 cursor 翻页（limit=400） |
| 并发 | 片级 `asyncio.Semaphore(SCRM_OPERLOG_CONCURRENCY)`，默认 4，env 可调；出站速率仍走共享 pacer |
| 幂等 | 明细按 `detail_hash = md5(userid|time|oper_type|payload排序JSON)` 唯一键 upsert，重跑/补拉不重复 |
| 任务台账 | 复用 `wecom_sync_task`（task_type=`oper_log`），total=拉取行数 / success=落库行数 / fail=失败片数 |
| 手动触发 | `POST /api/v1/wecom/sync/oper-log`（stat_date 可选），runtime 校验 running 防重 |

### 2.3 数据模型（迁移 0008，guarded alembic；SQLite 走 create_all）

| 表 | 用途 | 关键列/索引 |
|---|---|---|
| `wecom_member_oper_log` | 明细 | oper_time(DT)、oper_type(Int)、userid、detail_hash(UK)、payload(Text)、creator… 索引：`idx_ol_time(oper_time)`、`idx_ol_user_time(userid,oper_time)`、`idx_ol_type(oper_type)` |
| `wecom_member_oper_log_daily` | 日汇总（**看板聚合只查这张表**） | (oper_date, userid, oper_type) UK → cnt；索引 oper_date |
| `wecom_member_oper_log_member` | **独立成员快照（用户裁决：不挂 wecom_member）** | userid(UK)、name、dept_names、sync_date；每日同步前用 ContactsClient（department/list + user/simplelist）刷新 |
| `wecom_oper_log_alert` | 预警记录（按预警中心口径） | oper_date、rule_code、userid、level、detail(Text)、status(pending/done) |

四表零外键（与全库一致）；明细表体量预估：全员 × 日均几十~几百条，日汇总表 = 成员×类型×天，页面聚合查询毫秒级。

### 2.4 代码结构（全部新增，除下列挂载点外不改存量逻辑）

```
wecom_client/oper_log.py            OperLogClient(ContactsClient)：新增 _request_post + get_member_oper_log(start,end,cursor,limit)
app/sync/member_oper_log.py         run_member_oper_log_sync：成员快照刷新 → 12 片并发拉取 → 明细 upsert
                                    → 日汇总重算 → 预警评估（独立 try/except 不反噬任务）
app/sync/scheduler.py               SYNC_JOBS 追加 oper_log（04:00）
app/sync/runner.py                  TASK_TYPES/LABEL/SECRET_FIELD 注册 "oper_log"；_execute 分发
app/routers/oper_log.py             GET overview/trend/types/alerts/detail/members + POST 触发
app/rbac.py                         PERM_OPERLOG_READ 新增（常量+ALL_PERMS+PERM_GROUPS 三处登记，随 PERM_STAT_READ 角色集）
app/main.py                         include_router（1 行）
migrations/versions/0008_member_oper_log.py
static/index.html                   iconbar 新增一级菜单 + page-operlog 区块
static/js/admin.js                  MODULES.operlog + onPageShown 钩子 + 看板逻辑（chip/sparkSVG(已带 hover)/表格/CSV）
```

### 2.5 查询接口口径

| 接口 | 说明 |
|---|---|
| `/overview?start&end` | 日汇总表聚合：操作总数/去重人数/预警数 + 等长环比 |
| `/trend?start&end` | GROUP BY oper_date：全部 + 高风险双序列 |
| `/types?start&end` | GROUP BY oper_type：次数 + 涉及人数 |
| `/detail?start&end&type&userid&page` | 明细 LEFT JOIN 独立成员表取姓名/部门，`(oper_time)` 索引分页 |
| 行级权限 | userid ∈ scope.wecom_userids（与 stats 同口径注入） |

### 2.6 测试与验证

- runner 单测：mock client（含 has_more 多页、限频异常、重跑幂等断言 detail 行数不翻倍）；
- 预警单测：R2/R3 阈值命中与豁免；
- 迁移 up/down 演练（QA 库）+ `py_compile` 全量 + `node --check`；
- 联调前置：企微后台可调用列表配置完成后，先手动触发 1 天验证真实返回结构。

### 2.7 发布与风险

| 项 | 说明 |
|---|---|
| 发布 | 迁移 0008（guarded 执行，lock_wait_timeout=10）→ 发布 current → **授权重启**（先查 wecom_sync_task running） |
| 前置风险 | ① 管理后台「可调用列表」未配置 → 接口 60020/权限类错误，任务 fail 并在台账可见（不算静默失败）；② 可见范围不含全员 → 只拉到部分成员日志（页面提示数据范围） |
| 性能风险 | 单日量级预估 ≤ 万级，12 片 × 4 并发 × 400/页 ≈ 理论 15 万条/分钟，远超需求；页面聚合走日汇总表，明细分页走 oper_time 索引 |
| 回滚 | 切回上一 release + 重启；0008 downgrade 仅 drop 新表，不动存量 |

### 2.8 校准项（接入后确认）

1. op_type 枚举 → 中文标签映射表（首次真实返回后固化，未知类型显示「类型 N」）；
2. R1/R4 预警的具体类型锚点；
3. R2/R3 阈值（3 次/50 次）按一周真实数据校准；
4. 日志接口对「离职成员」的返回行为（快照表仅存现役成员，明细仍保留 userid）。

---

## 三、里程碑

| 期 | 内容 | 前置 |
|---|---|---|
| M1 | 后端同步链路 + 迁移 + 单测，手动触发拉 1 天真实数据 | 企微后台可调用列表配置 |
| M2 | 查询接口 + 前端看板 + 预警列表上线 | M1 数据已落库 |
| M3（随 P1 预警中心） | op_type 枚举校准 + R1/R4 启用 + 群机器人推送 | 一周真实数据 |
