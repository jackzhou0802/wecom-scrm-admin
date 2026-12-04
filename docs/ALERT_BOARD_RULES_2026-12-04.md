# 统一预警看板 · 规则口径速查卡

> **制定日期**：2026-12-04　**依据**：`docs/ALERT_BOARD_CONTRACT.md`（唯一权威，数值以契约为准）
> **适用对象**：开发、运维、QA　**分支**：`feat/alert-board-v2`
> **用途**：1~2 页速查 —— 改阈值、查字段、对接口时先看这里，再看契约原文。

---

## 一、9 条规则对照表（rule_key ↔ rule_code ↔ 表 ↔ env ↔ 默认值）

> 阈值语义一律是 **「> 阈值」即 ≥ 阈值+1**（规则 6 为「< 阈值」，规则 7/8 为比例比较）。

| # | rule_key | rule_code | 存储表 | 维度键字段 | 阈值 env 参数名 | 默认值 | 级别 | 域 |
|---|---|---|---|---|---|---|---|---|
| 1 | `staff_del_customer_member` | `R_DEL_MEMBER` | `wecom_oper_log_alert` | `userid` | `SCRM_OPERLOG_ALERT_DEL_MEMBER_DAILY` | **10** | high | customer |
| 2 | `staff_del_customer_company` | `R_DEL_COMPANY` | `wecom_oper_log_alert` | `userid`=`__company__` | `SCRM_OPERLOG_ALERT_DEL_COMPANY_DAILY` | **50** | high | customer |
| 3 | `customer_block_store` | W8 规则（`wecom_alert_rule` 记录，metric=`negative_feedback` / dimension=`store` / **compare=`>`** / stat_period=`day`） | `wecom_alert_record` | `dimension_key`=门店部门 id | 走 `wecom_alert_rule.threshold` + `compare`（**非 env**） | **50**（`>` 严格大于） | high | customer |
| 4 | `new_device_login` | `R_NEW_DEVICE` | `wecom_oper_log_alert` | `userid` | `SCRM_OPERLOG_ALERT_NEW_DEVICE_DAILY` | **3** | low | operation |
| 5 | `device_lock_company` | `R_DEVICE_LOCK` | `wecom_oper_log_alert` | `userid`=`__company__` | `SCRM_OPERLOG_ALERT_DEVICE_LOCK_USERS` | **10**（人） | low | operation |
| 6 | `moment_deliver_rate_low` | `deliver_rate_low` | `wecom_moment_alert` | `store_dept_id` | `SCRM_MOMENT_ALERT_PUBLISH_RATE`（**沿用现有 env 名**） | **80**（由 70 调整） | mid | moment |
| 7 | `moment_reach_drop` | `reach_drop` | `wecom_moment_alert` | `store_dept_id` | `SCRM_MOMENT_ALERT_REACH_DROP_RATIO` + 新增前提 `corp_cnt>0` | **40**（不变） | mid | moment |
| 8 | `moment_reach_spike` | `reach_spike` | `wecom_moment_alert` | `store_dept_id` | `SCRM_MOMENT_ALERT_REACH_SPIKE_RATIO` / `SCRM_MOMENT_ALERT_REACH_SPIKE_BASELINE` | **400** / **1000**（不变） | low | moment |
| 9 | `moment_no_publish` | `no_publish` | `wecom_moment_alert` | `store_dept_id` | `SCRM_MOMENT_ALERT_NOPUBLISH_REQUIRE_ACTIVE` | **false**（不要求活跃） | mid | moment |
| — | 规则 1/2 兜底比例 | — | — | — | `SCRM_OPERLOG_SUSPECT_TRANSFER_RATIO` | **0.8** | — | — |

**已裁决的落地约定（2026-12-04，team-lead 拍板，与实现一致）**

- **规则 1/2/4/5 的 env 参数名已定**，见上表（与 `app/sync/member_oper_log.py` 实际实现一致）。语义一律 **`> 阈值`（即 `>= 阈值+1`）**；默认值 10 / 50 / 3 / 10 以契约为准，不得改动。
- **规则 6 沿用现有 env 名 `SCRM_MOMENT_ALERT_PUBLISH_RATE`，只把默认值由 70 调整为 80**（不改名，避免破坏服务器已显式设置的 env 配置）。⚠️ **若线上 conf/.env 已显式写死 70，必须同步改为 80**，否则新阈值不生效。
- **规则 3 用 `compare='>'` + `threshold=50` 严格大于表达**（`app/alerts.py` 的 `_hit` 已扩展支持 `>` / `<` / `==`；原实现只支持 `>=` / `<=`，`>` 会被误当 `>=`，属既有 bug，本次一并修正）。**不要用 `threshold=51 + compare='>='` 的等价绕法。** 未知 compare 值仍按历史默认 `>=` 向后兼容。
- **规则 3 上线前置**：`wecom_alert_rule` 表**当前为空、从未启用**，必须先插入规则记录才能产出预警 —— `metric=negative_feedback` / `dimension=store` / `threshold=50` / `compare='>'` / `stat_period='day'` / `status=1`。可通过 `POST /api/v1/wecom/alert-rules` 创建（权限 `PERM_ALERT_CONFIG`：admin / ops_manager），`POST /api/v1/wecom/alert-rules/evaluate` 手动触发评估验证。**不插规则记录 = 规则 3 零产出。**
- **规则 7 的 `drop_baseline=100` 与「均值剔除 0 值日」为契约未变更项，沿用现行代码口径。**

### 1.1 规则 7/8 沿用的现行参数（契约未变更项）

| 参数 | 默认值 | 说明 |
|---|---|---|
| `SCRM_MOMENT_ALERT_REACH_DROP_BASELINE` | 100 | 骤降：前 7 日均值需 ≥ 该值才评估 |
| `SCRM_MOMENT_ALERT_BASELINE_DAYS` | 7 | 基准窗口：前 N 个**有数据**的日期（均值剔除 0 值日） |
| `SCRM_MOMENT_ALERT_LOOKBACK_DAYS` | 30 | 评估回看窗口天数 |
| `SCRM_MOMENT_ALERT_HOUR` / `_MINUTE` | 8 / 50 | 每日评估时刻（先拉门店日报 T-1，再评估 [T-2, T-1]） |

### 1.2 规则 1/2 命中值口径（写死）

```
真实主动删除数 = oplog type=2 数 − 交接数
```

| 路径 | 条件 | 判定 |
|---|---|---|
| **精确** | `wecom_follow_loss_event` 有数据（**11-25 起**） | 逐条判断该客户当前是否被**其他成员**以 `add_way ∈ {201, 202}` **有效持有**（`status=1`）→ 命中计为交接。复用 `app/routers/stats.py` 的 `_is_handover`，常量取 `app/calibers.py` 的 `ADD_WAY_TRANSFER` |
| **兜底** | loss_event 无数据（11-25 之前） | 当日全司 `add_way∈{201,202}` 接手量 **≥ 删除量 × `SCRM_OPERLOG_SUSPECT_TRANSFER_RATIO`（默认 0.8）** → 判定「疑似交接批量转移」，**命中值按 0 计，不落预警记录**，仅 `logger.info` 日志 + 同步任务 note 带「疑似交接×N」 |

- detail JSON 必须同时写 **交接数 / 真实删除数**（`oplog_cnt` / `transfer_cnt` / `real_cnt`）；前端展示 `操作日志 N − 交接 M = 真实 K`。
- 已落库记录的 detail 中 `suspect_transfer` 恒为 `false`（兜底命中时不落库，故不会出现 `true` 的记录）。
- **规则 3 不做交接剔除**（官方 `negative_feedback_cnt` 口径基本不含交接）。
- **规则 5 命中值 = 当日 `oper_type=21` 去重成员数**（不是操作次数）。
- **规则 9**：连续无企业任务天数 = 最近一个 `corp_cnt>0` 日期到评估日的天数差；`corp_cnt=0` **或**该日无记录都算「无企业任务」；**不加活跃前提、不过滤周末节假日**；断更天数写 `hit_value`，最近一次有企业任务的日期写 `baseline_value`。

### 1.3 已废弃常量（勿再用于评估）

| 常量 / env | 状态 |
|---|---|
| `ALERT_MEMBER_DAILY_DEFAULT = 3` / `SCRM_OPERLOG_ALERT_MEMBER_DAILY` | **随原 R2 取消而废弃**，仅兼容 `app/routers/oper_log.py` 的只读展示接口保留 |
| `ALERT_TYPE_DAILY_DEFAULT = 50` / `SCRM_OPERLOG_ALERT_TYPE_DAILY` | **随原 R3 取消而废弃**，同上 |
| `SCRM_OPERLOG_ALERT_DEL_EXTERNAL_DAILY`（旧删除阈值，12-03 设为 6） | **被规则 1 的 >10 取代** |
| `rule_code = R1 / R2 / R3 / R4` | **全部不再产出**（R2/R3 整体取消） |
| `rule_code = publish_low` | 历史遗留，仅用于展示存量记录，评估引擎不再产出 |

> 存量历史记录仍含 `R2` / `R3` / `publish_low`，看板需能展示但不再新增。

---

## 二、操作类型码对照表（企微 100178 官方枚举，18 种）

**唯一后端出口**：`app/oper_types.py` 的 `OPER_TYPE_NAMES`；前端一律从 `/api/v1/wecom/alert-board/oper-types` 取，**不得再出现「类型 N」字样**（兜底仅用于官方未收录的历史异常码）。

> ⚠️ **2026-12-04 修正**：本表最初按错误枚举编写（把 5 写成「封禁登录」、6 写成「换手机号」、9 写成「修改昵称」、11 写成「应用变更」等），与前端 `OPERLOG_TYPE_LABELS`（2026-11-30 线上真实数据校准）冲突。已按**线上 payload 实证**逐条校正——三个副本（`oper_types.py` / `alert_board.py` / `admin.js`）正是漂移根源，现已收敛为单一来源。

| code | 中文名 | payload 实证 | 是否预警 | 对应规则 |
|---|---|---|---|---|
| 1 | 添加外部联系人 | 微信联系人昵称：xxx | ❌ | —（正常获客，任何次数都不预警） |
| 2 | 删除外部联系人 | 微信联系人昵称：xxx | ✅ | 规则 1（单员工）/ 规则 2（全司） |
| 3 | 标记企业客户 | （线上未出现） | ❌ | — |
| 4 | 新设备登录 | 终端类型:ios; 账号信息:xxx | ✅ | 规则 4 |
| 5 | 更换手机号 | 原手机号:xxx; 新手机号:xxx | ❌ | — |
| 6 | 绑定微信号 | 微信昵称:xxx | ❌ | — |
| 7 | 换绑微信号 | 原微信昵称:xxx; 新微信昵称:xxx | ❌ | — |
| 8 | 邀请成员 | 被邀请者账号：xxx | ❌ | — |
| 9 | 封禁登录 | 成员ID:xxx被封禁登录；原因:xxx | ❌ | — |
| 11 | 修改昵称 | 原昵称:xxx; 现昵称:xxx | ❌ | — |
| 12 | 修改姓名 | （线上未出现） | ❌ | — |
| 13 | 副设备登录 | （线上未出现） | ❌ | — |
| 15 | 确认高级功能订单 | （线上未出现） | ❌ | — |
| 16 | 应用变更 | 授权在"视频号"中接入获客助手 | ❌ | — |
| 17 | 确认会话内容存档订单 | 订单类型：会话内容存档订单 | ❌ | — |
| 20 | 封禁互通 | 成员ID:xxx被封禁互通 | ❌ | — |
| 21 | 锁定设备 | 成员ID:xxx被锁定设备,设备类型:win | ✅ | 规则 5 |
| 22 | 解锁设备 | （线上未出现） | ❌ | — |

线上实测（2026-07-01~12-03）出现过的 code：`1/2/4/5/6/7/8/9/11/16/17/20/21`。

- `ALERTED_OPER_TYPES = frozenset((2, 4, 21))` —— 评估引擎**只允许**对集合内的类型建 items / 判定。
- `oper_type_name(code)` 兜底：未知 code 返回 `f"类型 {code}"`，**不抛异常**（历史数据可能含官方未收录码，降级展示优于中断评估）。

---

## 三、三张预警表字段对照

### 3.1 状态字段差异（**最容易踩坑**）

| 统一语义 | `wecom_alert_record`（int） | `wecom_oper_log_alert`（str） | `wecom_moment_alert`（int） |
|---|---|---|---|
| pending 待处置 | `0` | `"pending"` | `0` |
| claimed 已认领 | `3` | `"claimed"` | `3` |
| resolved 已处理 | `1` | `"done"` | `1` |
| ignored 已忽略 | `2` | `"ignored"` | `2` |

**收口**：状态映射**必须**用 `app/alert_disposition.py` 的 `raw_to_unified(source, raw)` / `unified_to_raw(source, unified)`，前端不得另写一套。
`SOURCES = ("w8", "alertcenter", "moment")`，对应三张表；`pending_raw_values(source)` 返回「未处置 = pending + claimed」的原始值集合。

### 3.2 处置留痕列差异

| 表 | 处置人 | 处置时间 | 处置说明 |
|---|---|---|---|
| `wecom_alert_record` | `handle_user` | `handle_time` | `handle_note` |
| `wecom_oper_log_alert` | `handled_by` | `handled_at` | `handle_note` |
| `wecom_moment_alert` | `handled_by` | `handled_at` | `handle_note` |

> 写入口统一走 `apply_disposition()`；重复命中重置走 `reset_pending()`（已 resolved/ignored → 置回 pending 并清空留痕；pending/claimed 不动）。

### 3.3 关键业务字段对照

| 语义 | `wecom_alert_record` | `wecom_oper_log_alert` | `wecom_moment_alert` |
|---|---|---|---|
| 命中日期 | `hit_date` | `oper_date` | `alert_date` |
| 规则标识 | `alert_rule_id` + `rule_name` + `rule_snapshot` | `rule_code` | `rule_code` + `rule_name` |
| 维度键 | `dimension_key`（门店部门 id / 成员 userid，非空列） | `userid`（全司口径存哨兵 `__company__`） | `store_dept_id`（任务级规则 = 0 哨兵） |
| 维度名 | —（靠 dimension_key 关联） | —（靠 userid 关联） | `store_name`（评估时快照） |
| 命中值 | `hit_value` | 写在 `detail` JSON | `hit_value` |
| 基准值 | — | — | `baseline_value` |
| 级别 | —（规则快照里） | `level`（high/mid） | — |
| 明细 | `rule_snapshot` | `detail`（Text，JSON） | `detail`（Text，可解释文案） |
| 唯一键 | `uk_rule_date_key (alert_rule_id, hit_date, dimension_key)` | `uk_ola_date_rule_user (oper_date, rule_code, userid)` | `uk_malert_rule_date_store_task (rule_code, alert_date, store_dept_id, moment_task_id)` |

**看板去重键（跨表统一）**：`(rule_key, hit_date, dimension_key)` 只保留一条。

### 3.4 存量数据（2026-12-04 线上只读实证）

| 表 | 存量 | 备注 |
|---|---|---|
| `wecom_alert_record` | **0 条** | 规则表 `wecom_alert_rule` **为空，从未启用**；**规则 3 必须先建规则记录（见 1.3 上线前置），否则零产出** |
| `wecom_oper_log_alert` | **203 条，全部 pending** | 最早 **7-01**；含已废弃的 `R2`/`R3` 记录 |
| `wecom_moment_alert` | **6 条** | 全部为 `reach_drop` |
| `wecom_follow_loss_event` | **203 行，仅 11-25 起** | 11-25 之前的历史删除只能走兜底路径 |
| `wecom_event` | **空** | — |

**规模基线**：成员 3707、门店 26、跟进关系 62.4 万、客户 42.7 万。

---

## 四、看板 API 端点速查

### 4.1 三个只读端点

| 端点 | 用途 | 关键约定 |
|---|---|---|
| `GET /api/v1/wecom/alert-board/cards` | 卡片墙聚合 | **只统计未处置**（pending + claimed），resolved / ignored 不计数不展示；**9 张卡全部返回**（无数据也返回，`pending_count=0`，前端置灰但可点开）；默认只统计**近 30 天**，另有 `include_history=true` 可看全量 |
| `GET /api/v1/wecom/alert-board/records` | 弹层明细 | Query：`rule_key`（**必填**）、`status`（`pending\|claimed\|resolved\|ignored\|all`，默认 `pending`）、`start`/`end`、`store_dept_id`、`page`、`page_size`（默认 20） |
| `GET /api/v1/wecom/alert-board/oper-types` | 操作类型中文名 | 返回 `OPER_TYPE_NAMES` 全量 18 种，前端缓存用于渲染 |

**`cards` 排序**：`level` 权重（high=3 / mid=2 / low=1）降序 → `pending_count` 降序 → `rule_key` 升序。

**`records.items[].source` 取值**：`w8` / `alertcenter` / `moment`（与 `app/alert_disposition.py` 的 `SOURCES` 一致）。

**`cards[].drill.page` 取值**：`operlog` / `stats` / `moments` / `lossdetail`；`drill.params` 由前端拼成 query string。

| drill.page | 目标 page key | 需携带参数 |
|---|---|---|
| `operlog` | `operalert` | `rule_code`、`start`、`end`、`store_dept_id` |
| `stats` | `statboard` | `store_dept_id`、`start`、`end` |
| `moments` | `momentlist` | `rule_code`、`date` |
| `lossdetail` | `statboard`（流失明细区块） | `store_dept_id`、`start`、`end` |

### 4.2 处置端点（复用现有，不新建）

| source | 方法与路径 | 现有实现 |
|---|---|---|
| `w8` | `PUT /api/v1/wecom/alerts/{record_id}` | `app/routers/alerts.py` `handle_alert_record` |
| `alertcenter` | `PATCH /api/v1/wecom/oper-log/alerts/{id}` | `app/routers/oper_log.py` |
| `moment` | `POST /api/v1/wecom/moments/alerts/{id}/ack` | `app/routers/moments.py` |

前端统一走 `openAlertDisp(source, row, infoText, reload)`（`admin.js` 已有）。

### 4.3 前端接入要点

- 页面 id `page-alertboard`、菜单 key `alertboard`、菜单名 **预警看板**；挂在 `MODULES.stat.subs`，插在 `{ page: "alert", name: "预警中心" }` **之前**。
- 权限 perm：`wecom:alert:read`（复用，不新增）。
- 新脚本 `static/js/alert-board.js`，在 `index.html` 中于 `admin.js` **之后**引入，版本号 `v=20261204g`。
- 新样式追加到 `static/css/admin.css` **末尾**，class 一律 `ab-` 前缀；颜色用 CSS 变量，**禁止硬编码 hex**。
- 级别必须 **左侧色条 + 徽标双编码**（不能只靠颜色）；数字用 `font-variant-numeric: tabular-nums`。
- 弹层支持 ESC 关闭、点击遮罩关闭。

---

## 五、运维须知

| 项 | 值 |
|---|---|
| **上线前置（规则 3 必做）** | `wecom_alert_rule` 表**当前为空**，必须先插入规则记录：`metric=negative_feedback` / `dimension=store` / `threshold=50` / **`compare='>'`** / `stat_period='day'` / `status=1`。创建：`POST /api/v1/wecom/alert-rules`（权限 `PERM_ALERT_CONFIG`：admin / ops_manager）；验证：`POST /api/v1/wecom/alert-rules/evaluate`。**不插记录 = 规则 3 零产出，看板该卡片恒为 0** |
| **上线前置（规则 6 必查）** | 确认服务器 conf/.env 中 `SCRM_MOMENT_ALERT_PUBLISH_RATE` **未被显式写死为 70**；若已写死，需同步改为 **80**（env 名沿用不改，只改默认值） |
| 测试库 | **必须**服务器 QA MySQL `wecom_admin_qa_roleperm`，**禁 SQLite**；DSN 走 `SCRM_TEST_DATABASE_URL`，测试顶部 `import tests._qa_db_hook` |
| 暂存目录 | `/tmp/msd_qa/wecom-admin-w49`（防并行冲突） |
| 发布 | 两阶段：stage1 构建 + md5 + static diff + 备份 → stage2 守卫 `RUNNING=0` + 切换 + 重启 + 实证 |
| 前端版本号 | `v=20261204g`（本批统一） |
| 操作日志同步 | cron 04:00（02:00 通讯录同步之后）拉 T-1；预警评估在同一任务内（独立 try/except，异常只记日志不反噬任务） |
| 朋友圈评估 | 每日 08:50 先拉门店日报（T-1）→ 紧接评估 [T-2, T-1] |
| 操作日志接口约束 | 100178：跨度 ≤7 天、回溯 ≤180 天、limit ≤400/页、限频 600 次/分钟 |
| 规则 9 副作用 | 3 家 38 天零发圈门店会持续报警（超豪区域总经理办公室 / 大理宝悦 / 云南宝悦第一分公司）；开关 `SCRM_MOMENT_ALERT_NOPUBLISH_REQUIRE_ACTIVE` 默认 **false** |
| 互动率 | **本期不做**，评估引擎必须跳过（数据实证不可用，见 PRD §8.1） |
