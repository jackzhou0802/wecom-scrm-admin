# 统一预警看板契约（feat/alert-board-v2）

> 本文件是**多 agent 并行开发的唯一接口约定**。任何 agent 不得擅自更改此处的
> 规则编码、阈值、级别、API 路径与响应字段名。如需变更，先在本文档改并通知。
>
> 制定日期：2026-12-04　依据：当日线上只读实证（近 90 天数据）

---

## 一、9 条预警规则（唯一权威定义）

`rule_key` 是全系统稳定标识，**跨三张表统一使用**，前端卡片墙按它分组。

| # | rule_key | 中文名 | 域 | 维度 | 阈值 | 级别 | 存储表 | rule_code |
|---|---|---|---|---|---|---|---|---|
| 1 | `staff_del_customer_member` | 员工主动删除客户 · 单员工 | customer | member | 单员工单日 **>10** | **high** | `wecom_oper_log_alert` | `R_DEL_MEMBER` |
| 2 | `staff_del_customer_company` | 员工主动删除客户 · 全司 | customer | company | 单公司单日 **>50** | **high** | `wecom_oper_log_alert` | `R_DEL_COMPANY` |
| 3 | `customer_block_store` | 客户拉黑/删除成员 · 单门店 | customer | store | 单门店单日 **>50** | **high** | `wecom_alert_record` | W8 规则（metric=negative_feedback, dimension=store） |
| 4 | `new_device_login` | 新设备登录 · 单员工 | operation | member | 单员工单日 **>3** | **low** | `wecom_oper_log_alert` | `R_NEW_DEVICE` |
| 5 | `device_lock_company` | 锁定设备 · 全司 | operation | company | 单日涉及员工 **>10 人** | **low** | `wecom_oper_log_alert` | `R_DEVICE_LOCK` |
| 6 | `moment_deliver_rate_low` | 朋友圈送达率偏低 | moment | store | 送达率 **<80%** | **mid** | `wecom_moment_alert` | `deliver_rate_low` |
| 7 | `moment_reach_drop` | 朋友圈触达骤降 | moment | store | ≤ 前 7 有数据日均值 **40%** 且 **corp_cnt>0** | **mid** | `wecom_moment_alert` | `reach_drop` |
| 8 | `moment_reach_spike` | 朋友圈触达大增 | moment | store | ≥ 均值 **400%** 且基准 **≥1000** | **low** | `wecom_moment_alert` | `reach_spike` |
| 9 | `moment_no_publish` | 企业朋友圈断更 | moment | store | 连续 **>3 天**无企业任务 | **mid** | `wecom_moment_alert` | `no_publish` |

### 明确不预警（评估引擎必须跳过）

- `oper_type=1` 添加外部联系人（正常获客）
- 全司总量阈值（原 R3）
- 改昵称 / 封禁登录 / 更换手机号 / 换绑微信号 / 邀请成员 / 应用变更等低频类型
- **互动率**（数据实证不可用，见下）

### 操作类型码（企微 100178 官方枚举，**已按线上 payload 实证校正**）

> ⚠️ 2026-12-04 修正：本表最初按错误枚举编写，与前端 `OPERLOG_TYPE_LABELS`
> （2026-11-30 线上真实数据校准）冲突。已按 payload 实证逐条校正，
> **唯一来源 = `app/oper_types.py`**，前端/接口一律从 `/oper-types` 取。

| code | 中文名 | payload 实证 | 是否预警 |
|---|---|---|---|
| 1 | 添加外部联系人 | 微信联系人昵称：xxx | ❌ |
| 2 | 删除外部联系人 | 微信联系人昵称：xxx | ✅ 规则 1/2 |
| 3 | 标记企业客户 | （线上未出现） | ❌ |
| 4 | 新设备登录 | 终端类型:ios; 账号信息:xxx | ✅ 规则 4 |
| 5 | 更换手机号 | 原手机号:xxx; 新手机号:xxx | ❌ |
| 6 | 绑定微信号 | 微信昵称:xxx | ❌ |
| 7 | 换绑微信号 | 原微信昵称:xxx; 新微信昵称:xxx | ❌ |
| 8 | 邀请成员 | 被邀请者账号：xxx | ❌ |
| 9 | 封禁登录 | 成员ID:xxx被封禁登录；原因:xxx | ❌ |
| 11 | 修改昵称 | 原昵称:xxx; 现昵称:xxx | ❌ |
| 12 | 修改姓名 | （线上未出现） | ❌ |
| 13 | 副设备登录 | （线上未出现） | ❌ |
| 15 | 确认高级功能订单 | （线上未出现） | ❌ |
| 16 | 应用变更 | 授权在"视频号"中接入获客助手 | ❌ |
| 17 | 确认会话内容存档订单 | 订单类型：会话内容存档订单 | ❌ |
| 20 | 封禁互通 | 成员ID:xxx被封禁互通 | ❌ |
| 21 | 锁定设备 | 成员ID:xxx被锁定设备,设备类型:win | ✅ 规则 5 |
| 22 | 解锁设备 | （线上未出现） | ❌ |

线上实测（2026-07-01~12-03）出现过的 code：`1/2/4/5/6/7/8/9/11/16/17/20/21`。

> 后端统一提供 `OPER_TYPE_NAMES` 常量 + `/api/v1/wecom/alert-board/oper-types` 端点，
> 前端**不得**再出现「类型 N」字样（兜底仅用于官方未收录的历史异常码）。

---

## 二、命中值计算口径（写死，不得自由发挥）

### 规则 1/2：员工主动删除客户（**必须剔除交接**）

```
真实主动删除数 = oplog type=2 数 − 交接数
```

- **交接数（精确路径，loss_event 可用时 = 11-25 起）**：该员工该日的
  `wecom_follow_loss_event` 逐条判断「客户当前是否被**其他成员**以
  `add_way ∈ {201, 202}` **有效持有**（status=1）」→ 命中即计为交接。
  直接复用 `app/routers/stats.py` 的 `_is_handover` 逻辑（常量来自 `app/calibers.py`
  的 `ADD_WAY_TRANSFER`）。
- **兜底路径（loss_event 无数据时）**：当日全司 `add_way∈{201,202}` 接手量
  ≥ 删除量 × 0.8（`SCRM_OPERLOG_SUSPECT_TRANSFER_RATIO`，默认 0.8）→ 标记
  `suspect_transfer=true`，命中值按 0 计，**不落预警记录**，仅 `logger.info` +
  评估 note 里带「疑似交接×N」。
- 交接数、真实删除数都要写进 `detail` JSON，前端展示
  「操作日志 N − 交接 M = 真实 K」。

**实证依据**：9-01 员工 00103913 删 4103 个 = 当日全司 202 接手 4664 条（交接）；
近 90 天单员工 >10 共 34 条，其中 18 条是交接、16 条真实（真实水位 11~27 个）。

### 规则 3：客户拉黑/删除成员

直接用官方 `wecom_stat_daily.negative_feedback_cnt`，按 `store_dept_id` 聚合。
**不做交接剔除**（实证：官方流失基本不含交接，11-27 门店48 流失 296 而当日全司
202 接手仅 10 条）。

### 规则 5：锁定设备

命中值 = 当日 `oper_type=21` 的**去重成员数**（不是操作次数）。

### 规则 9：企业朋友圈断更

连续无企业任务天数 = 从最近一个有 `corp_cnt>0` 的日期到评估日的天数差。
`corp_cnt=0` **或**该日无记录都算「无企业任务」。
**不加**「近 90 天活跃」前提，**不过滤**周末节假日（用户 2026-12-04 明确要求）。
断更天数写入 `hit_value`，`baseline_value` 存最近一次有企业任务的日期。

> 已知副作用：3 家 38 天零发圈门店（超豪区域总经理办公室 / 大理宝悦 /
> 云南宝悦第一分公司）会持续报警。做成可配置开关
> `SCRM_MOMENT_ALERT_NOPUBLISH_REQUIRE_ACTIVE`（默认 **false** = 不要求活跃）。

### 规则 6/7/8 参数

| 规则 | 参数 | 旧值 | 新值 |
|---|---|---|---|
| 6 送达率 | `SCRM_MOMENT_ALERT_PUBLISH_RATE`（**沿用现有 env 名**，避免破坏线上已设配置） | 70 | **80** |
| 7 骤降 | `SCRM_MOMENT_ALERT_REACH_DROP_RATIO` | 40 | 40（不变） |
| 7 骤降 | 新增前提 | 无 | **corp_cnt > 0** |
| 8 大增 | ratio / baseline | 400 / 1000 | 不变 |

---

## 三、看板 API 契约

### 3.1 `GET /api/v1/wecom/alert-board/cards`

卡片墙聚合。**只统计未处置**（pending + claimed），已处置不计数不展示。

```json
{
  "summary": {
    "total_pending": 23,
    "high": 12, "mid": 6, "low": 5,
    "today_new": 4,
    "latest_hit_date": "2026-12-03"
  },
  "cards": [
    {
      "rule_key": "staff_del_customer_member",
      "rule_name": "员工主动删除客户",
      "domain": "customer",
      "domain_label": "客户",
      "dimension": "member",
      "dimension_label": "单员工单日",
      "threshold": 10,
      "compare": ">",
      "threshold_text": "> 10 个",
      "level": "high",
      "level_label": "高级",
      "pending_count": 5,
      "claimed_count": 1,
      "today_new": 2,
      "latest_hit_date": "2026-12-03",
      "max_hit_value": 27,
      "description": "员工单日主动删除客户超过 10 个（已剔除离职继承/管理员分配导致的交接）",
      "drill": {
        "modal": true,
        "page": "operlog",
        "params": { "rule_code": "R_DEL_MEMBER" }
      }
    }
  ]
}
```

**`cards` 排序**：`level` 权重（high=3 / mid=2 / low=1）降序 → `pending_count` 降序 →
`rule_key` 升序。**9 张卡全部返回**，无数据的卡 `pending_count=0` 也要返回
（前端置灰但可点开看历史）。

**`drill.page` 取值**（前端跳转目标）：`operlog`（操作日志预警页）/
`stats`（统计看板）/`moments`（朋友圈页）/ `lossdetail`（流失明细）。
`drill.params` 会被前端拼成 query string。

### 3.2 `GET /api/v1/wecom/alert-board/records`

弹层明细。Query：`rule_key`（必填）、`status`（`pending|claimed|resolved|ignored|all`，
默认 `pending`）、`start`/`end`、`store_dept_id`、`page`、`page_size`（默认 20）。

```json
{
  "total": 5, "page": 1, "page_size": 20,
  "items": [
    {
      "id": 123,
      "source": "alertcenter",
      "rule_key": "staff_del_customer_member",
      "rule_name": "员工主动删除客户",
      "level": "high",
      "hit_date": "2026-12-03",
      "dimension_key": "00312591",
      "dimension_name": "张三",
      "store_name": "成都宝悦",
      "hit_value": 14,
      "threshold": 10,
      "detail": { "oplog_cnt": 14, "transfer_cnt": 0, "real_cnt": 14,
                  "suspect_transfer": false, "items": [...] },
      "detail_text": "操作日志 14 − 交接 0 = 真实 14",
      "status": "pending",
      "handled_by": null, "handled_at": null, "handle_note": null
    }
  ]
}
```

`source` 取值与 `app/alert_disposition.py` 的 `SOURCES` 一致：`w8` / `alertcenter` / `moment`。

### 3.3 `GET /api/v1/wecom/alert-board/oper-types`

返回 `OPER_TYPE_NAMES` 全量映射（企微 100178 官方 18 种），前端缓存用于渲染中文名。

### 3.4 处置

**复用现有统一处置链路**，不新建端点（已核实的真实路径）：

| source | 方法与路径 | 现有实现 |
|---|---|---|
| `w8` | `PUT /api/v1/wecom/alerts/{record_id}` | `app/routers/alerts.py` `handle_alert_record`（`records_router` prefix=`/api/v1/wecom/alerts`） |
| `alertcenter` | `PATCH /api/v1/wecom/oper-log/alerts/{id}` | `app/routers/oper_log.py`（router prefix=`/api/v1/wecom/oper-log`） |
| `moment` | `POST /api/v1/wecom/moments/alerts/{id}/ack` | `app/routers/moments.py`（router prefix=`/api/v1/wecom/moments`） |

前端统一走 `openAlertDisp(source, row, infoText, reload)`（`admin.js` 已有，4864 行）。
状态映射统一用 `app/alert_disposition.py` 的 `raw_to_unified` / `unified_to_raw`，
**不要**在前端另写一套状态映射。

---

## 四、处置后「不再计数与展示」的实现约定

- **计数**：`cards` 与 `summary` 只聚合 `pending + claimed`。`resolved` / `ignored`
  一律不计。
- **展示**：明细默认 `status=pending`；已处置进「已处置」页签。
- **操作预警 203 条历史积压**（最早 7-01，全部 pending）：看板默认只统计
  **近 30 天**，另设 `include_history=true` 参数可看全量。
- 去重：同 `(rule_key, hit_date, dimension_key)` 只保留一条。

---

## 五、文件所有权（**多 agent 并行时严禁越界**）

| Agent | 允许修改的文件 | 禁止触碰 |
|---|---|---|
| A 后端规则引擎 | `app/alerts.py`、`app/sync/member_oper_log.py`、`app/calibers.py`、`app/oper_types.py`(新) | 前端、`moment_alerts.py`、`routers/alert_board.py` |
| B 后端看板 API | `app/routers/alert_board.py`(新)、`app/main.py`(仅注册路由) | 规则评估逻辑、前端 |
| C 前端看板页 | `static/js/alert-board.js`(新)、`static/index.html`(仅新增页面区块)、`static/css/*.css`(仅追加) | 所有 `app/` 文件、`admin.js` 主体逻辑 |
| D 产品文档 | `docs/PRD_*.md`、`docs/ALERT_BOARD_*.md` | 任何代码文件 |

**冲突规避铁律**：
1. `static/js/admin.js`（9379 行）**只有 C 能改，且只能追加**，不得重排既有函数。
2. `app/main.py` **只有 B 能改**，且只允许新增 `include_router` 一行。
3. 任何 agent 需要跨边界改动 → 停下，报告给主 agent，不要自行修改。

---

## 六、QA 与发布（沿用既有流程）

- 测试必须跑服务器 QA MySQL（`wecom_admin_qa_roleperm`），**禁 SQLite**。
  DSN 走环境变量 `SCRM_TEST_DATABASE_URL` 注入，测试顶部 `import tests._qa_db_hook`。
- 暂存目录独立：`/tmp/msd_qa/wecom-admin-w49`（防并行冲突）。
- 发布两阶段：stage1 构建+md5+static diff+备份 → stage2 守卫 RUNNING=0+切换+重启+实证。
- 前端版本号：`v=20261204g`（本批统一）。

---

## 七、前端页面接入约定（Agent C 必读）

### 7.1 页面与导航

- 新页面 id：`page-alertboard`，菜单 key：`alertboard`，菜单名：**预警看板**
- 挂在 `MODULES.stat.subs` 中，**插在 `{ page: "alert", name: "预警中心" }` 之前**
- 权限 perm：`wecom:alert:read`（复用现有，不新增权限点）
- `onPageShown` 中加：`if(page === "alertboard"){ loadAlertBoard(); }`

### 7.2 脚本与样式

- 新建 `static/js/alert-board.js`，在 `index.html` 中于 `admin.js` **之后**引入：
  `<script src="js/alert-board.js?v=20261204g"></script>`
- 新样式追加到 `static/css/admin.css` **末尾**，所有新 class 加 `ab-` 前缀防撞
- `admin.js` 只允许**追加**（新增 `loadAlertBoard` 等函数 + `onPageShown` 加一行 +
  `MODULES.stat.subs` 加一项），**禁止**重排/删除既有函数

### 7.3 视觉与交互要求（用户明确：亮眼直观、鼠标悬停即有交互）

- 卡片墙：按 `domain` 分组（客户 / 操作 / 朋友圈），每组内按契约排序
- 卡片必须有的 hover 反馈：轻微上浮（`translateY(-2px)`）+ 边框高亮 + 阴影加深，
  过渡 150ms；鼠标移入时卡片底部浮出「查看明细 ›」提示
- 级别用左侧色条 + 徽标双编码（不能只靠颜色）：high=红 / mid=橙 / low=蓝灰
- 数字用等宽字体（`font-variant-numeric: tabular-nums`）
- 待处置数为 0 的卡片置灰（降低不透明度）但仍可点开看历史
- 弹层明细：表格行 hover 高亮，行内直接「认领 / 处理 / 忽略」按钮
- 弹层支持 ESC 关闭、点击遮罩关闭
- 颜色一律用 CSS 变量，**禁止硬编码 hex**（主题切换要求）

### 7.4 跳转到既有明细页

`drill.page` → 目标页面 key 映射：

| drill.page | 目标 page key | 需携带参数 |
|---|---|---|
| `operlog` | `operalert` | `rule_code`、`start`、`end`、`store_dept_id` |
| `stats` | `statboard` | `store_dept_id`、`start`、`end` |
| `moments` | `momentlist` | `rule_code`、`date` |
| `lossdetail` | `statboard`（流失明细区块） | `store_dept_id`、`start`、`end` |

跳转后需在目标页把筛选条件填进现有控件并触发一次加载（复用现有 load 函数）。
