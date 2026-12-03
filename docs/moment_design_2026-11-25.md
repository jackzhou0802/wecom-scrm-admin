# 企微 SCRM 管理后台「朋友圈」功能 · 增量系统设计与任务分解

| 项 | 内容 |
|---|---|
| 日期 | 2026-11-25 |
| 作者 | 架构师 高见远 |
| 性质 | **增量设计，只出设计不写实现代码**；对已部署 UAT 的 `wecom-admin` 做功能补齐 |
| 范围 | PRD v4.4 §3.4（P-01 列表 / P-02 创建 / P-03 回执）、§2.2 权限矩阵、§4.3 流程、§5.1/§5.2 非功能 |
| 基线 | `企微SCRM产品需求文档PRD.md` v4.4；`企微SCRM交互原型.html`；`企微SCRM功能模块设计.md` §3.3.2/§4.3；`企微SCRM接口对接清单.md` §3.6/§五；`企微SCRM数据库设计.md` §2.11；`wecom-admin/docs/feature_gap_analysis_2026-11-25.md` §2.4/§7.2；`docs/role_perm_design_2026-11-25.md`；`docs/fix_tag_contract_2026-11-25.md`；`服务器/服务器环境说明.md`「QA 测试库」 |
| 视觉基准 | 现有 `static/index.html` + `static/js/admin.js` 的 B 端紧凑浅色风格（`card/card-hd/filters/alert info/tbl/pager/mask/modal/frow/fctl/tag/tbtn/minitbl/stat-mini`）。原型只作**字段与交互语义**基准，禁止另起视觉风格 |
| 已实际核对代码 | `app/rbac.py`、`app/data_scope.py`、`app/db.py`、`app/main.py`、`app/models.py:609-740`、`app/schemas.py:845-1089`、`app/routers/msg_tasks.py`、`app/sync/msg_receipt.py`、`app/sync/msg_poller.py`、`wecom_client/{externalcontact,groupmsg,token,rate_limit,contacts}.py`、`app/wecom_creds.py`、`migrations/versions/0003_role_perm.py`、`static/index.html`、`static/js/admin.js`、`tests/test_tag_contract.py`、`requirements.txt` |

> **第一优先级是接口契约**。2026-11-25 本仓刚因「按错误字段名解析企微响应」出线上事故（标签库 `tag_group[].tag[]` 被读成 `taglist/tag_id`，同步恒为 0 且测试全绿，见 `docs/fix_tag_contract_2026-11-25.md`）。故第 1 章给出**官方文档原文**字段，第 1.3 节给出结构守卫与金标准测试的强制约定，工程师不得凭想象写字段名、不得按实现反推 mock。

---

## 0. 硬性约束（逐条可检查）

| # | 约束 | 落地要求 |
|---|---|---|
| H1 | **只做本地开发，禁止真实企微写调用** | 禁止上传服务器、禁止重启/停止任何服务、禁止真实调用企微写接口（不得创建真实朋友圈任务、不得上传真实素材）。**所有企微出站必须用 mock transport**（注入 `httpx.AsyncClient` 桩，沿用 `ExternalContactClient(http_client=...)`）。用户确认「可以连 QA 测试库」指的是**数据库**，不改变对企微接口的禁令（§6） |
| H2 | **并行开发冲突** | 另一会话正在同一本地仓开发「角色权限」，21:00 仍有改动，涉及 `main.py`/`models.py`/`db.py`/`schemas.py`/`rbac.py`/`roles.py`/`index.html`/`admin.js`/`tests/test_role_perm.py`。**尽量新增文件**；共享文件只允许「最小追加式插入」，禁止整文件重写；**每次编辑任何共享文件前必须先用 Read 重读最新内容**，不要基于本设计写作时的行号（21:15 实测 `app/main.py` 已被对方修好，`import app.main` 不再缺路由，行号必然已变） |
| H3 | **不引入新第三方依赖** | `requirements.txt` 保持不变（已含 `httpx==0.28.1`）。`python-multipart` **未安装**，后端不得用 FastAPI `UploadFile`/`File`（见 §1.5） |
| H4 | **前端静态文件版本号** | `static/index.html` 中 `admin.js?v=20261125h` → `20261125i`；若改 `admin.css` 则 `20261124d` → `20261124e`。列为 T03 验收项 |
| H5 | **数据可见域不发明新机制** | 列表/详情行级可见域沿用 `app/data_scope.py` 的 `visible_task_creators(db, scope, login.username)`（按**创建人** `creator` 过滤，admin 全量），与 `msg_tasks.py` 一致；创建时 `sender_list.user_list` 必须 ∈ 可见域（同 `msg_tasks.py:221-228`）。不新增档位、不新增过滤函数 |
| H6 | **只增不改已有迁移** | 新迁移 `migrations/versions/0004_moment.py`，`down_revision='0003'`；不修改 `0001/0002/0003` |
| H7 | **审计** | 创建类操作（创建任务、素材上传、手动刷新回执、列表对账）全部落 `SystemAuthLog`（PRD §5.2），与业务写入同事务 |
| H8 | **成员确认机制** | 本地只创建任务、**不做直接外发**；`add_moment_task` 仅提交异步创建任务，成员在企微客户端确认后才发表；回执靠**主动轮询**（两阶段，§1.4/§5），回调实时同步留 P2，本期不实现 |

---

## 1. 实现方案与关键技术决策

### 1.1 总体结论

完全沿用现有技术栈与分层，**不引入任何新框架、新依赖、新分层**：

| 层 | 选型 | 理由 |
|---|---|---|
| 客户端防腐层 | 🆕 `wecom_client/moment.py`，继承 `ExternalContactClient` | 复用 `_get_token()`（客户联系 token）、`_request()`（40014/42001 失效重放）、`RateLimiter` 注入、`sanitize_errmsg` 脱敏、`decode_response_json` 容错解析 |
| 契约常量 | 🆕 `app/moment_contracts.py` | 官方字段名/限制/状态枚举的**单一事实来源**，客户端、同步服务、金标准测试共用；杜绝「实现与 mock 错在同一处」 |
| 路由 | 🆕 `app/routers/moments.py`（前缀 `/api/v1/wecom/moments`） | 与 `msg_tasks.py` 对称：create/list/detail/send-result/refresh/sync-list/upload |
| ORM | ✏️ `app/models.py` 追加 3 个模型 | 沿用 `BigIntPK`/`NOW`/统一审计字段/零外键/`Text` 存 JSON 字符串 |
| Schema | ✏️ `app/schemas.py` 追加请求响应类 | 沿用 pydantic v2 `Field` + `model_validator(mode="after")` 服务端双保险 |
| 迁移 | 🆕 `0004_moment.py`（MySQL）+ SQLite 由 `db.py` 的 `create_all` 自动建表 | 与 W10/W11/0003 双轨一致；**SQLite 无需改 `db.py`**（新表由 `create_all` 全量建立含索引） |
| 回执同步 | 🆕 `app/sync/moment_receipt.py` + `app/sync/moment_poller.py` | 对齐 `msg_receipt.py`/`msg_poller.py`：单任务一轮 `refresh_moment_task()` + 常驻协程指数拉长轮询 + 24h 窗口 |
| 权限 | 2 个新权限点 `wecom:moment:create`/`wecom:moment:read` | 与既有 `wecom:msg:create`/`wecom:msg:read` 命名对齐（功能模块设计 §4.3 建议的 `view`/`receipt` 与现有字典不一致，见 §8 #4） |
| 前端 | `index.html` 新增 1 个 section + 2 个 modal；`admin.js` 追加函数；`admin.css` 少量规则 | 原生 JS 单页多 section 是现状约束；`page-msglist` 是排版模板 |
| 测试 | 🆕 脚本式套件，默认 SQLite `sqlite://`，复用 `tests/test_member_skip.py` 夹具 | 与 `test_tag_contract.py`/`test_w7_msg.py` 风格一致 |

**架构模式**：维持 `routers/* → sync/* → models`、`routers/* → wecom_client/*`。不新增分层/缓存中间件/消息队列。
**依赖方向（严禁成环）**：`routers/moments.py → schemas/rbac/data_scope/moment_contracts/sync/moment_receipt`；`sync/moment_receipt.py → wecom_client/moment.py → ExternalContactClient`；`sync/moment_poller.py → sync/moment_receipt.py`；`moment_perm_bootstrap.py → role_service`（仅调既有 `invalidate_rbac_cache()`）。

### 1.2 接口契约核对结论（**最高优先级**，官方文档逐字核实）

| 官方章节 | URL | 更新 |
|---|---|---|
| 企业发表内容到客户的朋友圈（创建 / 获取任务创建结果） | https://developer.work.weixin.qq.com/document/path/95094 | 2025/09/11 |
| 获取客户朋友圈全部的发表记录（列表 / 任务 / 可见范围 / 发送结果 / 互动） | https://developer.work.weixin.qq.com/document/path/93443 | — |
| 上传附件资源 | https://developer.work.weixin.qq.com/document/path/95098 | 2025/06/10 |
| 上传临时素材 | https://developer.work.weixin.qq.com/document/path/90253 | — |
| 上传图片 | https://developer.work.weixin.qq.com/document/path/90256 | 2022/01/20 |
| 客户朋友圈概述 | https://work.weixin.qq.com/api/doc/90000/90136/93442 | — |
| 官方社区：`link.media_id` 必填实证（41006） | https://developer.work.weixin.qq.com/community/question/detail?content_id=16398072640142645661 | — |
| 官方社区：并发 ≤1 / 10 条每分钟（45033） | https://developer.work.weixin.qq.com/community/question/detail?content_id=16555335829535499422 | — |
| 官方社区：10 条/分钟 + 每月 10 万次（45009） | https://developer.work.weixin.qq.com/community/question/detail?content_id=16480433976581167095 | — |

#### 1.2.1 接口总表：真实契约 vs PRD / 接口清单

| # | 接口 | 方法 · 真实 URL | 真实关键字段 | PRD / 清单写法 | 核对结论 |
|---|---|---|---|---|---|
| 1 | 创建发表任务 `add_moment_task` | `POST /cgi-bin/externalcontact/add_moment_task?access_token=` | 请求 `text.content`/`attachments[]`/`visible_range{sender_list{user_list,department_list},external_contact_list{tag_list}}`；**响应 `{errcode,errmsg,jobid}`** | 「add_moment_task 调用成功」；数据库设计 §2.11 写「moment_id（add_moment_task 返回）」 | ❌ **创建是异步的，返回 `jobid` 而非 `moment_id`**。必须用 #2 换 `moment_id`。PRD/数据库设计/接口清单均漏掉这一层 |
| 2 | **获取任务创建结果** `get_moment_task_result` | `GET /cgi-bin/externalcontact/get_moment_task_result?access_token=&jobid=` | 响应 `{errcode,errmsg,status,type,result{errcode,errmsg,moment_id,invalid_sender_list{user_list,department_list},invalid_external_contact_list{tag_list}}}`；`status` 1开始/2创建中/3已完成；`type` 固定 `add_moment_task`；`jobid` 24h 有效 | **PRD、功能模块设计、接口清单、数据库设计中完全没有此接口** | ❗必须新增。本次最大接口缺口 |
| 3 | 获取企业全部的发表列表 `get_moment_list` | `POST /cgi-bin/externalcontact/get_moment_list?access_token=` | 请求 `start_time`(必填)/`end_time`(必填)/`creator`(可选)/`filter_type`(0企业/1个人/2所有)/`cursor`/`limit`(**最大20，默认20**)；响应 `moment_list[]{moment_id,creator,create_time,create_type,visible_type,text{content},image[]{media_id},video{media_id,thumb_media_id},link{title,url},location{...}}` + `next_cursor` | P-01 验收「get_moment_list 数据正确展示」；PRD 列表字段「任务名/文案摘要/执行成员数/可见范围/状态/创建时间」 | ❌ **不返回任务名/执行成员数/状态/可见范围明细**（只有 `visible_type` 0部分可见/1公开）；**企业发表的朋友圈不再返回 `creator`**；起止间隔 ≤30 天；**已删除的朋友圈不返回** |
| 4 | 获取客户朋友圈企业发表的列表 `get_moment_task` | `POST /cgi-bin/externalcontact/get_moment_task?access_token=` | 请求 `moment_id`(必填)/`cursor`/`limit`(最大1000，默认500)；响应 **`task_list[]{userid,publish_status}`** + `next_cursor`；`publish_status` 0未发表/1已发表 | 「朋友圈成员执行情况」 | ⚠️ 字段名是 `task_list`+`userid`+`publish_status`，**不是**群发的 `detail_list`/`sender_userid`/`status`（群发 0-4 五态，朋友圈只有 0/1）。**不可复用群发解析函数** |
| 5 | 获取客户朋友圈发表时选择的可见范围 `get_moment_customer_list` | `POST /cgi-bin/externalcontact/get_moment_customer_list?access_token=` | 请求 `moment_id`/`userid`/`cursor`/`limit`(最大1000，默认500)；响应 `customer_list[]{userid,external_userid}` + `next_cursor` | 接口清单写「朋友圈可见范围 / 详情」 | ⚠️ 语义是**「发表时选择的可见范围」**（≠ 送达成功列表）；本期 P-03 只要求送达明细，默认**不调用**（§8 #7） |
| 6 | 获取客户朋友圈发表后的可见客户列表 `get_moment_send_result` | `POST /cgi-bin/externalcontact/get_moment_send_result?access_token=` | 请求 `moment_id`/`userid`/`cursor`/`limit`(**最大5000，默认3000**)；响应 **`customer_list[]{external_userid}`** + `next_cursor`（**元素里没有 `userid`**） | PRD 写「送达客户明细」；team-lead 怀疑该接口不存在 | ✅ **确实存在**（官方 path/93443 第四节）。中文名「获取客户朋友圈发表后的可见客户列表」，即送达明细。`customer_list` 元素**只有 `external_userid`**，落库时 `member_userid` 由请求参数补上 |
| 7 | 获取客户朋友圈的互动数据 `get_moment_comments` | `POST /cgi-bin/externalcontact/get_moment_comments?access_token=` | 请求 `moment_id`/`userid`；响应 `comment_list[]{external_userid\|userid,create_time}` + `like_list[]{...}`（**无分页**） | PRD/清单未提及 | ➖ 本期**不需要**（PRD §3.4 无互动数据验收条款）。客户端可预留方法但不调用，留 P2 |
| 8 | **上传附件资源** `media/upload_attachment` | `POST /cgi-bin/media/upload_attachment?access_token=&media_type=image\|video\|file&attachment_type=1` | multipart/form-data，字段 **`media`**（需 `filename`/`filelength`/`content-type`）；响应 `{errcode,errmsg,type,media_id,created_at}`；`attachment_type` 1朋友圈/2商品图册；`media_id` **3 天有效**、企业内应用间共享 | PRD/team-lead 提「企微 media/upload、upload_img」 | ❗**朋友圈附件的正确接口是 `media/upload_attachment`（`attachment_type=1`）**，不是 `media/upload`、也不是 `upload_img`。链接封面 `link.media_id` 同样走此接口（先传图片拿 media_id） |
| 9 | 上传临时素材 `media/upload` | `POST /cgi-bin/media/upload?access_token=&type=image\|voice\|video\|file` | multipart `media`；响应 `{errcode,errmsg,type,media_id,created_at}`；3 天有效 | 清单未列 | ⚠️ 通用临时素材接口，**不带 `attachment_type`**，非朋友圈附件专用。本期**不作为朋友圈素材来源** |
| 10 | 上传图片 `media/uploadimg` | `POST /cgi-bin/media/uploadimg?access_token=` | multipart；响应 **`{errcode,errmsg,url}`**（**永久 URL，不是 media_id**）；5B~2MB；每月 3000 张/每天 1000 张；「仅能用于图文消息正文中的图片展示，或者给客户发送欢迎语等」 | team-lead 写 `upload_img` | ❌ 接口名是 **`uploadimg`（无下划线）**；返回 `url` 而非 `media_id`；**完全不适用于朋友圈附件** |

#### 1.2.2 官方请求/响应 JSON 原文（工程师与金标准测试逐字使用）

**① `add_moment_task`（官方 95094）**

```json
// 请求
{
  "text": {"content": "文本消息内容"},
  "attachments": [
    {"msgtype": "image", "image": {"media_id": "MEDIA_ID"}},
    {"msgtype": "video", "video": {"media_id": "MEDIA_ID"}},
    {"msgtype": "link", "link": {"title": "消息标题", "url": "https://example.link.com/path", "media_id": "MEDIA_ID"}}
  ],
  "visible_range": {
    "sender_list": {"user_list": ["zhangshan", "lisi"], "department_list": [2, 3]},
    "external_contact_list": {"tag_list": ["etXXXXXXXXXX", "etYYYYYYYYYY"]}
  }
}
// 响应（注意：是 jobid，不是 moment_id）
{"errcode": 0, "errmsg": "ok", "jobid": "xxxx"}
```

**② `get_moment_task_result`（官方 95094）**

```json
{
  "errcode": 0, "errmsg": "ok", "status": 1, "type": "add_moment_task",
  "result": {
    "errcode": 0, "errmsg": "ok", "moment_id": "xxxx",
    "invalid_sender_list": {"user_list": ["zhangshan", "lisi"], "department_list": [2, 3]},
    "invalid_external_contact_list": {"tag_list": ["xxx"]}
  }
}
```

**③ `get_moment_list`（官方 93443）**

```json
// 请求
{"start_time": 1605000000, "end_time": 1605172726, "creator": "zhangsan", "filter_type": 1, "cursor": "CURSOR", "limit": 10}
// 响应
{
  "errcode": 0, "errmsg": "ok", "next_cursor": "CURSOR",
  "moment_list": [
    {
      "moment_id": "momxxx", "creator": "xxxx", "create_time": 1605000000,
      "create_type": 1, "visible_type": 1,
      "text": {"content": "test"},
      "image": [{"media_id": "WWCISP_xxxxx"}],
      "video": {"media_id": "WWCISP_xxxxx", "thumb_media_id": "WWCISP_xxxxx"},
      "link": {"title": "腾讯网-QQ.COM", "url": "https://www.qq.com"},
      "location": {"latitude": "23.10647", "longitude": "113.32446", "name": "广州市 · 广州塔"}
    }
  ]
}
```

> `create_type`：0企业/1个人；`visible_type`：0部分可见/1公开。官方补充：「**企业发表内容到客户的朋友圈接口创建的朋友圈不再返回 `creator` 字段**」「起止时间间隔不能超过 30 天」「API 接口将不会返回已经删除的朋友圈记录」。
> ⚠️ **第三方 Apifox 镜像把 `limit` 写成「最大 100 / 默认 100」，与官方 93443 的「最大 20 / 默认 20」冲突。以官方为准，本地分页常量取 20。**

**④ `get_moment_task`（官方 93443）**

```json
// 请求
{"moment_id": "momxxx", "cursor": "CURSOR", "limit": 10}
// 响应
{"errcode": 0, "errmsg": "ok", "next_cursor": "CURSOR",
 "task_list": [{"userid": "zhangsan", "publish_status": 1}]}
```

**⑤ `get_moment_customer_list`（官方 93443，本期默认不调用）**

```json
// 请求
{"moment_id": "momxxx", "userid": "xxx", "cursor": "CURSOR", "limit": 10}
// 响应
{"errcode": 0, "errmsg": "ok", "next_cursor": "CURSOR",
 "customer_list": [{"userid": "xxx", "external_userid": "woAJ2GCAAAXtWyujaWJHDDGi0mACCCC"}]}
```

**⑥ `get_moment_send_result`（官方 93443）**

```json
// 请求
{"moment_id": "momxxx", "userid": "xxx", "cursor": "CURSOR", "limit": 100}
// 响应
{"errcode": 0, "errmsg": "ok", "next_cursor": "CURSOR",
 "customer_list": [{"external_userid": "woAJ2GCAAAXtWyujaWJHDDGi0mACCCC"}]}
```

**⑦ `get_moment_comments`（官方 93443，本期不调用）**

```json
{"errcode": 0, "errmsg": "ok",
 "comment_list": [{"external_userid": "woAJ2GCAAAXtWyujaWJHDDGi0mACAAA", "create_time": 1605172726},
                  {"userid": "zhangshan", "create_time": 1605172729}],
 "like_list": [{"external_userid": "woAJ2GCAAAXtWyujaWJHDDGi0mACBBB", "create_time": 1605172726},
               {"userid": "zhangshan", "create_time": 1605172720}]}
```

**⑧ `media/upload_attachment`（官方 95098）**

```javascript
POST https://qyapi.weixin.qq.com/cgi-bin/media/upload_attachment?access_token=accesstoken001&media_type=TYPE&attachment_type=1 HTTP/1.1
Content-Type: multipart/form-data; boundary=-------------------------acebdf13572468

---------------------------acebdf13572468
Content-Disposition: form-data; name="media";filename="wework.txt"; filelength=6
Content-Type: application/octet-stream

mytext
---------------------------acebdf13572468--
```

```json
{"errcode": 0, "errmsg": "", "type": "image",
 "media_id": "1G6nrLmr5EC3MMb_-zK1dDdzmd0p7cNliYu9V5w7o8K0", "created_at": 1380000000}
```

#### 1.2.3 限制与语义核对（本地强校验依据）

| 限制项 | 官方口径 | 本地处理 |
|---|---|---|
| 创建频率 | **10 条/分钟**；**每月 10 万次**；官方社区技术支持明确「**并发数不能超过 1**」（3 并发即 45033 拒绝） | 客户端内置进程内 `asyncio.Lock` 串行化 `add_moment_task`；`RateLimiter(min_interval=6.0)` 兜底；常量 `MOMENT_CREATE_CONCURRENCY=1`；45009/45033 按既有 `classify_error` 归 `rate_limit` 由 `call_with_retry` 退避 |
| 接口清单写「单条 ≤1000 人次」 | 官方 95094/93443/官方社区**均未找到**；95094 只写 `sender_list.user_list` 最多 10 万 | ❗疑似误传。本地**不实现该硬限制**，创建页仅软提示；§8 #3 |
| 文案 | `text.content` ≤ **2000 字 / 4000 字节**；`text` 与 `attachments` 不能同时为空（社区实证 41089） | `MOMENT_TEXT_CHAR_LIMIT=2000`/`MOMENT_TEXT_BYTE_LIMIT=4000` 双校验 |
| 附件 | 图片 ≤9 **或** 视频 1 **或** 链接 1；**类型只能三选一，混用报 `invalid attachments msgtype`**；`image/video/link.media_id` 均必填（link 缺 media_id 报 41006，社区实证）；`link.title` ≤64 字(128 字节)；`link.url` 必填；视频 ≤30s/≤10MB | schema `model_validator` 强制「同类型+数量上限+必填字段」；前端 radio 三选一 + 数量拦截 |
| 可见范围 | `sender_list.user_list` ≤10 万；**`sender_list.department_list` 存在（PRD 漏写）**；`external_contact_list.tag_list` **仅支持企业客户标签，不支持规则组标签**（与 PRD §3.1.6 首期只用 type=1 一致）；四种组合语义见官方 95094「可见范围说明」 | 创建页「谁执行/谁可见」预览按官方四种组合渲染；标签下拉只取 `wecom_corp_tag` 中 type=1；本地 `MOMENT_SENDER_LIMIT=100` 保守上限 |
| 素材 | 文件 >5B；image 10MB JPG/PNG，**朋友圈图片长边 ≤10800 像素、短边 ≤1080 像素**；video 10MB MP4 ≤30s；file 10MB；**朋友圈只支持图片、视频**；`media_id` 3 天有效 | 上传端点前置校验大小/扩展名；本地记 `created_at` 并在创建页做 3 天过期提示（§8 #10） |
| 权限 | `add_moment_task`/`get_moment_list`/`upload_attachment` 需「配置到**客户联系可调用应用**列表中的自建应用 secret」；`get_moment_task`/`get_moment_customer_list`/`get_moment_send_result` 客户联系 secret 或自建应用 secret 均可；**2023-12-01 起不再支持系统应用 secret** 调 `upload_attachment` | 复用 `app/sync/msg_receipt.py:build_groupmsg_client()` 凭证模式（`WeComAccessConfig` + `decrypt_api_secret`），新建 `build_moment_client(db)` 同构；同样走 `CONTACT_TOKEN_SCOPE="contact"` |
| 列表 | 起止 ≤30 天；`limit` ≤20；`next_cursor` 空串表示无更多；已删除记录不返回 | 对账只回溯近 30 天，分页 `limit=20`，`MOMENT_LIST_PAGE_SAFE` 防死循环 |

#### 1.2.4 与 PRD / 原型 / 数据库设计的差异汇总

1. **创建是异步的**：PRD §4.3 漏掉「异步创建任务 → 轮询 `get_moment_task_result` → 得到 `moment_id`」这一层。本地状态机须新增 `submitting`。
2. **P-01 列表字段无法由 `get_moment_list` 单独满足**：任务名/执行成员数/可见范围/状态/创建人全部来自**本地任务表**；`get_moment_list` 仅用于「对账与补齐」（验证 `moment_id` 真实存在、回填 `create_time`/`create_type`/`visible_type`/附件 media_id、发现企微侧新增删除）。**验收口径需重新定义**（§8 #2）。
3. **素材上传接口名全错**：正确为 `media/upload_attachment`（`attachment_type=1`）；`upload_img` 不存在、返回 `url`；`media/upload` 非朋友圈专用。
4. **`get_moment_send_result` 存在**，但语义是「发表后的可见客户列表」，字段名 `customer_list[].external_userid`（无 `userid`）。
5. **数据库设计 §2.11** 的 `moment_id` 注释「add_moment_task 返回」错误；且只有 2 张表（任务+混合回执），本设计拆为 3 张（对齐群发，§3）。
6. **功能模块设计 §4.3** 建议 3 个权限点 `create/view/receipt`；现有 `rbac.py` 群发用 2 个，本设计对齐为 2 个。
7. **差异分析 §2.4** 的 P-01/P-02/P-03 编号与 PRD §3.4 不一致（差异分析把 P-01 记为「创建任务」）。**本设计一律按 PRD §3.4**：P-01 列表/P-02 创建/P-03 回执。
8. **原型 `#m-newmoment` 无「任务名」输入框**（`confirmMoment()` 用文案前 14 字 `slice(0,14)` 当任务名），但 PRD P-01 要求列表展示任务名 → 需补输入框（§8 #5）。

### 1.3 防呆设计（对齐 `fix_tag_contract` 三条教训，强制）

> 事故回顾（`docs/fix_tag_contract_2026-11-25.md` §七）：① 对外部接口的假设必须用真实响应验证一次；② mock 与实现同源、错在一起时测试通过没有信息量，必须留取自真实响应原始结构的金标准用例；③ **「0 个」不是成功**，全量拉取空结果应显式失败或告警。

| 措施 | 实现 |
|---|---|
| **D1 契约单一事实来源** | `app/moment_contracts.py` 定义字段名常量（`KEY_MOMENT_LIST="moment_list"`、`KEY_TASK_LIST="task_list"`、`KEY_CUSTOMER_LIST="customer_list"`、`KEY_NEXT_CURSOR="next_cursor"`、`KEY_PUBLISH_STATUS="publish_status"`、`KEY_JOBID="jobid"`、`KEY_MOMENT_ID="moment_id"`、`KEY_RESULT="result"` …）、官方限制常量、状态枚举、`GOLDEN_*` 官方 JSON 夹具（逐字取自 §1.2.2）。**客户端/同步服务/测试一律 import，禁止散落字符串字面量解析字段名** |
| **D2 响应结构守卫** | `assert_recognizable(data, expected_key, api_name)`：检查 `errcode in (None,0)` 且 `expected_key` 在响应顶层**且值为 list/dict**；不满足抛 `MomentContractError`（`error_code="SHAPE"`）。逐接口守卫键：`add_moment_task→jobid`、`get_moment_task_result→result`、`get_moment_list→moment_list`、`get_moment_task→task_list`、`get_moment_send_result→customer_list`、`upload_attachment→media_id`。参考 `app/sync/tags.py:93` `_assert_recognizable`，错误信息附「顶层键=sorted(keys)」 |
| **D3 「0 条不是成功」** | ① `get_moment_list` 结构认不出 → 对账 `failed`，remark 以 `[SHAPE]` 开头，**不静默成功**；② 本地存在 `submitting`/`created` 且落在窗口内，而企微 `moment_list` 为空或不含该 `moment_id` → 标 `suspicious_empty`，写 WARNING + remark，**不自动置 done**；③ `get_moment_task` 返回 `task_list=[]` 且状态 `created` → 保持 `created`、记「回执为空，待下轮」，**不推进 done**（与 `msg_receipt.compute_status` 的 `total>0` 口径一致）；④ 单成员 `get_moment_send_result` 失败 → 记日志继续，但 `RefreshResult` 聚合提示 |
| **D4 显式非空断言** | 未返回 `jobid` → 抛 `WeComApiError(None,"add_moment_task 未返回 jobid")`；`status==3` 但 `result.moment_id` 空 → 抛 `MomentContractError("SHAPE")`；上传未返回 `media_id` → 同上。绝不 `.get() or ""` 后当成功继续 |
| **D5 金标准测试** | `tests/test_moment_contract.py` 夹具**逐字复制 §1.2.2 官方 JSON**，并**反向断言**：把 `moment_list` 读成 `task_list`、把 `jobid` 当 `moment_id`、把 `publish_status` 当 `status` 时用例必须红。mock 由 `httpx.MockTransport` 提供，**禁止按实现返回结构写 mock** |
| **D6 零真实出站** | 全部测试注入 `http_client=<MockTransport>`；`build_moment_client(db)` 在测试中替换为桩工厂；任何测试路径不得命中 `qyapi.weixin.qq.com` |

### 1.4 两阶段状态机与主动轮询（H8）

**核心事实**：`add_moment_task` 只提交**异步创建任务**，返回 `jobid`（24h 有效）；必须轮询 `get_moment_task_result` 到 `status==3` 才拿到 `moment_id`；此后才是「成员在企微终端确认发表」，服务端只能主动轮询感知。本地**不做直接外发**，回调实时同步留 P2。

```
本地状态机（wecom_moment_task.status）：

submitting ──get_moment_task_result(status=3, result.errcode=0)──> created
    │                                                                  │
    │ result.errcode≠0 / jobid 超 24h 未 status=3                        │ task_list 出现 publish_status=1
    ▼                                                                  ▼
  failed                                                          confirming ──全员已发表──> done
                                                                       └──24h 窗口到期仍有未发表──> partial

终态：failed / done / partial（partial 允许手动刷新，poller 不再主动派发）
```

`app/sync/moment_poller.py` 与 `msg_poller.py` 同构（指数拉长 30s 起步 → 1h 封顶、24h 窗口、独立 `SessionLocal`、异常收敛为日志），`run_once()` 处理**两类 due 任务**：

- **阶段 A（`status=submitting`，有 `jobid`）**：调 `get_moment_task_result(jobid)`；`status in (1,2)` → 仅更新 `last_poll_time`；`status==3` → 守卫 → 写 `moment_id`/`job_status`/`invalid_sender_list`/`invalid_external_contact_list`，置 `created`；`result.errcode≠0` 或超 24h → 置 `failed` 并写脱敏 `fail_errmsg`。
- **阶段 B（`status in (created,confirming)`，有 `moment_id`）**：`get_moment_task`（cursor 分页）→ upsert 成员回执；对 `publish_status==1` 的成员逐个 `get_moment_send_result`（cursor 分页）→ upsert 送达明细；`compute_status(total, published, current)` 推进状态机。

> **P95 ≤3s（PRD §5.1，企微侧耗时除外）的保证**：创建端点**只发一次** `add_moment_task` 出站并落库 `submitting`，**不等待 `get_moment_task_result`**；素材上传是独立前置端点，不计入创建耗时；所有回执/对账/异步结果在后台协程完成。创建端点本地耗时 = 一次出站 + 一次 DB 写 + 一次审计写。

### 1.5 素材上传通道决策（H3，不新增依赖）

`requirements.txt` 无 `python-multipart`，FastAPI `UploadFile`/`File` 不可用。两方案：

| 方案 | 做法 | 权衡 |
|---|---|---|
| **A（推荐，默认）** | 前端 `FileReader.readAsDataURL` → 去掉 `data:...;base64,` 前缀 → JSON `POST {media_type, filename, content_type, content_base64}`；后端 `base64.b64decode`，校验后用 `httpx.AsyncClient.post(url, params=..., files={"media": (filename, bytes, content_type)})` 转发企微 | 纯 JSON body，无需 FastAPI multipart 解析；前端原生能力；10MB → ~13.3MB 请求体（可接受）。服务端设 `MOMENT_UPLOAD_MAX_BYTES=10MB` 并限制 base64 长度防 OOM |
| B（备选） | 前端 `POST` 原始二进制 `application/octet-stream`，`X-File-Name` header（URL 编码）+ query `media_type`；后端 `await request.body()` 读字节再转发 | 无 base64 膨胀；但文件名编码、大小限制需自行处理，`api()` 前端封装需扩展 |

**推荐 A**，列入 §8 #9 请用户拍板。后端**只新增一个方法** `MomentClient.upload_attachment(...)`：复用基类 `_get_token()`/`_store.invalidate()`/`_rate_limiter`，自行发 multipart（**不修改 `ExternalContactClient._request`**——它只支持 JSON body，改共享基类会撞并行工作线）。返回前经 D2/D4 守卫校验 `media_id` 非空。`media_id` 3 天有效：上传响应记 `created_at`，前端附件项保存；创建提交前任一附件超 3 天则前端拦截提示「素材已过期，请重新上传」，后端 `MomentTaskCreateRequest` 同步校验（双保险）。

### 1.6 权限点与 DB 驱动角色权限的协调（关键）

现状（`app/rbac.py` 实测）：`ALL_PERMS` 共 30 个权限点，**无 moment 相关**；群发用 `PERM_MSG_CREATE="wecom:msg:create"`/`PERM_MSG_READ="wecom:msg:read"`；`ROLE_PERMS[admin]=ALL_PERMS`；`PERM_GROUPS` 是前端矩阵唯一来源，注释明确「**新增权限点必须同时登记三处：常量、ALL_PERMS、本目录**」。`role_perm_design` 已把「角色→权限点」改为**库内可配置**（`system_role`/`system_role_perm`），运行时经 `role_service.get_role_bundle` 读；`ROLE_PERMS` 降级为 seeding 默认值与兜底。**关键陷阱**：`seed_builtin_roles()` 只在「角色行不存在」时写默认权限点，**存量库（UAT 已部署）不会自动获得新权限点**。

因此新增 `app/moment_perm_bootstrap.py`（一次性、幂等）：

1. 检查 `system_role`/`system_role_perm`/`system_auth_log` 表存在性；任一不存在 → 只告警、不阻断、**不写标记**（等并行工作线完成后下次启动再补）。
2. 幂等标记：查 `system_auth_log` 是否已有 `action='moment_perm_bootstrap'`；有 → 直接返回。**这一步必须**：否则每次启动都补齐会覆盖管理员在「角色权限配置」页手动移除的权限，违反 R-02「被清空编辑后不得回退为默认（以库内为准）」。
3. 无标记 → 按 PRD §2.2 矩阵 `INSERT` 缺失的 `(role_code, perm)`（**只增不删、不覆盖**）：`wecom:moment:create` → `admin`/`ops_manager`/`store_leader`/`ops_specialist`；`wecom:moment:read` → 上述 + `viewer`；`wecom_member` 两者皆无；已存在的自定义角色**不自动授予**。
4. 调既有 `role_service.invalidate_rbac_cache()` 使缓存失效（**不改 `role_service.py` 文件**）；写一条 `SystemAuthLog(action='moment_perm_bootstrap', status=1)` 作标记，同一事务提交。
5. `app/main.py` 的 `create_app()` 中 `role_service.seed_builtin_roles()` 之后追加**一行**调用（T04 统一改 main.py）。

`app/rbac.py` 登记（T01）：常量 `PERM_MOMENT_CREATE`/`PERM_MOMENT_READ`；`ALL_PERMS` 追加 2 项（admin 自动获得）；`PERM_GROUPS["触达运营"]` 追加 2 项中文名；`ROLE_PERMS` 的 `ops_manager`/`store_leader`/`ops_specialist`/`viewer` 四个显式 frozenset 各追加（作为**新装库** seeding 默认值，存量库由 bootstrap 补齐）。

### 1.7 数据可见域方案（H5）

| 场景 | 口径 |
|---|---|
| 列表 `GET /` | `scope=get_visible_scope(login, db)`；`scope.wecom_userids is not None` 时用 `visible_task_creators(db, scope, login.username)` 得创建人集合 `WHERE creator IN (...)`；admin 全量不加过滤。同 `msg_tasks.list_msg_tasks():435-440` |
| 详情/送达明细/刷新/对账 | 统一 `_load_task_or_404(db, task_id, login, scope)`，不存在与不可见共用常量 `MOMENT_TASK_NOT_FOUND_MSG="朋友圈任务不存在"`，**响应逐字节一致防探测** |
| 创建时 | ① `sender_userids` 必须在职（`WeComMember.status==1`）且 ∈ `scope.wecom_userids`（否则 403，同 `msg_tasks.py:221-228`）；② `visible_tag_list` 是标签圈选，由**企微侧执行**，本地不做行级预过滤（与群发 `tag/all` 口径一致，注释固化）；③ 本期不提供 `department_list` 入参（§8 #13） |
| 不做的事 | 不按「执行成员」放行 viewer、不新增档位、不新增过滤函数、不改 `app/data_scope.py` |

---

## 2. 完整文件清单（相对 `wecom-admin/`）

> 图例：🆕 新增 / ✏️ 修改（**全部为最小追加式插入**）。共享文件（`models.py`/`rbac.py`/`schemas.py`/`main.py`/`index.html`/`admin.js`/`admin.css`/`README.md`）编辑前必须重读最新内容。

| # | 文件 | 类型 | 改动点 | 任务 |
|---|---|---|---|---|
| 1 | `app/moment_contracts.py` | 🆕 | 官方字段名常量、限制常量、状态枚举、`GOLDEN_*` 官方 JSON 夹具、`MomentContractError`、`assert_recognizable(data, expected_key, api_name)`、`compute_status(total, published, current)` 纯函数 | T01 |
| 2 | `wecom_client/moment.py` | 🆕 | `MomentClient(ExternalContactClient)`；路径常量；`add_moment_task()`/`get_moment_task_result(jobid)`/`get_moment_list()`/`get_moment_task()`/`get_moment_customer_list()`(预留)/`get_moment_send_result()`/`get_moment_comments()`(预留不调用)/`upload_attachment()`；前置强校验 + 结构守卫 + 分页 `limit` 夹取 + 串行 `asyncio.Lock` + `RateLimiter`；**不修改基类** | T01 |
| 3 | `app/models.py` | ✏️ | 文件**末尾追加** 3 个 ORM 类：`WeComMomentTask`/`WeComMomentReceipt`/`WeComMomentSendDetail`（§3）。不改任何既有类 | T01 |
| 4 | `migrations/versions/0004_moment.py` | 🆕 | `revision='0004'`、`down_revision='0003'`；`upgrade()` 建 3 表（唯一键/索引/comment，零外键，`sa.BigInteger()` 主键，`server_default=sa.text('CURRENT_TIMESTAMP')`）；`downgrade()` 逆序 drop。**不做数据 seeding**（沿用 0003 约定） | T01 |
| 5 | `app/rbac.py` | ✏️ | 追加 2 个 `PERM_MOMENT_*` 常量；`ALL_PERMS` 追加 2 项；`PERM_GROUPS["触达运营"]` 追加 2 项；`ROLE_PERMS` 的 4 个显式角色 frozenset 各追加。**不改 `require_auth`/`require_perm`/`LoginUser`** | T01 |
| 6 | `app/moment_perm_bootstrap.py` | 🆕 | `ensure_moment_perms()`：表存在性检查 → `system_auth_log` 幂等标记 → 只增不删 INSERT → `role_service.invalidate_rbac_cache()` → 写标记；全程 try/except 收敛为日志，绝不阻断启动 | T01 |
| 7 | `app/schemas.py` | ✏️ | 文件**末尾追加** `MomentAttachment`/`MomentTaskCreateRequest`/`MomentUploadRequest`/`MomentUploadResponse`/`MomentTaskItem`/`MomentTaskListResponse`/`MomentMemberStatusItem`/`MomentTaskStats`/`MomentTaskDetail`/`MomentSendResultItem`/`MomentSendResultListResponse`/`MomentRefreshResponse`/`MomentSyncListResponse`/`MomentTaskCreateResponse`。不改既有类 | T02 |
| 8 | `app/routers/moments.py` | 🆕 | 7 个端点（§4）；复用 `visible_task_creators`/`get_visible_scope`/`_load_task_or_404` 同构实现；`build_moment_client(db)`；`SystemAuthLog` 审计；`call_with_retry`；错误码映射 | T02 |
| 9 | `app/sync/moment_receipt.py` | 🆕 | `refresh_moment_task(db,client,task)`（阶段 B）/`resolve_moment_job`（阶段 A）/`sync_moment_list`（对账）/`build_moment_client`；upsert 幂等（`begin_nested` + `IntegrityError` 兜底，同 `msg_receipt.py`）；`RefreshResult` | T02 |
| 10 | `app/sync/moment_poller.py` | 🆕 | `MomentReceiptPoller`/`poll_loop`/`run_once`/`is_due`/`next_interval_seconds`，与 `msg_poller.py` 同构，额外支持 `submitting` 阶段 A；env 加速参数 `SCRM_MOMENT_POLL_*` | T02 |
| 11 | `static/index.html` | ✏️ | ① 新增 `<section class="page" id="page-momentlist">`（照 `page-msglist` 排版：card-hd + filters + alert info + tbl + pager），列头按 PRD：任务名/文案摘要/执行成员数/可见范围/状态/创建时间/创建人/操作；② 新增 `#m-newmoment`（任务名、文案、附件类型 radio 三选一 + 上传、执行成员多选、可见客户标签、谁执行/谁可见预览、成员确认提示）；③ 新增 `#m-momentdetail`（配置 info-grid + 回执统计三个 stat-mini + 成员状态 minitbl + 送达明细分页 + 刷新按钮）；④ **版本号 `admin.js?v=20261125h` → `20261125i`**（若改 css 一并 `20261124d` → `20261124e`） | T03 |
| 12 | `static/js/admin.js` | ✏️ | 追加 `MOMENT_API`；`MODULES.msg.subs` 追加 `{page:"momentlist", name:"朋友圈", perm:"wecom:moment:read"}`；`onPageShown` 分支；`canCreateMoment`/`loadMoments`/`renderMomentRows`/`openMomentModal`/`momentTypeChange`/`uploadMomentAttachment`/`buildMomentCreatePayload`/`submitMomentCreate`/`openMomentDetail`/`renderMomentDetail`/`loadMomentSendResult`/`refreshMomentReceipt`/`syncMomentList`/`MOMENT_STATUS_TAG`。沿用 `api()`/`esc()`/`showMsg()`/`fmtTime()`/`btnLoading()` | T03 |
| 13 | `static/css/admin.css` | ✏️ | 仅追加少量规则（`.att-item`/`.moment-preview`/`.moment-scope-chip`，现有已覆盖则可零改动；**零改动则不动版本号**）。禁止改既有规则 | T03 |
| 14 | `app/main.py` | ✏️ | **集中在 T04 一次编辑、一次重读**：① `create_app()` 中 `seed_builtin_roles()` 后加 `ensure_moment_perms()`；② `app.include_router(moments.router)`；③ `_lifespan` 中 `moment_poller.start()`/`await moment_poller.stop()`；④ import 区追加 2~3 行。**禁止整文件重写** | T04 |
| 15 | `tests/test_moment_contract.py` | 🆕 | **金标准**：官方 JSON 夹具（§1.2.2 逐字）、字段名守卫、反向断言（错字段名必红）、`jobid`≠`moment_id`、分页上限、结构认不出抛 `SHAPE`、空列表不推进 done | T04 |
| 16 | `tests/test_moment_flow.py` | 🆕 | 脚本式：P-02 创建（mock，附件三选一/可见域/审计）→ 阶段 A 解析 jobid → 阶段 B 回执 upsert → P-03 三要素 → P-01 列表 + 404 防探测 → 权限 403；覆盖 `submitting/created/confirming/done/failed` | T04 |
| 17 | `tests/test_moment_qa.py` | 🆕 | 脚本式主入口（`__main__` + `base.section()` + `base.record()` + 末尾报告），串跑上面两组；注入 `httpx.MockTransport`，断言零真实出站 | T04 |
| 18 | `tests/test_moment_regression.py` | 🆕 | 回归既有套件：`test_w7_msg.py`/`test_tag_contract.py`/`test_role_perm.py`/`test_w5_tags.py`；SQLite 默认 + MySQL QA 库可选两种模式各跑一遍，输出对照报告 | T05 |
| 19 | `README.md` | ✏️ | 追加「朋友圈」章节：功能/端点表/权限点/环境变量（`SCRM_MOMENT_POLL_*`）/迁移命令/素材 3 天有效期/官方接口文档链接 | T05 |
| 20 | `docs/moment_release_checklist_2026-11-25.md` | 🆕 | 发布检查清单（备份 / `alembic upgrade head` / 权限点回填验证 SQL / 版本号核对 / 禁重启与禁真实写调用复核 / 回滚步骤） | T05 |

**合计 20 个文件：新增 13、修改 7（均为共享文件）。**

---

## 3. 数据表结构 + 迁移设计

> 沿用数据库设计 §2.11 的两张表名，**扩展字段**并**新增第三张送达明细表**，与 `wecom_msg_task`/`wecom_msg_receipt`/`wecom_msg_send_detail` 完全对称（工程师可直接复用 `msg_receipt.py` 的 upsert 写法）。所有表零外键、统一审计 6 字段（`creator`/`create_time`/`updater`/`update_time`/`deleted`，`NOW` server_default）。JSON 列一律 `Text` + `json.dumps(ensure_ascii=False)`（SQLite/MySQL 双兼容，同群发）。

### 3.1 `wecom_moment_task`（朋友圈任务主表）

| 字段 | 类型 | 可空 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | BIGINT UNSIGNED PK AI | 否 | — | 主键 |
| `task_name` | VARCHAR(128) | 否 | — | 任务名（PRD P-01；前端必填，留空取文案前 20 字） |
| `jobid` | VARCHAR(128) | 是 | NULL | **add_moment_task 返回的异步任务 id**（24h 有效），阶段 A 凭据 |
| `moment_id` | VARCHAR(128) | 是 | NULL | **get_moment_task_result 返回的朋友圈 id**，阶段 B 凭据 |
| `job_status` | SMALLINT | 是 | NULL | 官方 `status`：1 开始/2 创建中/3 已完成 |
| `status` | VARCHAR(16) | 否 | `submitting` | 本地状态机：`submitting`/`created`/`confirming`/`done`/`partial`/`failed` |
| `text_content` | TEXT | 是 | NULL | 文案（≤2000 字 / 4000 字节） |
| `attachments` | TEXT | 是 | NULL | 附件 JSON 数组（只含 `msgtype` + `media_id`/`title`/`url` + `created_at`，**不存文件内容/base64**） |
| `attachment_type` | VARCHAR(16) | 是 | NULL | `image`/`video`/`link`/NULL；三选一约束的冗余快照 |
| `sender_userids` | TEXT | 否 | — | 执行成员 userid JSON（`visible_range.sender_list.user_list`） |
| `sender_department_ids` | TEXT | 是 | NULL | 官方支持的 `department_list` 快照（本期不入参，预留） |
| `visible_tag_list` | TEXT | 是 | NULL | 可见客户标签 id JSON（`external_contact_list.tag_list`），仅 type=1 企业标签 |
| `visible_type` | SMALLINT | 是 | NULL | 企微对账回填：0 部分可见 / 1 公开 |
| `create_type` | SMALLINT | 是 | NULL | 企微对账回填：0 企业 / 1 个人 |
| `wecom_create_time` | DATETIME | 是 | NULL | 企微对账回填的 `create_time`（unix 秒 → datetime，复用 `_ts_to_dt`） |
| `invalid_sender_list` | TEXT | 是 | NULL | `result.invalid_sender_list` JSON 快照（前端详情展示警示） |
| `invalid_external_contact_list` | TEXT | 是 | NULL | `result.invalid_external_contact_list` JSON 快照 |
| `fail_errcode` / `fail_errmsg` | INT / VARCHAR(512) | 是 | NULL | 失败企微 errcode / 脱敏 errmsg |
| `sender_count` | INT | 否 | 0 | 执行成员数（列表冗余，免每次解析 JSON） |
| `creator_userid` | VARCHAR(64) | 是 | NULL | 创建人企微成员 userid（纯后台账号 NULL） |
| `creator` | VARCHAR(64) | 否 | `admin` | **创建人后台账号名**（`visible_task_creators` 行级过滤唯一依据） |
| `last_receipt_time` / `last_poll_time` | DATETIME | 是 | NULL | 最近回执/轮询时间 |
| `poll_count` | INT | 否 | 0 | 累计轮询次数 |
| + 审计 6 字段 | — | — | — | 同 `models.py` 既有 |

**索引/唯一键**：`uk_moment_id` UNIQUE(`moment_id`)、`uk_moment_jobid` UNIQUE(`jobid`)（多个 NULL 不冲突，SQLite/MySQL 一致）、`idx_moment_status`(`status`)、`idx_moment_create_time`(`create_time`)、`idx_moment_creator`(`creator`)、`idx_moment_job_status`(`job_status`)。

### 3.2 `wecom_moment_receipt`（成员级回执表）

| 字段 | 类型 | 可空 | 说明 |
|---|---|---|---|
| `id` | BIGINT UNSIGNED PK AI | 否 | 主键 |
| `moment_task_id` | BIGINT UNSIGNED | 否 | 关联 `wecom_moment_task.id` |
| `moment_id` | VARCHAR(128) | 是 | 企微朋友圈 id（冗余，便于排查） |
| `member_userid` | VARCHAR(64) | 否 | 执行成员（来自 `task_list[].userid`） |
| `publish_status` | SMALLINT 默认 0 | 否 | **官方原始码 0 未发表 / 1 已发表**（不用群发 0-4 五态） |
| `sync_time` | DATETIME | 是 | 回执同步时间 |
| + 审计 6 字段 | — | — | — |

**索引/唯一键**：`uk_moment_task_member` UNIQUE(`moment_task_id`,`member_userid`)；`idx_mr_task_id`/`idx_mr_publish_status`/`idx_mr_member_userid`。

### 3.3 `wecom_moment_send_detail`（送达客户明细表，🆕 本设计新增）

| 字段 | 类型 | 可空 | 说明 |
|---|---|---|---|
| `id` | BIGINT UNSIGNED PK AI | 否 | 主键 |
| `moment_task_id` | BIGINT UNSIGNED | 否 | 关联任务 id |
| `moment_id` | VARCHAR(128) | 是 | 企微朋友圈 id（冗余） |
| `member_userid` | VARCHAR(64) | 否 | **由 `get_moment_send_result` 的 `userid` 请求参数补上**（官方 `customer_list` 元素无此字段） |
| `external_userid` | VARCHAR(64) | 是 | 送达客户（官方字段名 `external_userid`，注意官方示例有尾随空格 → 落库前 `.strip()`） |
| `target_key` | VARCHAR(64) | 否 | 非空目标键 = `external_userid`（规避 SQLite NULL 唯一性陷阱，同 `wecom_msg_send_detail`） |
| `sync_time` | DATETIME | 是 | 同步时间 |
| + 审计 6 字段 | — | — | — |

**索引/唯一键**：`uk_moment_detail_target` UNIQUE(`moment_task_id`,`member_userid`,`target_key`)；`idx_msd_task_id`/`idx_msd_member_userid`/`idx_msd_task_member`。

> **容量提示**：`get_moment_send_result` 单页可达 5000，「执行成员数 × 送达客户数」可能十万级。用 `db.add_all` 分批（每 500 行 `flush`），`MAX_SEND_RESULT_PAGES=50`/`MAX_MEMBERS_PER_REFRESH=200` 兜底（同 `msg_receipt.py`），避免单事务过大。

### 3.4 迁移设计（`0004_moment.py`）

- `revision="0004"`，`down_revision="0003"`（依赖 0003 的 `system_role` 表；权限点回填在启动期 bootstrap，迁移不写数据）。
- 只跑 MySQL：`op.create_table(...)` × 3，`sa.BigInteger()` 主键 + AI，`sa.Text()` JSON 列，`server_default=sa.text('CURRENT_TIMESTAMP')`，`sa.UniqueConstraint` / `sa.Index` 具名，`comment=` 表注释；**不设外键**。
- `downgrade()`：`op.drop_table('wecom_moment_send_detail')` → `'wecom_moment_receipt'` → `'wecom_moment_task'`（逆序）。
- **SQLite 侧无需任何改动**：`db.py:init_tables()` 的 `Base.metadata.create_all(bind=engine)` 自动建新表及索引；`_ensure_added_columns()`/`_ensure_added_indexes()` 不需新增条目（本设计不改任何既有表结构）。这显著降低与并行工作线的冲突面。
- QA 测试库（MySQL）需把迁移链升到 `0004`：由 `tests/_qa_db_hook.py:reset_mysql_qa_if_needed()` 重建 schema 时自动包含（**不改该钩子文件**，它按 `migrations/versions` 全量执行）。

### 3.5 数据结构与接口类图（Mermaid）

```mermaid
classDiagram
    class WeComMomentTask {
        +int id
        +str task_name
        +str jobid
        +str moment_id
        +str status
        +str text_content
        +str attachments
        +str sender_userids
        +str visible_tag_list
        +str creator
        +int poll_count
    }
    class WeComMomentReceipt {
        +int moment_task_id
        +str member_userid
        +int publish_status
    }
    class WeComMomentSendDetail {
        +int moment_task_id
        +str member_userid
        +str external_userid
        +str target_key
    }
    class MomentContracts {
        <<module>>
        +KEY_MOMENT_LIST
        +KEY_TASK_LIST
        +KEY_CUSTOMER_LIST
        +GOLDEN_MOMENT_LIST
        +assert_recognizable(data, key, api)
        +compute_status(total, published, current)
    }
    class MomentClient {
        <<ExternalContactClient>>
        +add_moment_task(body) dict
        +get_moment_task_result(jobid) dict
        +get_moment_list(start, end, cursor) dict
        +get_moment_task(moment_id, cursor) dict
        +get_moment_send_result(moment_id, userid, cursor) dict
        +upload_attachment(media_type, filename, content) dict
    }
    class MomentReceiptService {
        <<app/sync/moment_receipt.py>>
        +build_moment_client(db)
        +resolve_moment_job(db, client, task)
        +refresh_moment_task(db, client, task)
        +sync_moment_list(db, client, start, end)
    }
    class MomentPoller {
        <<app/sync/moment_poller.py>>
        +start()
        +run_once() int
        +is_due(task, now) bool
    }
    class MomentRouter {
        <<app/routers/moments.py>>
        +POST /upload
        +POST /create
        +GET /list
        +GET /id/detail
        +GET /id/send-result
        +POST /id/refresh
        +POST /sync-list
    }
    class MomentPermBootstrap {
        <<app/moment_perm_bootstrap.py>>
        +ensure_moment_perms()
    }

    ExternalContactClient <|-- MomentClient : 继承
    WeComMomentTask "1" --> "0..*" WeComMomentReceipt : moment_task_id
    WeComMomentTask "1" --> "0..*" WeComMomentSendDetail : moment_task_id
    MomentClient ..> MomentContracts : 字段名/守卫
    MomentReceiptService ..> MomentClient : 调用
    MomentReceiptService ..> WeComMomentTask : 读写
    MomentReceiptService ..> WeComMomentReceipt : upsert
    MomentReceiptService ..> WeComMomentSendDetail : upsert
    MomentPoller ..> MomentReceiptService : resolve/refresh
    MomentRouter ..> MomentReceiptService : refresh/sync
    MomentRouter ..> WeComMomentTask : CRUD
    MomentPermBootstrap ..> MomentContracts : 权限点常量
    MomentContracts <.. tests/test_moment_contract.py : 金标准夹具
```

---

## 4. API 端点清单

统一前缀 `/api/v1/wecom/moments`，`router = APIRouter(prefix=..., tags=["触达运营·朋友圈"])`。响应直接返回 pydantic 模型（沿用现有路由风格，**不包 `{code,data,message}`**）；错误用 `HTTPException(detail=...)`。所有端点经 `Depends(require_perm(...))` 鉴权，行级可见域见 §1.7。

| # | 方法 · 路径 | 权限点 | 请求 | 成功响应 | 说明 |
|---|---|---|---|---|---|
| E1 | `POST /api/v1/wecom/moments/upload` | `wecom:moment:create` | `MomentUploadRequest{media_type: Literal["image","video"], filename, content_type, content_base64}` | `201 MomentUploadResponse{media_id, media_type, created_at, expires_hint}` | 走 §1.5 方案 A；校验 5B~10MB/扩展名/base64；调 `media/upload_attachment(attachment_type=1)`；返回前守卫 `media_id` 非空；审计 `moment_media_upload`；**不计入创建端点 P95** |
| E2 | `POST /api/v1/wecom/moments` | `wecom:moment:create` | `MomentTaskCreateRequest`（§4.1） | `201 MomentTaskCreateResponse` | 只发一次 `add_moment_task` 出站，落库 `submitting`；**不等待 jobid 结果**；返回 `jobid` +「已提交，正在等待企微创建结果」；失败也落库 `failed` + errcode/errmsg 可查；审计 `moment_task_create` |
| E3 | `GET /api/v1/wecom/moments` | `wecom:moment:read` | query `page,page_size,keyword,status,create_time_start,create_time_end` | `200 MomentTaskListResponse{total,page,page_size,items[]}` | P-01；本地表为主数据源，字段含任务名/文案摘要/执行成员数/可见范围/状态/创建时间/创建人；行级按 `visible_task_creators` |
| E4 | `GET /api/v1/wecom/moments/{id}` | `wecom:moment:read` | — | `200 MomentTaskDetail` | P-03；配置 + `MomentTaskStats` 三要素（已发表成员数/送达客户数/未发表成员数）+ 成员状态表 + `invalid_*` 警示；404 防探测 |
| E5 | `GET /api/v1/wecom/moments/{id}/send-result` | `wecom:moment:read` | query `page,page_size,member_userid` | `200 MomentSendResultListResponse` | 送达明细分页，客户名经 `WeComCustomer` 批量解析（防 N+1，同 `msg_tasks.py:566-589`） |
| E6 | `POST /api/v1/wecom/moments/{id}/refresh` | `wecom:moment:read` | — | `200 MomentRefreshResponse{id,status,message}` | 手动刷新：`submitting` → 阶段 A，`created/confirming` → 阶段 B；复用 `moment_receipt.py` 同一函数；审计 `moment_receipt_refresh` |
| E7 | `POST /api/v1/wecom/moments/sync-list` | `wecom:moment:create` | 可选 `{start_time,end_time}`（缺省近 30 天） | `200 MomentSyncListResponse{fetched,matched,missing,suspicious_empty,message}` | `get_moment_list` 对账：验证 `moment_id`、回填 `wecom_create_time`/`create_type`/`visible_type`/附件 media_id、发现企微侧新增删除；**结构守卫 + 空结果告警（D3）**；审计 `moment_list_sync`；同时由 poller 定时触发（默认 30 分钟） |

> ⚠️ **路由顺序**：`POST /sync-list` 必须声明在 `POST /{id}/refresh` 等动态路径之前或用不同前缀，避免 FastAPI 把 `sync-list` 当 `{id}` 解析（工程师实现时注意，与 `msg_tasks.py` 静态路径优先一致）。

### 4.1 核心请求 Schema（追加到 `app/schemas.py`）

```python
MOMENT_TEXT_CHAR_LIMIT = 2000      # 官方：2000 字 / 4000 字节
MOMENT_TEXT_BYTE_LIMIT = 4000
MOMENT_IMAGE_LIMIT = 9
MOMENT_VIDEO_LIMIT = 1
MOMENT_LINK_LIMIT = 1
MOMENT_SENDER_LIMIT = 100          # 本地保守上限（官方 10 万）
MOMENT_TAG_LIMIT = 100             # 本地保守上限
MOMENT_UPLOAD_MAX_BYTES = 10 * 1024 * 1024

class MomentAttachment(BaseModel):
    model_config = ConfigDict(extra="forbid")   # 朋友圈附件结构严格，禁止透传未知字段
    msgtype: Literal["image", "video", "link"]
    media_id: str = Field(..., min_length=1, max_length=128)
    title: Optional[str] = Field(default=None, max_length=64)   # 仅 link
    url: Optional[str] = Field(default=None, max_length=1024)   # 仅 link
    created_at: Optional[int] = None                            # 上传返回，用于 3 天过期校验

class MomentTaskCreateRequest(BaseModel):
    task_name: str = Field(..., min_length=1, max_length=64)
    text: Optional[str] = Field(default=None)
    attachments: List[MomentAttachment] = Field(default_factory=list)
    sender_userids: List[str] = Field(..., min_length=1, max_length=MOMENT_SENDER_LIMIT)
    visible_tag_list: List[str] = Field(default_factory=list, max_length=MOMENT_TAG_LIMIT)

    # model_validator(mode="after") 服务端双保险：
    #  ① text 与 attachments 不可同时为空；text ≤2000 字且 ≤4000 字节
    #  ② 全部附件 msgtype 必须相同（官方三选一，混用报 invalid attachments msgtype）
    #  ③ image ≤9 / video ==1 / link ==1；link 必须带 title+url+media_id
    #  ④ 每个附件 media_id 非空；created_at 超过 3 天 → 422「素材已过期，请重新上传」
    #  ⑤ sender_userids / visible_tag_list 去重去空
    #  ⑥ 传了 visible_tag_list 即「部分可见」，否则「公开」——与官方 visible_range 四种组合对齐
```

### 4.2 错误码表

| HTTP | 触发 | detail 口径 |
|---|---|---|
| 400 | 未配置企微接入凭证 / 解密失败；素材文件非法（大小/类型/base64）；`jobid` 已超 24h；对账时间跨度 >30 天 | 明确可操作文案，沿用 `role_perm_design` §7.5 错误文案组织规范 |
| 403 | 无 `wecom:moment:create`/`wecom:moment:read`（`require_perm` 统一「无操作权限，请联系管理员」）；创建时 `sender_userids` 存在不可见成员（不泄露可见域细节） | 与 `msg_tasks.py` 一致 |
| 404 | 任务不存在 / 不可见 | 常量 `MOMENT_TASK_NOT_FOUND_MSG="朋友圈任务不存在"`，逐字节一致防探测 |
| 409 | 并发创建（本地 `asyncio.Lock` 忙）/ 企微 45009/45033 频控 | 复用群发 409 结构风格，前端提示「企微限制 10 条/分钟且不允许并发创建，请稍后重试」 |
| 422 | pydantic 校验失败（附件类型混用/数量超限/文案超限/media_id 缺失/素材过期） | FastAPI 默认；**`main.py` 已全局剔除 `errors[].input/ctx`，不会回显 base64 明文**（选方案 A 的额外安全收益） |
| 502 | 企微出站失败（`WeComApiError`）或结构守卫 `SHAPE` | 脱敏 `errcode/errmsg`；`SHAPE` 一律显式报「企微朋友圈接口返回结构无法识别，已拒绝按空结果处理」，**绝不静默成功** |
| 503 | 后端依赖不可用（DB / 配置解密） | 简短提示，不回显堆栈 |

---

## 5. 调用流程 Mermaid 时序图（创建 → 回执 → 详情）

```mermaid
sequenceDiagram
    autonumber
    actor U as 运营(后台)
    participant FE as admin.js
    participant API as routers/moments.py
    participant SVC as sync/moment_receipt.py
    participant C as wecom_client/moment.py
    participant WX as 企微 API (mock)
    participant DB as MySQL/SQLite
    participant P as moment_poller.py

    Note over U,DB: ① 素材上传（P-02 前置，独立端点，不计入创建 P95）
    U->>FE: 选择图片/视频/链接封面文件
    FE->>FE: FileReader → base64
    FE->>API: POST /moments/upload {media_type, filename, content_base64}
    API->>API: 校验大小/类型/base64 + require_perm(moment:create)
    API->>C: upload_attachment(media_type, bytes, attachment_type=1)
    C->>WX: POST /cgi-bin/media/upload_attachment (multipart media)
    WX-->>C: {errcode:0, type, media_id, created_at}
    C->>C: assert_recognizable(media_id) 守卫 D2/D4
    C-->>API: media_id
    API->>DB: SystemAuthLog(moment_media_upload) 同事务
    API-->>FE: 201 {media_id, created_at}

    Note over U,DB: ② 创建任务（PRD §4.3 / §5.1 P95≤3s）
    U->>FE: 填任务名/文案/附件/执行成员/可见标签，看「谁执行·谁可见」预览
    FE->>FE: 前端三选一+数量+必填校验
    FE->>API: POST /moments {task_name, text, attachments, sender_userids, visible_tag_list}
    API->>API: require_perm(create) + schema 双保险 + 在职校验 + 可见域校验(H5)
    API->>C: add_moment_task(...) 【进程内串行锁 + RateLimiter】
    C->>WX: POST /cgi-bin/externalcontact/add_moment_task
    WX-->>C: {errcode:0, errmsg:"ok", jobid:"xxxx"}  ← 不是 moment_id！
    C->>C: 守卫 jobid 非空
    C-->>API: jobid
    API->>DB: INSERT wecom_moment_task(status=submitting, jobid, 快照...) + SystemAuthLog(moment_task_create)
    API-->>FE: 201 {id, jobid, status:"submitting", message:"已提交，等待企微创建结果"}
    FE-->>U: 列表出现「提交中」任务（不直接外发，等成员企微终端确认）

    Note over P,WX: ③ 阶段 A：异步创建结果轮询（官方 get_moment_task_result）
    loop 每 30s 起 → 指数拉长至 1h，24h 窗口
        P->>DB: 查 status=submitting 且 due 的任务
        P->>C: get_moment_task_result(jobid)
        C->>WX: GET /cgi-bin/externalcontact/get_moment_task_result?jobid=
        WX-->>C: {status:1|2, type:"add_moment_task", result:null}
        C-->>P: 未完成
        P->>DB: 仅更新 last_poll_time / poll_count
    end
    WX-->>C: {status:3, result:{errcode:0, moment_id:"momxxx", invalid_sender_list:{...}, invalid_external_contact_list:{...}}}
    C->>C: 守卫 result / result.moment_id 非空（D2/D4）
    C-->>P: moment_id
    P->>DB: UPDATE status=created, moment_id, job_status=3, invalid_* 快照
    Note over WX: 成员在企业微信客户端确认发表（本地不直发，H8）

    Note over P,DB: ④ 阶段 B：回执与触达统计（P-03）
    loop 每 30s 起 → 指数拉长，24h 窗口，created/confirming 才 due
        P->>C: get_moment_task(moment_id, cursor)
        C->>WX: POST /cgi-bin/externalcontact/get_moment_task
        WX-->>C: {task_list:[{userid, publish_status}], next_cursor}
        C->>C: 守卫 task_list 键（D2）
        C-->>P: 成员执行状态（cursor 分页）
        P->>DB: upsert wecom_moment_receipt（唯一键 task_id+member_userid）
        loop 对 publish_status==1 的成员
            P->>C: get_moment_send_result(moment_id, userid, cursor)
            C->>WX: POST /cgi-bin/externalcontact/get_moment_send_result
            WX-->>C: {customer_list:[{external_userid}], next_cursor}
            C->>C: 守卫 customer_list 键（D2）+ external_userid.strip()
            C-->>P: 送达客户明细（limit≤5000 分页）
            P->>DB: upsert wecom_moment_send_detail（唯一键 task_id+member+target_key）
        end
        P->>P: compute_status(total, published, current) → confirming/done/partial
        P->>DB: UPDATE status, last_receipt_time, last_poll_time, poll_count
    end

    Note over U,DB: ⑤ 列表与详情（P-01 / P-03）
    U->>FE: 打开朋友圈页
    FE->>API: GET /moments?page=1&page_size=10
    API->>DB: visible_task_creators 行级过滤 + 分页（本地表为主数据源）
    DB-->>API: rows
    API-->>FE: {total, items:[任务名/文案摘要/执行成员数/可见范围/状态/创建时间/创建人]}
    U->>FE: 点「详情」
    FE->>API: GET /moments/{id} + GET /moments/{id}/send-result
    API->>DB: _load_task_or_404 + 聚合三要素 + 成员状态表 + 客户名解析
    API-->>FE: MomentTaskDetail{stats:{published_members, touched_customers, unpublished_members}, members[], ...}
    FE-->>U: 三张 stat-mini + minitbl + 送达明细分页（沿用原型 #m-momentdetail 语义）
    U->>FE: 点「刷新回执」
    FE->>API: POST /moments/{id}/refresh
    API->>SVC: resolve_moment_job 或 refresh_moment_task（复用阶段 A/B 同一函数）
    SVC->>DB: upsert + 状态推进 + SystemAuthLog(moment_receipt_refresh)
    API-->>FE: {id, status, message}

    Note over P,DB: ⑥ 列表对账（P-01 验收「get_moment_list 数据正确展示」）
    P->>C: get_moment_list(start_time, end_time, filter_type=0, cursor, limit=20)
    C->>WX: POST /cgi-bin/externalcontact/get_moment_list
    WX-->>C: {moment_list:[{moment_id, create_time, create_type, visible_type, text, image, video, link}], next_cursor}
    C->>C: 守卫 moment_list 键（D2）
    C-->>P: 企微侧发表记录
    P->>DB: 按 moment_id 对账回填；本地有 submitting/created 但企微无 → suspicious_empty 告警（D3，不静默成功）
    P->>DB: SystemAuthLog(moment_list_sync)
```

---

## 6. 测试与环境（含 21:35 新增 QA 测试库口径）

### 6.1 环境事实（team-lead 21:15 / 21:35 补充，已核对 `服务器/服务器环境说明.md`「QA 测试库」小节）

1. **QA 测试库（用户确认可用）**：服务器 `172.29.107.83` 上的一次性 MySQL 测试库 `wecom_admin_qa_roleperm`（utf8mb4 / utf8mb4_unicode_ci），账号复用 `wecom_admin`，DSN 形如 `mysql+pymysql://wecom_admin:<pwd>@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4`（**凭据以 `服务器/服务器环境说明.md` 为准，本设计不复述明文密码**）。通过环境变量 **`SCRM_TEST_DATABASE_URL`** 注入；防呆口径「**库名含 `qa` 才允许清库**」；库可随时 drop 重建，不影响业务数据。测试钩子 `tests/_qa_db_hook.py:reset_mysql_qa_if_needed()` 会清空该库全部表并重建 schema（含 alembic 0001–0003；本设计新增后应自动包含 0004）。服务器上已有跑通先例：`tests/test_role_perm.py` 全量回归。
2. **本机另有 W10 时代本地 MySQL**：业务库 `scrm`、测试库 `scrm_qa`、账号 `scrm_app`（历史环境，非本轮首选）。
3. **21:15 本地实测**：角色权限工作线已把 `app/main.py` 修好，`import app.main` 不再缺路由；**但 import 时会尝试连 `172.29.107.80` MySQL 并超时**。因此：本地所有测试**必须默认走 SQLite**（沿用既有套件 `os.environ.setdefault("DATABASE_URL", "sqlite://")`）；**只有显式注入 `SCRM_TEST_DATABASE_URL` 时才连 MySQL QA 库**；测试脚本不要在模块顶层 `import app.main`（避免触发连接超时），需要 FastAPI app 的用例用 `TestClient(create_app())` 并确保 `DATABASE_URL` 已先 setdefault 为 SQLite。
4. **测试 KEK**：`D:/WorkBuddy/SCRM监控台/.kek_test`；跑测试需注入 `SCRM_KEK`（`os.environ.setdefault("SCRM_KEK", (PROJECT_DIR.parent / ".kek_test").read_text(...).strip())`，同 `tests/test_tag_contract.py:36`）。
5. **代理**：去掉 `HTTP_PROXY`/`HTTPS_PROXY`（Git Bash：`unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy`），避免 mock 请求被代理拦截。
6. **依赖**：`requirements.txt` 已含 `httpx==0.28.1`，素材上传 multipart 出站**无需新增依赖**（H3 再确认）。
7. **解释器**：`wecom-admin/.venv/Scripts/python.exe`。

### 6.2 测试运行矩阵

| 模式 | 注入 | 用途 | 覆盖 |
|---|---|---|---|
| **默认（必跑）** | `SCRM_KEK` + `DATABASE_URL="sqlite://"`（setdefault）+ unset proxy | 日常本地开发、CI | 全部单元/契约/流程用例；`create_all` 自动建 3 张新表，验证索引与唯一键 |
| **MySQL QA 库（可选，需用户当次确认）** | 追加 `SCRM_TEST_DATABASE_URL="mysql+pymysql://.../wecom_admin_qa_roleperm?charset=utf8mb4"` | 迁移链 `alembic upgrade head`（0001→0004）与 MySQL 方言回归 | 表结构/`BigInt` 主键/`Text` JSON/`CURRENT_TIMESTAMP`/唯一键在 MySQL 8.4 下的行为；复用 `tests/_qa_db_hook.py`，**不改该钩子文件** |
| **回归套件** | 同上 | 防并行改动回归 | `test_w7_msg.py`/`test_tag_contract.py`/`test_role_perm.py`/`test_w5_tags.py`/`test_w10_init.py`（后者既有 SQLite 事务问题，按已知事实记为 SKIP） |

### 6.3 测试强制约定

- **零真实企微出站（H1/D6）**：所有用例注入 `httpx.MockTransport` 桩；`build_moment_client(db)` 用 monkeypatch 替换为桩工厂；不得出现任何指向 `qyapi.weixin.qq.com` 的真实请求。
- **金标准夹具（D5）**：`GOLDEN_*` 逐字取自 §1.2.2 官方 JSON；**禁止按实现返回结构编写 mock**；必须包含反向断言。
- **清库防呆**：MySQL QA 模式必须先校验 DSN 库名含 `qa`（`_qa_db_hook` 既有口径），否则立即 `RuntimeError` 中止，绝不触碰业务库 `wecom_admin`/`scrm`。
- **只测不部署**：本轮所有测试在本地或 QA 库副本执行；**禁止上传服务器、禁止重启/停止 `wecom-admin` 服务**。若需在服务器上跑 MySQL QA 回归，按 `服务器环境说明.md` 的 `/tmp/...` 测试副本流程另案申请授权，本设计不含该动作。
- **并行线回归**：因 `app/main.py` 等文件在并行修改，回归若出现「import 超时 / 缺路由」，先确认是否为对方在途改动，按 `docs/fix_tag_contract_2026-11-25.md` §五做法记录为「基线既有问题」，不要据此判定本功能失败。

---

## 7. 有序任务列表（供工程师直接执行）

> **总规则**：① 严格遵守 H1–H8；② **每次编辑任何共享文件前先 Read 重读最新内容**；③ 每个任务结束跑一次 SQLite 默认模式自测；④ 任务数 **5 个（硬上限）**，按依赖顺序；⑤ T01 承担「基础设施」角色（本仓为增量改造、无新建项目配置文件，故基础设施 = 契约常量单一事实来源 + 数据层 + 迁移 + 权限点登记 + 客户端入口）。

### T01 · 契约与数据层基础设施 【P0】

- **依赖**：无
- **源文件**：`app/moment_contracts.py`🆕、`wecom_client/moment.py`🆕、`app/models.py`✏️、`migrations/versions/0004_moment.py`🆕、`app/rbac.py`✏️、`app/moment_perm_bootstrap.py`🆕
- **内容**：按 §1.2 官方契约写常量与 `GOLDEN_*` 夹具 + `assert_recognizable`；实现 `MomentClient` 全部方法（含 multipart 上传、串行锁、分页夹取、结构守卫）；追加 3 个 ORM 模型；写 0004 迁移（只增不改 0003）；`rbac.py` 三处登记 + 4 个角色 frozenset 追加；实现一次性幂等权限点回填。
- **验收**：`import app.moment_contracts` 无误；SQLite `create_all` 能建出 3 张表且索引/唯一键齐全；`MomentClient` 用 MockTransport 能正确解析全部官方 JSON；`GOLDEN_*` 与 §1.2.2 逐字一致；`rbac.ALL_PERMS` 含 2 个新权限点；`ensure_moment_perms()` 在 `system_role` 表不存在时只告警不抛错。
- **注意**：**本任务不改 `app/main.py`**（留到 T04 一次性编辑）。

### T02 · 后端服务与 API 【P0】

- **依赖**：T01
- **源文件**：`app/schemas.py`✏️、`app/routers/moments.py`🆕、`app/sync/moment_receipt.py`🆕、`app/sync/moment_poller.py`🆕
- **内容**：§4 全部 7 个端点 + §4.1 schema + §4.2 错误码；`refresh_moment_task`/`resolve_moment_job`/`sync_moment_list`/`build_moment_client`（复用 `msg_receipt.py` 的 `begin_nested` 幂等 upsert 与 `call_with_retry`）；poller 两阶段 due 判定；审计同事务。
- **验收**：创建端点只发 1 次企微出站、落 `submitting`、返回 `jobid`；`submitting` 经阶段 A 变 `created` 并写 `moment_id`；阶段 B 回执落库 + 三要素统计正确；`task_list=[]` 不推进 done（D3）；结构认不出返回 502 `SHAPE`；404 防探测逐字节一致；无权限 403。
- **注意**：`app/schemas.py` 只在文件末尾追加，**不改任何既有类**。

### T03 · 前端页面与交互 【P1】

- **依赖**：T02（仅接口契约，不强依赖实现完成，可与 T04 并行）
- **源文件**：`static/index.html`✏️、`static/js/admin.js`✏️、`static/css/admin.css`✏️
- **内容**：按原型字段语义 + 现有 `page-msglist` 视觉排版落地列表页/新建弹窗/详情弹窗；「谁执行、谁可见」预览；附件类型三选一 + 数量拦截 + 上传 + 3 天过期提示；回执三要素 + 成员状态表 + 送达明细分页 + 刷新按钮；`MODULES.msg.subs` 菜单项 + 权限显隐；**版本号 `20261125h → 20261125i`**（H4）。
- **验收**：视觉与群发页一致（复用现有 class，无新增风格体系）；无 `wecom:moment:create` 时「新建朋友圈」按钮隐藏/禁用；`esc()` 覆盖所有后端返回字符串；附件 >9 / 混用类型 / 缺 media_id 前端拦截；版本号已升级。
- **注意**：`index.html`/`admin.js` 是对方在改的共享文件，编辑前重读；只做插入，不改既有函数体。

### T04 · 集成挂载与金标准自测 【P0】

- **依赖**：T02、T03
- **源文件**：`app/main.py`✏️、`tests/test_moment_contract.py`🆕、`tests/test_moment_flow.py`🆕、`tests/test_moment_qa.py`🆕
- **内容**：`main.py` **一次性重读后**集中插入 4 处（import ×2~3、`ensure_moment_perms()` 一行、`include_router(moments.router)` 一行、lifespan `start/stop` 两行）；三个测试文件按 §6.3 写金标准/流程/主入口。
- **验收**：`import app.main` 在 SQLite 默认模式下不再连 `172.29.107.80`（21:15 已修好，回归确认）；`create_app()` 建表 + 权限点回填 + 路由注册；`TestClient` 端到端跑通 P-01/P-02/P-03（全 mock）；`test_moment_qa.py` 输出 `PASS n / FAIL 0`；**零真实企微出站**。
- **注意**：T01 已完成 `moment_perm_bootstrap` 但直到本任务才挂到启动链，属预期。

### T05 · 回归、环境验证与发布收尾 【P1】

- **依赖**：T04
- **源文件**：`tests/test_moment_regression.py`🆕、`README.md`✏️、`docs/moment_release_checklist_2026-11-25.md`🆕
- **内容**：SQLite 默认模式 + `SCRM_TEST_DATABASE_URL` MySQL QA 库两种模式各跑一遍回归（含 `alembic upgrade head` 到 0004 校验、清库防呆校验）；跑既有 `test_w7_msg.py`/`test_tag_contract.py`/`test_role_perm.py`/`test_w5_tags.py`；README 补朋友圈章节；输出发布检查清单。
- **验收**：两种模式报告均 `FAIL 0`（已知基线问题如实记 SKIP）；0004 在 MySQL 8.4 下建表成功且 `downgrade` 可逆；权限点回填在存量库场景下只执行一次（第二次启动不重新授权，验证 R-02「以库内为准」）；README 与检查清单齐备。
- **注意**：**本任务不做任何部署动作**（H1）；检查清单只描述「将来发布时该做什么」。

### 7.1 任务依赖图（Mermaid）

```mermaid
graph TD
    T01["T01 契约与数据层基础设施<br/>contracts / client / models / 0004 / rbac / bootstrap"]
    T02["T02 后端服务与 API<br/>schemas / router / receipt / poller"]
    T03["T03 前端页面与交互<br/>index.html / admin.js / admin.css"]
    T04["T04 集成挂载与金标准自测<br/>main.py / 3 个测试"]
    T05["T05 回归·环境验证·发布收尾<br/>regression / README / checklist"]

    T01 --> T02
    T02 --> T03
    T02 --> T04
    T03 --> T04
    T04 --> T05
    T01 -. "仅共享文件读取，可并行" .-> T03

    style T01 fill:#e8f0fe,stroke:#4285f4
    style T02 fill:#e8f0fe,stroke:#4285f4
    style T03 fill:#fef7e0,stroke:#f9ab00
    style T04 fill:#e6f4ea,stroke:#34a853
    style T05 fill:#f1f3f4,stroke:#9aa0a6
```

### 7.2 依赖包清单

**不新增任何第三方依赖，`requirements.txt` 保持不变**（现状实测）：

```
fastapi==0.115.6          # 路由 / Depends / HTTPException
uvicorn[standard]==0.34.0 # 运行（本轮不启动服务）
SQLAlchemy==2.0.36        # ORM / Alembic
httpx==0.28.1             # 企微出站（含 multipart files=）+ MockTransport 测试桩
cryptography==44.0.0      # 凭证解密
pydantic==2.10.4          # 请求/响应 Schema
PyMySQL==1.1.1            # MySQL QA 库连接
APScheduler==3.11.0       # 既有定时调度（本轮 poller 用 asyncio，不新增 Job）
alembic==1.14.0           # 0004 迁移
```

> ⚠️ **明确不使用 `python-multipart`**（未安装）：素材上传走 §1.5 方案 A（base64 JSON）。

### 7.3 跨文件共享约定

| 主题 | 约定 |
|---|---|
| 命名 | 后端 `moment_*` 前缀；客户端方法名 = 官方接口名；前端 `MOMENT_API`、`loadMoments`、`renderMomentRows`、`openMomentModal`、`buildMomentCreatePayload`、`submitMomentCreate`、`openMomentDetail`、`renderMomentDetail`、`loadMomentSendResult`、`refreshMomentReceipt`、`syncMomentList`、`canCreateMoment`、`MOMENT_STATUS_TAG` |
| 常量单一来源 | 所有字段名、限制、状态枚举、`GOLDEN_*` 只在 `app/moment_contracts.py` 定义；`wecom_client/moment.py`、`app/sync/moment_receipt.py`、`tests/test_moment_contract.py` 一律 import，**禁止字符串字面量解析字段名** |
| 权限点 | `wecom:moment:create`（创建/上传/取消/对账写）、`wecom:moment:read`（列表/详情/送达明细/手动刷新）；PRD §2.2：create 四角色、read 五角色含 viewer、wecom_member 均无。**登记四处**：`rbac.py` 常量 + `ALL_PERMS` + `PERM_GROUPS` + `ROLE_PERMS` 四角色；**存量库**由 `moment_perm_bootstrap` 一次性只增补齐 |
| 审计 action | `moment_task_create` / `moment_media_upload` / `moment_receipt_refresh` / `moment_list_sync` / `moment_perm_bootstrap`；统一 `SystemAuthLog(username, action, status, remark)`，remark ≤255 字符，同事务提交 |
| 响应格式 | 直接返回 pydantic 模型（与现有路由一致，**不包 `{code,data,message}`**）；错误 `HTTPException(detail=...)`；422 已由 `main.py` 全局剔除 `input/ctx`，不回显 base64 |
| 时间 | 本地字段 `datetime.now()`；企微 unix 秒 → `_ts_to_dt()`（复用 `msg_receipt.py:65` 同构实现）；`media_id` 的 `created_at` 用 `int` 存 |
| JSON 列 | `Text` + `json.dumps(ensure_ascii=False)` / `json.loads`（同群发），不用原生 JSON 类型；损坏数据 → 空列表（同 `msg_tasks._parse_json_list`） |
| 错误文案 | 沿用 `role_perm_design` §7.5「错误文案组织规范」；`SHAPE` 一律显式报「企微朋友圈接口返回结构无法识别，已拒绝按空结果处理」 |
| 幂等 | 所有 upsert 用 `begin_nested` + `IntegrityError` 兜底（同 `msg_receipt.py:128-258`）；唯一键见 §3 |
| 前端版本 | `admin.js?v=20261125i`（H4）；若 `admin.css` 有改动则 `20261124e` |

---

## 8. 待明确事项（PRD 与真实接口差异 + 需用户拍板口径）

> 标注「**默认**」的为本设计已采用的实现口径；若产品/用户不异议则按默认执行，不需阻塞开发。

| # | 待明确项 | 差异/影响 | 建议与默认口径 |
|---|---|---|---|
| 1 | **创建是异步的**：`add_moment_task` 返回 `jobid`，须轮询 `get_moment_task_result` 才拿到 `moment_id`；PRD §4.3 与原型都无「提交中」状态 | 列表需新增 `submitting` 状态与「正在等待企微创建结果」提示；24h 超时需显式失败 | **默认：新增 `submitting` 状态**，列表徽标「提交中」，详情页提示。请产品确认文案 |
| 2 | **P-01 验收「get_moment_list 数据正确展示」无法按字面实现**：该接口不返回任务名/执行成员数/状态/可见范围明细，企业发表还不返回 `creator` | 列表页这些字段只能来自本地 `wecom_moment_task`；`get_moment_list` 仅用于**对账与补齐** | **默认：本地表为主数据源 + 定时/手动对账**（E7 `/sync-list`），验收标准改为「本地任务列表字段正确 + 与企微 `moment_list` 按 `moment_id` 对账一致，差异显式告警」。**需产品确认验收口径** |
| 3 | 接口清单 §五写「单条 ≤1000 人次」，官方 95094/93443/官方社区**均无此限制**（只有 10 条/分钟、每月 10 万次、`user_list` ≤10 万、并发 ≤1） | 若实现硬限制会误拦截合法任务 | **默认：不实现该硬限制**，创建页仅软提示「单次触达人次较多可能被企微拒绝」。请产品确认是否删除清单该行 |
| 4 | 权限点数量：功能模块设计 §4.3 建议 3 个 `wecom:moment:create` / `view` / `receipt`；现有 `rbac.py` 群发是 2 个 `wecom:msg:create` / `wecom:msg:read` | 命名与数量不一致会让角色矩阵多出无对应实现权限点 | **默认：2 个 `wecom:moment:create` / `wecom:moment:read`**（create 四角色、read 五角色含 viewer、wecom_member 均无，与 PRD §2.2 一致）。**需产品确认是否坚持 3 个**（若坚持，把 `read` 拆成 `view`+`receipt`，`ALL_PERMS`/`PERM_GROUPS`/bootstrap 同步调整） |
| 5 | 原型 `#m-newmoment` 无「任务名」输入框（`confirmMoment()` 用文案前 14 字 `slice(0,14)`），但 PRD P-01 要求列表展示任务名 | 无输入框则任务名只能自动截取，可读性差 | **默认：新增「任务名」输入框（≤64 字，必填）**；留空兜底自动取文案前 20 字。请产品确认 |
| 6 | 数据库设计 §2.11 只有 2 张表（任务 + 混合回执），本设计拆 3 张（新增 `wecom_moment_send_detail`） | 影响迁移与统计 SQL | **默认：3 张表**，与群发三表完全对称，便于幂等 upsert 与三要素聚合。请 DBA 确认 |
| 7 | `get_moment_customer_list`（发表时选择的可见范围）本期是否落库 | PRD P-03 只要求「送达客户数/明细」；多一个接口会增加频控开销 | **默认：不调用**，客户端预留方法、不落表。请产品确认是否需要「应可见 vs 实际送达」对比（若需要，追加 `wecom_moment_visible_detail` 表，超出本轮范围） |
| 8 | `get_moment_comments` 互动数据本期是否做 | PRD §3.4 无互动验收条款 | **默认：本期不做，留 P2**（原型 `#m-momentdetail` 也无点赞/评论展示） |
| 9 | 素材上传通道：方案 A（base64 JSON）vs 方案 B（原始二进制 body） | 影响前端 `api()` 封装与请求体大小 | **默认：方案 A**（H3 不新增依赖、纯 JSON、`main.py` 已剔除 422 回显）。请工程确认 |
| 10 | `media_id` 3 天有效，创建任务时素材可能过期 | 企微会拒绝过期 media_id，用户无感知 | **默认：本地记 `created_at`，创建页前端拦截 + 后端 422 双保险**，提示「素材已过期，请重新上传」。请产品确认提示文案 |
| 11 | 数据可见域是否还需「按执行成员」放行 viewer | PRD §2.2 viewer 只读；群发现状是按创建人 | **默认：否**，完全沿用 `visible_task_creators`（按创建人）。请产品确认 |
| 12 | 朋友圈任务是否需要「取消」 | 企微 **API 无删除/撤回接口**（web 管理端有但 API 无）；群发的「取消」是纯本地语义 | **默认：本期不提供取消**（避免出现「本地已取消、企微仍在派发」的误导）。请产品确认；若坚持，须明确「仅本地标记、不影响企微」的强提示 |
| 13 | `visible_range.sender_list.department_list`（官方支持、PRD 漏写）本期是否开放 | 影响创建页执行成员选择器形态 | **默认：本期只支持 `user_list`**，字段 `sender_department_ids` 预留但不入参。请产品确认 |
| 14 | 列表对账 `filter_type` 取值与频率 | 0企业/1个人/2所有；对账过频会消耗频控 | **默认：`filter_type=0`（只看企业发表）、近 30 天窗口、进入列表页触发一次 + 定时每 30 分钟一次**，`limit=20` 分页。请产品/运维确认频率 |
| 15 | 并发 ≤1 的串行锁范围 | 官方明确并发不能超过 1；多 worker 部署时进程内锁失效 | **默认：进程内 `asyncio.Lock`**（本期单进程 UAT 形态）；若将来多 worker，须换分布式锁（Redis/DB 行锁），列为技术债 |
| 16 | 「谁执行、谁可见」预览的口径 | 官方四种组合语义复杂（只 sender / 只 tag / 两者 / 都不指定） | **默认：按官方四种组合渲染**：只 sender → 「执行者的全部客户」；只 tag → 「指定标签客户，由企微推给跟进人」；两者 → 「指定执行者 × 指定标签客户」；都不指定 → 「应用可见范围全部成员及其客户」（本期强制至少选 sender，故不出现第 4 种）。请产品确认预览文案 |

---

## 9. 风险与回滚方案

### 9.1 风险清单

| # | 风险 | 概率 | 影响 | 缓解措施 |
|---|---|---|---|---|
| R1 | **接口契约再次错配**（本次事故同类） | 高 | 列表/回执恒为空且测试全绿 | §1.3 全套防呆：契约常量单一来源、结构守卫、`SHAPE` 显式失败、金标准夹具取自官方原文并含反向断言、mock 与实现不同源 |
| R2 | **并行工作线冲突**：`rbac.py`/`main.py`/`models.py`/`schemas.py`/`index.html`/`admin.js` 同时在改 | 高 | 覆盖对方改动 / 应用起不来 | H2：尽量新增文件、共享文件最小追加、**每次编辑前重读**、`app/main.py` 全部改动集中到 T04 一次编辑、不整文件重写 |
| R3 | `asyncio.Lock` 单进程局限 | 中 | 多 worker 下并发创建触发 45033 | 本期单进程；文档明确技术债；45009/45033 归 `rate_limit` 由 `call_with_retry` 退避 |
| R4 | `media_id` 3 天过期 | 中 | 创建任务被企微拒绝 | 前端拦截 + 后端 422 双保险（§8 #10） |
| R5 | `get_moment_send_result` 数据量大（单页 5000 × 成员数） | 中 | 单事务过大、轮询拖慢 | 分页上限 `MAX_SEND_RESULT_PAGES=50`、`MAX_MEMBERS_PER_REFRESH=200`、每 500 行 `flush`；单成员失败不阻塞整体 |
| R6 | `get_moment_list` 30 天窗口 + 限 20/页 + 不返回已删除记录 | 中 | 「本地有、企微查不到」误判 | 只回填不删除本地；命中则标 `suspicious_empty` 告警而非置 done（D3）；不把企微列表当唯一事实来源 |
| R7 | 权限点存量库不自动生效 | 高 | 除 admin 外所有角色看不到菜单 / 403 | `moment_perm_bootstrap` 一次性只增回填 + 幂等标记 + `invalidate_rbac_cache()`；T05 验证「存量库场景只执行一次」 |
| R8 | QA 测试库误清业务库 | 低 | 生产数据丢失 | `_qa_db_hook` 既有「库名含 `qa` 才允许清库」防呆；本设计不改钩子；DSN 凭据只引用环境说明文档、不复述明文 |
| R9 | 本地 `import app.main` 连 `172.29.107.80` 超时 | 高（21:15 已实测） | 测试卡住 | 默认 SQLite（`setdefault`）、仅显式注入 `SCRM_TEST_DATABASE_URL` 才连 MySQL；测试脚本不在模块顶层 import main |
| R10 | base64 上传体过大（10MB → 13.3MB） | 低 | 内存/网关限制 | `MOMENT_UPLOAD_MAX_BYTES=10MB` + base64 长度上限；若网关限制则切方案 B |

### 9.2 回滚方案

| 场景 | 回滚动作 | 数据影响 |
|---|---|---|
| **仅代码回滚（未执行 0004）** | 撤回本轮新增文件 + 还原 7 个共享文件的追加段（`git diff` 逐段 revert，**不整文件 checkout**，避免抹掉并行工作线改动）；`index.html` 版本号回 `20261125h` | 无 schema 变更、无数据丢失；朋友圈菜单/路由消失 |
| **已执行 0004（MySQL）** | `alembic downgrade 0003`（`0004.downgrade()` 逆序 drop 3 张表） | ⚠️ **会丢失全部朋友圈任务/回执/送达明细**。执行前必须 `mysqldump` 备份 3 张表；`system_role_perm` 中新增的 2 个权限点需按 `role_code+perm` 精确 `DELETE`（**不要整表清**），`system_auth_log` 的 `moment_perm_bootstrap` 标记行一并删除以便将来重跑 |
| **SQLite 本地** | 删除 `data/scrm.db` 中 3 张表（`DROP TABLE`）或整体重建本地库 | 本地测试数据，可丢弃 |
| **权限点回滚** | 精确删除 `(role_code, perm) IN (('wecom:moment:create'),('wecom:moment:read'))` 的 `system_role_perm` 行；调 `role_service.invalidate_rbac_cache()` | 不影响其他权限点；不清空整表 |
| **前端回滚** | 移除 `page-momentlist` section、两个 modal、`admin.js` 追加函数、`MODULES.msg.subs` 的朋友圈项；版本号回退 | 无数据影响 |
| **轮询器回滚** | `main.py` 移除 `moment_poller.start()/stop()` 与 `include_router`；后台协程随进程重启消失 | 无数据影响 |

> **发布前置（写入 `docs/moment_release_checklist_2026-11-25.md`，本轮不执行）**：① 备份业务库；② `alembic upgrade head` 到 0004；③ 验证 SQL：`SELECT COUNT(*) FROM system_role_perm WHERE perm LIKE 'wecom:moment:%'` 期望 ≥9 行（admin+ops_manager+store_leader+ops_specialist 各 2 + viewer 1）；④ 核对前端版本号 `20261125i`；⑤ 复核「禁止重启/停止服务、禁止真实企微写调用」；⑥ 灰度观察 24h 轮询窗口内 `submitting → created` 转化率与 `suspicious_empty` 告警数。
>
> ⚠️ **本轮（H1）不做任何部署动作**：不上传服务器、不重启服务、不执行生产 `alembic upgrade`、不调用真实企微写接口。

---

## 附录：交付物自检清单

| 交付项 | 章节 |
|---|---|
| 实现方案与关键技术决策（含接口契约核对结论 + 官方文档链接） | §1 / §1.2 |
| 完整文件清单（相对路径 + 改动点 + 新增/修改） | §2 |
| 数据表结构 + 迁移设计（字段、索引、唯一键） | §3 / §3.4 |
| API 端点清单（方法/路径/权限点/请求响应 schema/错误码） | §4 |
| 调用流程 Mermaid 时序图（创建 → 回执 → 详情） | §5（另含 §3.5 类图、§7.1 依赖图） |
| 有序任务列表（依赖关系、实现顺序） | §7 |
| 依赖包清单、跨文件共享约定（命名/常量/审计/权限点） | §7.2 / §7.3 |
| 待明确事项（PRD 与真实接口差异、需拍板口径） | §8 |
| 风险与回滚方案 | §9 |
| 测试与环境（QA 测试库 / SQLite 默认 / KEK / 代理 / 21:15 实测） | §6 |

**文档结束。**





