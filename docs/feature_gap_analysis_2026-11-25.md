# 需求覆盖度差异盘点报告

| 项 | 内容 |
| --- | --- |
| 盘点日期 | 2026-11-25 |
| 需求基线 | 《企微SCRM产品需求文档PRD.md》v4.4（583 行） |
| 原型基线 | 《企微SCRM交互原型.html》（2839 行，8 个一级模块 / 22 个菜单页） |
| 核对对象 | `wecom-admin/`（FastAPI + SQLAlchemy + 原生 JS） |
| 盘点方式 | 只读静态阅读，未运行服务、未联调企微、未连接数据库 |
| 范围 | PRD §3 功能点 39 项（C/G/M/P/S/T/O/Y/U/R） |

---

## 一、概览

### 1.1 总体统计

| 状态 | 数量 | 功能编号 |
| --- | --- | --- |
| 已实现 | 11 | C-03、C-05、M-01、M-04、S-02、S-04、O-02、U-01、U-02、U-03、U-04 |
| 部分实现 | 14 | C-01、C-02、C-04、C-07、G-01、G-02、M-02、M-03、S-01、S-03、S-05、T-02、O-01、O-03 |
| 未实现 | 12 | C-06、G-03、P-01、P-02、P-03、工作台首页、操作日志（7 项，本轮范围外）；U-05、R-01、R-02、R-03、R-04（5 项，本轮开发中） |
| 口径不一致 | 2 | T-01、Y-01 |
| 合计 | 39 | |

说明：

- 「未实现」12 项中，5 项为本轮开发中（U-05、R-01～R-04），按任务要求只标注不深入。
- U-01～U-04 按任务给定的已知事实记为已实现，未重验验收细节。
- PRD v4.4 新增的同步容错规则（§4.1 第 1～5 条、§5.3 成员级失败隔离）为非功能要求，按任务指示未纳入核实。

### 1.2 按优先级

| 优先级 | 合计 | 已实现 | 部分实现 | 口径不一致 | 未实现 |
| --- | --- | --- | --- | --- | --- |
| P0 | 20 | 7 | 10 | 2 | 0 |
| P1 | 16 | 4 | 4 | 0 | 7（含本轮开发中 1） |
| 未定级 | 3 | 0 | 0 | 0 | 3（均为本轮开发中） |

P0 功能全部已有代码落点，没有整项缺失；缺口集中在部分实现项的功能要素上。

### 1.3 按原型一级模块

| 一级模块 | 菜单页 | 已实现 | 部分实现 | 未实现 | 口径不一致 |
| --- | --- | --- | --- | --- | --- |
| 工作台 | 1 | 0 | 0 | 1 | 0 |
| 客户管理 | 4 | 2 | 4 | 1 | 1 |
| 客户群 | 2 | 0 | 2 | 1 | 0 |
| 触达运营 | 2 | 2 | 2 | 3 | 0 |
| 统计预警 | 5 | 2 | 3 | 0 | 0 |
| 离职继承 | 1 | 0 | 1 | 0 | 1 |
| 组织管理 | 3 | 1 | 2 | 0 | 0 |
| 系统管理 | 4 | 4 | 0 | 6 | 0 |
| 合计 | 22 | 11 | 14 | 12 | 2 |

上表按功能点归属计数，合计 39，与 1.1 一致。Y-01 归入客户管理（渠道活码的企微配置），T-01 归入离职继承。操作日志、工作台首页两项无 PRD 编号，计入未实现。

---

## 二、差异明细

### 2.1 工作台

| 需求编号 | 功能点 | 优先级 | 状态 | 后端证据 | 前端证据 | 差异说明 |
| --- | --- | --- | --- | --- | --- | --- |
| 无编号（PRD §1.1） | 工作台首页 | 未定级 | 未实现 | 无专属路由；`app/main.py:136-152` 的 include_router 列表中无工作台聚合接口 | `index.html` 无 `page-home`；`admin.js:112-141` 的 MODULES 中无 home 页 | 原型 `pg-home` 有首页，代码无页面无路由。所需数据（`stats.py` overview/trend、`alerts.py` records、`transfers.py` pending）均已有接口，缺前端聚合页 |

### 2.2 客户管理

| 需求编号 | 功能点 | 优先级 | 状态 | 后端证据 | 前端证据 | 差异说明 |
| --- | --- | --- | --- | --- | --- | --- |
| C-01 | 客户列表 | P0 | 部分实现 | `customers.py` list `:219`；筛选 keyword/follow_userid/store_dept_id/tag_id/follow_state/add_way/add_time_start+end 共 7 个 | `index.html` `page-cust` `:87`；`admin.js` `loadCustomers` `:313` | 已实现：7 项筛选、分页列表、行级可见域。缺口：① 无多选列与批量操作条（批量打标签/批量群发/发朋友圈）；② 无「立即同步」按钮（仅有定时增量与 `wecom_sync.py:865` 手动接口）；③ 每页条数固定 10（`admin.js:315`）、无跳页；④ 无搜索结果的空状态无一键清空；⑤ 头像只渲染姓名首字 |

| C-02 | 客户详情 | P0 | 部分实现 | `customers.py` detail `:411`、follows `:510`、reveal-unionid `:556` | `index.html` `m-custdetail` `:1253`；`admin.js` `openCustDetail` `:408`、`renderCustDetail` `:423` | 已实现：基础信息、企业标签、跟进成员、标签标记、备注、unionid 审计查看。缺口：无「所在群」子页签（全仓检索无「客户 → 所在群」接口，`groups.py` 仅支持按群主/门店筛选）；无「触达记录」子页签（`msg_tasks.py:532` 的 send-result 按任务查询，无按 external_userid 反查） |

| C-03 | 标签标记 | P0 | 已实现 | `customers.py` mark tags `:624` | `admin.js` `openTagMarkModal` `:648`；`index.html` `m-tag` `:1262` | 与 PRD 验收一致 |
| C-04 | 批量打标签 | P0 | 部分实现 | `customers.py:624` 的 mark tags 路径含 `{external_userid}`，为单客户接口；全仓检索无 batch 打标签路由 | `admin.js` 无批量打标签函数 | 仅支持单客户打标签（来自 C-03 的弹窗），无列表多选与批量提交 |
| C-05 | 客户备注 | P0 | 已实现 | `customers.py` remark `:806` | `admin.js` `openRemarkModal` `:740`、`saveRemark` `:761`；`index.html` `m-remark` `:1282` | 与 PRD 验收一致 |
| C-06 | 自动打标签规则 | P1 | 未实现 | `app/models.py` 无规则模型；`app/routers/` 下以 moment/welcome/auto 联合检索无命中，无 autotag 路由；`app/sync/scheduler.py:21-35` SYNC_JOBS 仅 contact、stats 两类 | `index.html` 无 `page-cust-autotag`；MODULES 无 autotag 页 | 原型有规则列表页，代码无模型、无路由、无页面。附带口径待定：原型条件为「未跟进天数」，PRD §7-8 待确认 |
| C-07 | 渠道活码 | P0 | 部分实现 | `contactway.py` GET `:126` / POST `:148` / GET{id} `:211` / PUT `:241` / DELETE `:303` | `index.html` `page-contactway` `:568`、`m-cway` `:1549`；`admin.js` `loadContactWays` `:3100`、`openCwayModal` `:3130` | 已实现：增删改查、二维码回显、行级可见域。缺口：① 活码无独立备注字段（`schemas.py` `ContactWayCreateRequest` `:1343`，名称复用企微 remark 字段 `:1346`）；② 无二维码下载；③ 表单无成员/部门选择器 |

### 2.3 客户群

| 需求编号 | 功能点 | 优先级 | 状态 | 后端证据 | 前端证据 | 差异说明 |
| --- | --- | --- | --- | --- | --- | --- |
| G-01 | 客户群列表 | P0 | 部分实现 | `groups.py` list `:227`，含 `store_dept_id` 参数 `:233`、过滤 `:254-259`，返回 `store_dept_id/store_name` `:288-300`；门店选项 `GET /store-options` `:170` | `index.html` `page-groups` `:160`，所属门店 select `:176-178`、所属门店列 `:210`；`admin.js` `loadGroupStoreOptions` `:811`、`loadGroups` `:835`（`:842-843` 传 store_dept_id，`:877` 渲染 store_name）、门店切换即时刷新 `:896` | 已实现：按所属门店筛选与列展示（以当前代码为准）。缺口：① 无群标签筛选与标签列（`models.py` `WeComGroupChat` `:517` 无标签字段；群标签来源见 PRD §7-3「缺失则隐藏」待确认）；② 每页条数固定、无跳页；③ 无搜索结果的空状态仅文案区分（`groupHasFilter` `:829`），无一键清空 |

| G-02 | 客户群详情 | P1 | 部分实现 | `groups.py` detail `:309` | `index.html` `m-groupdetail` `:1323`；`admin.js` `openGroupDetail` `:925`、`renderGroupDetail` `:937` | 已实现：群信息与群成员展示。缺口：无「入群方式」字段、无「发群消息」入口、群成员列表不分页 |
| G-03 | 入群欢迎语 | P1 | 未实现 | `wecom_client/` 无 group_welcome_template 相关封装；`app/routers/` 无 welcome 路由；`app/models.py` 无欢迎语模型 | `index.html` 无 `page-grp-welcome`；MODULES 无 welcome 页 | 原型有欢迎语列表页，代码无客户端封装、无路由、无页面 |

### 2.4 触达运营

| 需求编号 | 功能点 | 优先级 | 状态 | 后端证据 | 前端证据 | 差异说明 |
| --- | --- | --- | --- | --- | --- | --- |
| M-01 | 新建群发 | P0 | 已实现 | `msg_tasks.py` create `:190`（在职/可见域/跟进关系校验、频控 409+force） | `index.html` `m-msgnew` `:1334`；`admin.js` `submitMsgCreate` `:1234`、`validateMsgWizardStep` `:1147` | 与 PRD 验收一致 |
| M-02 | 群发对象与内容 | P0 | 部分实现 | `msg_tasks.py:190`；全仓检索无 media/upload 相关代码 | `admin.js` `buildMsgCreatePayload` `:1207`；`index.html` `m-msgnew` `:1334`（附件为手写 JSON） | 已实现：按客户/按群、文本/附件校验、发送成员校验。缺口：① 目标客户、标签、发送成员均为手填 ID，无选择器；② 附件为手写 JSON、无素材上传通道（企微 media/upload 未封装）；③ 客户列表无「批量群发」入口，不能从筛选结果直接发起 |
| M-03 | 群发列表 | P0 | 部分实现 | `msg_tasks.py` list `:423`、cancel `:639` | `index.html` `page-msglist` `:226`；`admin.js` `loadMsgTasks` `:1015` | 已实现：分页列表、取消。缺口：无草稿态（创建即提交企微，不能保存为草稿） |
| M-04 | 群发详情与回执 | P0 | 已实现 | `msg_tasks.py` detail `:466`、send-result `:532`、refresh `:612`；`app/sync/msg_receipt.py` 回执轮询 | `index.html` `m-msgdetail` `:1414`；`admin.js` `renderMsgDetail` `:1287`、`loadMsgSendResult` `:1355` | 与 PRD 验收一致 |
| P-01 | 朋友圈任务创建 | P1 | 未实现 | `wecom_client/` 无 moment 模块；`app/routers/` 15 个文件逐一检索 moment 均无命中 | `index.html` 无 `page-moment-list`；`admin.js` 无 moment 相关函数 | 原型有朋友圈页，代码无客户端封装、无路由、无页面 |
| P-02 | 朋友圈内容素材 | P1 | 未实现 | 同上；无素材上传 | 同上 | 同上 |
| P-03 | 朋友圈发送结果 | P1 | 未实现 | 同上 | 同上 | 同上 |

### 2.5 统计预警

| 需求编号 | 功能点 | 优先级 | 状态 | 后端证据 | 前端证据 | 差异说明 |
| --- | --- | --- | --- | --- | --- | --- |
| S-01 | 客户与门店统计 | P0 | 部分实现 | `stats.py` overview `:140`、trend `:216` | `index.html` `page-statboard` `:290`；`admin.js` `loadStatOverview` `:2364`、`loadStatTrend` `:2382` | 已实现：总览指标与趋势。缺口：排行不能按门店切换 |
| S-02 | 行为统计 | P0 | 已实现 | `stats.py` member-rank `:336` | `admin.js` `loadStatOverview` `:2364` | 与 PRD 验收一致 |
| S-03 | 流失分析 | P0 | 部分实现 | `stats.py` store-loss `:266`（当日与昨日环比）、loss-detail `:425`（筛选仅 keyword/member_userid/日期；`loss_type` 固定为「删除/拉黑」 `:516`） | `index.html` `tb-storeloss` `:344`；`admin.js` `loadLossDetail` `:2491` | 已实现：门店流失排行、流失明细列表。缺口：① 明细无门店筛选；② 无流失类型筛选，删除与拉黑不区分；③ 无「查看客户」行操作 |
| S-04 | 预警规则 | P0 | 已实现 | `alerts.py` rules POST `:194` / GET `:212` / PUT `:227` / DELETE `:247` / evaluate `:269` | `index.html` `m-rule` `:1444`（`r-metric` `:1452`）；`admin.js` `loadAlertRules` `:2609`、`openRuleModal` `:2664` | 与 PRD 验收一致 |
| S-05 | 预警记录与通知 | P1 | 部分实现 | `alerts.py` records GET `:291` / PUT `:354`；通知渠道仅站内（`alerts.py:22-23`） | `index.html` `page-alert` `:417`；`admin.js` `loadAlertRecords` `:2776`、`handleAlertRecord` `:2835` | 已实现：记录列表与处理。缺口：① 仅站内通知，无企微/邮件/短信渠道；② 列表无「通知对象」列；③ 无「查看」行操作 |

### 2.6 离职继承

| 需求编号 | 功能点 | 优先级 | 状态 | 后端证据 | 前端证据 | 差异说明 |
| --- | --- | --- | --- | --- | --- | --- |
| T-01 | 待分配池 | P0 | 口径不一致 | `transfers.py` pending `:208`（`:214-219` 按通讯录 `status=0` 成员名下有效跟进/群推断） | `index.html` `page-transfers` `:481`；`admin.js` `loadTransferPool` `:2874`、`renderPoolCustomers` `:2897` | 功能可用，但数据来源不同：代码用本地通讯录离职状态推断，未调用企微 `get_unassigned_list`（`wecom_client/transfer.py:67` 已封装但路由层未使用）。后果：企微侧已离职但本地通讯录未同步的成员会漏掉 |
| T-02 | 分配与接替 | P0 | 部分实现 | `transfers.py` customer `:468` / customer-active `:486` / group `:507` / records `:639` | `index.html` `m-transfer` `:1505`；`admin.js` `openTransferWizard` `:2946`、`loadTransferRecords` `:3063` | 已实现：客户/在职客户/群转移、分配记录。缺口：无 `transfer_result` 接替状态回查（`wecom_client/transfer.py:125` 已封装未使用），记录不聚合接替结果 |

### 2.7 组织管理

| 需求编号 | 功能点 | 优先级 | 状态 | 后端证据 | 前端证据 | 差异说明 |
| --- | --- | --- | --- | --- | --- | --- |
| O-01 | 组织架构 | P1 | 部分实现 | `wecom_sync.py` departments `:437`、members `:547` | `index.html` `page-orgchart` `:644`；`admin.js` `loadOrgChart` `:1447`、`loadOrgMembers` `:1518` | 已实现：部门树与成员。缺口：页内无同步按钮、无最近同步时间、成员列表无跟进客户数列 |
| O-02 | 门店映射 | P0 | 已实现 | `wecom_sync.py` store-mapping GET `:474` / PUT `:505` | `admin.js` `renderDeptTable` `:1595`、`quickToggleStore` `:1656`、`openStoreMapModal` `:1679` | 与 PRD 验收一致 |
| O-03 | 同步管理 | P1 | 部分实现 | `wecom_sync.py` 手动触发 `:124-283` 共 5 类；`scheduler.py` SYNC_JOBS `:21-35`（通讯录 03:00、统计 05:00） | `index.html` `page-sync` `:942`；`admin.js` `loadSyncTasks` `:1849`、`_renderSyncRow` `:1798`（仅「查看日志」）、`openSyncLog` `:2111` | 已实现：任务列表、进度、对象级日志、SSE 推送（`wecom_sync.py:956`）。缺口：任务行无「立即执行」、无「全部同步」、无「执行周期」列 |

### 2.8 系统管理

| 需求编号 | 功能点 | 优先级 | 状态 | 后端证据 | 前端证据 | 差异说明 |
| --- | --- | --- | --- | --- | --- | --- |
| Y-01 | 企微配置 | P0 | 口径不一致 | `wecom_config.py` GET `:182` / POST `:209` / test-connection `:290` / rotate `:337`（`:351-355` 旧记录立即 status=0）/ history `:409` | `index.html` `page-config` `:741`；`static/js/config-page.js` test-connection `:99`、rotate `:142`、history `:158` | 功能可用，两处口径不同：① Secret 构成与原型/PRD §7-1 的「两套 secret」表述不同，需确认以哪边为准；② 轮换后旧记录立即停用，而路由摘要写的是「旧记录灰度保留」，无灰度过渡期 |
| U-01 | 企业标签库 | P0 | 已实现 | `tags.py` list `:88` / create `:127` / delete `:210` | `index.html` `page-tags` `:591`、`m-newtag` `:1302`；`admin.js` `loadTagLib` `:511`、`deleteTag` `:565` | 按任务给定事实记为已实现 |
| U-02 | 账号管理 | P0 | 已实现 | `users.py` GET `:117` / POST `:148` / PUT `:188` / reset `:243` | `index.html` `page-users` `:1015`、`m-user` `:1133`、`m-userpwd` `:1189`；`admin.js` `loadUsers` `:2167`、`openUserModal` `:2225`、`openUserPwdModal` `:2305` | 按任务给定事实记为已实现 |
| U-03 | 系统配置 | P0 | 已实现 | `wecom_config.py` GET `:182` / POST `:209` / test-connection `:290` | `index.html` `page-config` `:741` | 按任务给定事实记为已实现 |
| U-04 | 数据同步 | P0 | 已实现 | `wecom_sync.py:124-956` | `index.html` `page-sync` `:942` | 按任务给定事实记为已实现 |
| U-05 | 角色 | — | 未实现（本轮开发中） | `app/main.py:136-152` 无角色路由 | `index.html` 无 `page-sys-role` | 本轮开发中，按任务要求不深入 |
| 无编号（PRD §1.4） | 操作日志 | 未定级 | 未实现 | `models.py` `SystemAuthLog` `:325` 有写入（auth/contactway/customers/msg_tasks/tags/transfers 共 13 处），全仓检索无 `select(SystemAuthLog` 读取，无查询路由 | `index.html` 无 `page-sys-log` | 审计数据已落库但无查询接口与页面 |
| R-01～R-04 | 角色权限相关 | — | 未实现（本轮开发中） | 无对应路由 | 无对应页面 | 本轮开发中，按任务要求不深入 |

---

## 三、未实现功能清单

### 3.1 P1（7 项）

| 功能 | 缺失内容 | 依赖 |
| --- | --- | --- |
| P-01 朋友圈任务创建 | `wecom_client` 无 moment 模块，无路由，无页面 | 新增企微 moment 接口封装与权限点 |
| P-02 朋友圈内容素材 | 同上，另缺素材上传 | 同上 |
| P-03 朋友圈发送结果 | 同上 | 同上 |
| C-06 自动打标签规则 | 无模型、无路由、无页面 | 先定「未跟进天数」口径（PRD §7-8） |
| G-03 入群欢迎语 | 无客户端封装、无路由、无页面 | 企微 group_welcome_template 接口封装 |
| 工作台首页 | 无页面无聚合接口 | 依赖的 4 个接口已具备，纯前端工作 |
| 操作日志 | 审计数据已落库，无查询接口与页面 | 仅需一个只读查询路由与页面 |

### 3.2 本轮开发中（5 项）

U-05、R-01、R-02、R-03、R-04：按任务要求只标注，不深入。

### 3.3 PRD §6.1 P2 项（供参考，未计入 39 项统计）

| 功能 | 现状 |
| --- | --- |
| 客户导出 | 未实现 |
| 成员确认通知增强 | 未实现 |
| 回调实时同步 | 已实现（`wecom_callback.py`，属反向差异） |
| 规则组标签 | 只读展示，不能维护 |
| 客户 SOP | 未实现 |
| 会话存档 | 已实现（`chatarchive.py`，属反向差异） |

---

## 四、部分实现功能清单

| 需求编号 | 功能点 | 优先级 | 缺口 | 缺口程度 |
| --- | --- | --- | --- | --- |
| C-01 | 客户列表 | P0 | 多选与批量操作条、立即同步、每页条数/跳页、空状态一键清空、头像渲染 | 中 |
| C-02 | 客户详情 | P0 | 「所在群」子页签、「触达记录」子页签 | 中 |
| C-04 | 批量打标签 | P0 | 批量选择与批量提交接口（仅有单客户接口） | 中 |
| C-07 | 渠道活码 | P0 | 独立备注字段、二维码下载、成员/部门选择器 | 中 |
| G-01 | 客户群列表 | P0 | 群标签筛选与列、每页条数/跳页、空状态一键清空（门店筛选已实现） | 轻 |
| G-02 | 客户群详情 | P1 | 入群方式、发群消息、成员分页 | 轻 |
| M-02 | 群发对象与内容 | P0 | 目标/标签/发送成员选择器、附件手写 JSON 且无素材上传、列表批量发起入口 | 重 |
| M-03 | 群发列表 | P0 | 草稿态 | 中 |
| S-01 | 客户与门店统计 | P0 | 排行按门店切换 | 轻 |
| S-03 | 流失分析 | P0 | 门店筛选、流失类型筛选与删除/拉黑区分、查看客户 | 中 |
| S-05 | 预警记录与通知 | P1 | 企微/邮件/短信渠道、通知对象列、查看 | 中 |
| T-02 | 分配与接替 | P0 | `transfer_result` 状态回查与记录聚合 | 中 |
| O-01 | 组织架构 | P1 | 页内同步按钮、最近同步时间、跟进客户数列 | 轻 |
| O-03 | 同步管理 | P1 | 行内立即执行、全部同步、执行周期列 | 轻 |

---

## 五、口径不一致项

| 编号 | 功能点 | 原型/PRD 口径 | 当前代码口径 | 影响 |
| --- | --- | --- | --- | --- |
| T-01 | 待分配池 | 调企微 `get_unassigned_list` | 本地推断：通讯录 `status=0` 成员名下有效跟进/群（`transfers.py:214-219`） | 通讯录未及时同步时漏项；与企微侧状态可能不一致 |
| Y-01 | 企微配置 | PRD §7-1 两套 secret 待确认；轮换为灰度过渡 | Secret 构成见 `wecom_config.py` 现有实现；轮换后旧记录立即停用（`:351-355`） | 两套 secret 需拍板；立即停用会导致旧 secret 的在途请求失败 |
| S-03 | 流失明细 | 流失类型可区分 | 数据源为跟进关系 `status=0`，删除与拉黑合并（`stats.py:516`） | 无法区分删除与拉黑 |
| — | 跟进状态枚举 | 原型按「未跟进天数」展示 | 代码枚举 0 正常 / 1 待继承 / 2 已继承 / 3 已离任（`admin.js:261` FOLLOW_STATE_LABEL） | 两者概念不同，PRD §7-8 待确认 |
| S-04 | 预警指标 | 原型 `r-metric` 下拉选项更多 | 仅 2 种指标 | 可配置范围偏窄 |
| S-02 | 行为统计列 | 原型列定义 | 代码列口径不同 | 展示含义需对齐 |
| O-02 | 门店映射语义 | 原型「设为门店」 | 代码为部门上溯最近 `is_store` 节点（`groups.py:104`） | 映射归属规则需确认 |

T-01、Y-01 计入 1.1 的口径不一致统计；其余 5 项为同页内的字段/枚举口径差异，已包含在对应功能点的状态内，不重复计数。

---

## 六、反向差异（代码多于原型）

以下功能原型未设计，代码已实现，各一句话带过：

- 会话存档：`chatarchive.py`（785 行）与 `wecom_client/msgaudit.py`，含存档成员与公海弹窗。
- 客户变更事件回调与重放：`wecom_callback.py`（252 行）。
- 数据库连接配置：`system_db.py` 与 `index.html` `page-dbconfig` `:1060`。
- 客户初始化分片、增量同步、SSE 推送：`wecom_sync.py:627-956` 与 `app/sync/`。
- 在职转接与开场白：`transfers.py:486` 的 customer-active。
- 群发创建失败态与频控风险确认：`msg_tasks.py` create 的 409+force、`index.html` `m-msgrisk` `:1432`。
- unionid 明文查看审计：`customers.py:556`。
- 规则组标签只读展示：`tags.py:88`。
- 登录与改密：`auth.py`。
- 预警规则删除与立即评估：`alerts.py:247`、`:269`。
- 事件中心：`index.html` `page-events` `:1087`。

---

## 七、建议后续开发顺序

只排顺序与依赖，不排期。

### 7.1 P0（按依赖与价值排序）

1. **G-01 余项**：群标签筛选与列。依赖 PRD §7-3「群标签来源」确认；若企微不提供，按 PRD「缺失则隐藏」处理即可关闭。其余两项（每页条数/跳页、空状态清空）为纯前端改动。
2. **M-02 与 C-01/C-04 批量操作**：成员/客户/标签选择器、素材上传封装（wecom_client 新增 media/upload）、列表多选与批量发起、批量打标签接口。三项共用选择器与多选组件，建议合并一个迭代。
3. **C-02 所在群**：新增「客户 → 所在群」查询接口与子页签。可先做本地群成员表关联，不依赖企微接口。
4. **S-03 筛选**：门店筛选与查看客户可直接做；流失类型区分需先定数据口径（当前仅跟进关系 status=0，无法区分删除/拉黑）。
5. **T-02 接替状态回查**：路由层调用已封装的 `transfer_result`，记录页聚合状态。可与 T-01 口径决策一并处理。
6. 其余 P0 小缺口：C-07 备注/下载/选择器、M-03 草稿态、S-01 门店切换。

### 7.2 P1

1. **朋友圈（P-01～P-03）**：wecom_client 新增 moment 模块，另需新权限点，需与 R-02 权限点字典协调，建议在 R 系列权限点方案稳定后启动。
2. **C-06 自动打标签规则**：先定「未跟进天数」口径与跟进状态枚举，再做规则模型与调度。
3. **G-03 入群欢迎语**：企微 group_welcome_template 封装。
4. **S-05 通知渠道**：企微消息渠道可复用现有 access_token 通道。
5. **操作日志**：审计数据已落库，只需查询路由与页面，成本低，可提前。
6. **工作台首页**：依赖接口齐备，纯前端聚合，可提前。
7. **O-03、O-01、G-02、C-07 小缺口**：按人力安排。
8. **Y-01 口径确认**：两套 secret 与轮换灰度需产品拍板后再改代码。

---

## 八、核对范围与局限

### 8.1 已核对

- 后端：`app/main.py` 路由挂载；`app/routers/` 下 15 个文件的路由装饰器与函数体（customers、groups、tags、wecom_sync、msg_tasks、stats、alerts、transfers、contactway、wecom_config、users 重点阅读；auth、wecom_callback、chatarchive、system_db 仅确认存在与挂载）。
- 客户端：`wecom_client/` 14 个文件的接口封装清单。
- 数据模型与请求模型：`app/models.py`、`app/schemas.py` 相关类。
- 前端：`static/index.html` 的页面与弹窗结构；`static/js/admin.js` 与 `static/js/config-page.js` 的相关函数。
- 基线：PRD v4.4 §3 功能点、§6.1 P2、§7 待确认假设；原型 MENU 与各页面控件。

### 8.2 未能核实的部分

| 项 | 说明 |
| --- | --- |
| 运行时行为 | 仅静态阅读，未启动服务、未联调企微、未连接数据库；「已实现」表示代码路径与 PRD 验收条款对应，不代表运行验证通过 |
| PRD v4.4 同步容错规则 | §4.1 第 1～5 条与 §5.3 成员级失败隔离为非功能要求，按任务指示未核实 |
| U-01～U-04 验收细节 | 按任务给定的已知事实记为已实现，未逐条重验 |
| U-05、R-01～R-04 | 本轮开发中，只标注未深入 |
| `app/sync/` 内部逻辑 | 仅阅读了 `scheduler.py` 的任务配置与 `msg_receipt.py` 的存在性，未逐行阅读同步执行逻辑 |
| 朋友圈 / 欢迎语 / 自动打标签 | 缺失结论基于关键词全局检索（moment、welcome、autotag、auto_tag）与 `app/models.py` 模型清单 |
| 性能指标 | PRD 非功能指标（响应时间、并发）未验证 |
| 「字典」 | PRD §1.4 提及，原型无对应页面，未纳入 |
| 代码变更 | 盘点期间代码在持续修改，行号以 2026-11-25 本次读取为准（`index.html` 1704 行、`admin.js` 3877 行、`groups.py` 378 行） |
