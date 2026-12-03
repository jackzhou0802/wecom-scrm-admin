# 修复说明：成员级失败隔离（离职成员 / 脏数据不中断同步）

- 日期：2026-11-25
- 现象：用户反馈「员工离职未及时更新，企微接口报错导致同步中断；应跳过该成员继续后续任务」
- 状态：**已上线**。2026-11-25 17:08 发布至服务器 `releases/20261125-1700` 并重启生效（用户当次授权），线上验证见「七、上线验证」

---

## 一、根因（线上实证，两层）

### 1.1 直接根因：企微响应夹带非法 UTF-8 字节（并非离职）

服务器只读诊断（任务表 / 分片 / 对象日志 / 字节级探针）：

| 证据 | 结论 |
| --- | --- |
| 库内 3781 名成员全部 `status=1`，**没有任何离职成员** | 用户归因的「离职」是假设，不是本次故障的成因 |
| 初始化任务 #1、#2 的失败分片完全相同：#1 / #20 / #21，`error_msg=企微响应非 JSON` | 确定性失败，与成员无关 |
| 增量任务 #66 / #69 整体 `failed`，同一错误 | 同上 |
| 探针取回原始字节：某客户 `avatar` 字段含 GBK 残字节 `b'\xb8'` | `resp.json()` 抛 `UnicodeDecodeError` |

调用链：`httpx.Response.json()` 严格按 UTF-8 解码 → 遇到残字节抛异常 → 防腐层统一包装成
`WeComApiError(None, "企微响应非 JSON", "network_error")` → 该错误**不可重试** → 整页 / 整批 / 整片失败。

一页客户详情里只要有 1 个客户的头像字段是脏的，这一页（连同同批 ≤100 人）全部失败。

### 1.2 潜在根因：成员级错误会拖垮整批（用户描述的离职场景）

`batch/get_by_user`、`get_user_behavior_data`、`groupchat/list(owner_filter)`、`externalcontact/list`
都是成员维度接口，任一成员报错（离职后 userid 失效 → **60111 UserID 不存在**），整批一起失败。
当前线上没有触发，但离职场景确实会复现「一个成员中断整轮同步」。

---

## 二、改动清单

### 2.1 防腐层（治本）

| 文件 | 改动 |
| --- | --- |
| `wecom_client/contacts.py` | 新增 `decode_response_json(resp)`：按原始字节解码，非法 UTF-8 用 `U+FFFD` 替换后继续解析（仅告警，日志只记 method + path，不记 query，不泄 token）；空响应 / HTML 仍照常抛错，不掩盖真实故障。新增 `WeComApiError.member_gone`：`errcode ∈ {60111}` 或 errmsg 命中 `userid not found` |
| `wecom_client/externalcontact.py`、`msgaudit.py` | `_do_send` 统一改用 `decode_response_json` |
| `app/sync/customer_common.py` | `_clean_avatar`：头像只接受 http(s) URL，脏值置 `None` |

### 2.2 同步引擎（成员级失败隔离）

| 文件 | 改动 |
| --- | --- |
| `app/sync/retry.py` | 新增 `call_members_with_degrade`：整批失败 → 对半二分 → 定位到单成员则跳过。`auth_error` 直接上抛；熔断：连续 3 个「非离职」单成员失败即上抛（接口整体异常不放大调用） |
| `app/sync/customers.py`（客户全量） | list / 详情阶段接入降级；离职成员跳过留痕；**顺带修复两处数据安全 BUG**（见 2.3） |
| `app/sync/customer_delta.py`（客户增量） | 同上；离职成员名下关系保留，不进 pending |
| `app/sync/customer_init.py`（客户初始化） | 分片内单成员失败只跳过该成员，分片仍 `done` 并写 `init_member_skip` 留痕；整片持续失败仍 `failed`（可 resume） |
| `app/sync/stats.py`（行为统计） | 同上 |
| `app/sync/groups.py`（客户群） | 单群主失败只豁免该群主，名下存量群保持不变 |
| `app/sync/events.py`（事件消费） | 离职成员事件直接 `skipped` 终态，不再空耗 3 次重试；非离职错误**保留**「回 pending 重试」语义 |

### 2.3 顺带修复的数据安全 BUG（客户全量 `customers.py`）

1. **误删风险**：list 失败 / 详情失败的成员，原先仍进入 `release_stale_follows(set(whitelist))`，
   名下客户关系会被当作「已流失」软删。现改为只对**本次成功拉取到**的成员做快照解除。
2. **空值覆盖**：详情失败的成员原先以空详情进入 upsert，覆盖已有跟进信息。现失败成员被移出 upsert 集合。

---

## 三、行为口径

| 场景 | 修复前 | 修复后 |
| --- | --- | --- |
| 响应含非法 UTF-8（脏头像） | 整页失败 → 整批 / 整片失败 | 用 `U+FFFD` 替换后正常解析，头像置空 |
| 成员离职 / 不可见（60111） | 整批 ≤100 人一起失败，任务 failed | 跳过该成员（日志 `ok=True` 留痕「成员已离职或不在应用可见范围，跳过」），同批其余成员正常 |
| 成员级其它错误（单成员） | 整批失败 | 二分定位后只跳过该成员（`ok=False` 留痕），其余成员正常 |
| 接口整体异常（频控耗尽 / 断网） | 任务 failed | **仍然任务 failed**（熔断，不掩盖） |
| 鉴权失败（40014 / 42001 / Secret 错） | 任务 failed | **仍然任务 failed**（直接上抛） |
| 事件：离职成员 | 重试 3 次后 failed | 一次调用即 `skipped` |
| 事件：非离职错误 | 回 pending 重试 | 回 pending 重试（不变） |

---

## 四、测试

新增 `tests/test_member_skip.py`（19 项，内存 SQLite，独立脚本非 pytest）：**19 PASS / 0 FAIL**

既有套件回归（隔离运行，与改动前基线逐项对比）：

| 套件 | 结果 | 与基线 |
| --- | --- | --- |
| W4 客户 | 7/7 | 一致（压测最慢 1.07s ≤ 2s） |
| W6 客户群 | 5/5 | 一致（压测最慢 1.58s ≤ 2s） |
| W8 统计 | 17/17 | 一致 |
| W10 增量 | 11/11 | 一致 |
| W10 事件 | 12/12 | 一致 |
| W10 初始化 | 收尾 sqlite `cannot commit transaction` | 既有环境问题，非本次引入 |
| W1 同步 | 1 FAIL（`WeComApiError [40029]`） | 既有，非本次引入 |

回归过程中发现并修复 1 处自引入问题：`events.py` 在 `except WeComApiError` 子句内 `raise`，
同一 `try` 的后续 `except Exception` 不会接住，导致非离职错误被直接判 `failed`、丢失重试语义。
已改为单层捕获，并补回归守卫用例 K9b。

> 注意：多个套件并行串跑时 W4 / W6 的压测项会因机器负载超过 2s 阈值而误报，需隔离复跑确认。

### 服务器端验证（待命目录，未切换）

发布包：`/opt/apps/wecom-admin/releases/20261125-1700`（以运行版本 `20261125-1258` 为底完整复制，
仅覆盖本说明「二、改动清单」列出的 11 个代码文件 + 测试 + 本文档；属主 `svc-wecom`）。

| 检查 | 结果 |
| --- | --- |
| 与运行版本 `diff -rq` | 差异仅限上述 13 个文件 |
| 文件 md5 与本地逐一比对 | 13/13 OK |
| AST 语法检查（Python 3.13.18） | 通过 |
| `import app.main` + 改动模块（内存库、一次性测试密钥，不读生产 `.env`） | 通过 |
| `tests/test_member_skip.py` 实跑（`/tmp` 临时副本，已清理） | 19 PASS / 0 FAIL |

**不含**另一条工作线「客户群所属门店筛选」的在途改动（`app/routers/groups.py`、`app/schemas.py`、
`static/index.html`、`static/js/admin.js`），该功能需单独发布。

---

## 五、发布记录（2026-11-25 17:08，用户当次授权重启）

```bash
# 1) 切换并重启
ln -sfn /opt/apps/wecom-admin/releases/20261125-1700 /opt/apps/wecom-admin/current
systemctl restart wecom-admin          # active；/healthz → 200 {"status":"ok"}
# 2) 续跑初始化任务 2（只重跑非 done 分片：#1/#20/#21）
#    POST /api/v1/wecom/sync/customer-init/2/resume   → 总账任务 #88
# 3) 触发增量同步
#    POST /api/v1/wecom/sync/customer-delta
```

重启影响（如实记录）：

- 客户群同步任务 #58 被重启打断：已处理 209,450 个对象后由启动期崩溃恢复置为 `failed`。它**没有进入**收尾的
  失效解除阶段，所以没有任何群被误标解散；只是没跑完，需重新触发
- 初始化任务 #2 在重启前 10 秒（17:08:01）自行收尾为 `partial`（35/38），未被重启打断

回滚：`ln -sfn .../releases/20261125-1258 current && systemctl restart wecom-admin`（无 schema 变更、无新依赖；会复现脏字节失败）。

---

## 六、遗留问题（本次未处理）

- **会话存档定时任务每 5 分钟 failed「企微响应非 JSON」**：`getchatdata` 直调 HTTP 返回 404 空体。
  企微官方要求自建应用通过 SDK 拉取会话存档，不能直接调 HTTP。属独立问题，需单独立项。
- **初始化断点续跑后进度超过 100%**：`finished_shards` 对重跑的分片重复计数（改动前即存在），仅展示口径问题。

---

## 七、上线验证（新代码首跑，线上真实数据）

### 7.1 初始化续跑（总账任务 #88，17:09:05 → 17:12:59）

| 分片 | 旧代码（3 轮） | 新代码（第 4 次尝试） | 耗时 |
| --- | --- | --- | --- |
| #1 | failed「企微响应非 JSON」 | done | 约 2.5 分钟 |
| #20 | failed「企微响应非 JSON」 | done | 约 1.5 分钟 |
| #21 | failed「企微响应非 JSON」 | done | 约 4 分钟 |

- 初始化任务 #2：**38/38 分片全部 done**，状态 `completed`；总账 #88 `success`，88,923 个对象，0 失败
- 运行日志持续出现 `企微响应含非法 UTF-8 字节（…字节，POST /cgi-bin/externalcontact/batch/get_by_user），已替换为 U+FFFD 后继续解析`，
  即几乎每一页响应都夹带脏字节——印证根因，且新代码逐页容忍
- 重启后无 ERROR / Traceback（会话存档的 404 属第六节遗留问题）
- 本次线上无离职成员，`member_gone` 分支与二分降级由自动化用例（K2~K9）覆盖，尚未在线上遇到真实触发

### 7.2 客户增量同步（总账任务 #90，17:14:08 → 17:31:20，约 17 分钟）

| 指标 | 旧代码（#66 / #69） | 新代码（#90） |
| --- | --- | --- |
| 任务状态 | `failed`「企微响应非 JSON」 | **`success`** |
| 成员核对 | 约 100 名即整体失败 | **3781/3781 成功，0 失败** |
| 新增客户关系 | — | +56（follow insert 56，~0） |
| 新增客户 | — | 33 |
| 更新客户 | — | 40 |
| 解除关系 | — | 20（其中 19 个客户被软失效） |

- 这是改动后第一次完整跑通的增量同步：3781 名成员全部核对成功，没有任何成员需要跳过
- 累计脏字节告警 27 条（初始化续跑 + 增量），全部被容忍；重启后（17:08 起）除会话存档外 **0 条 ERROR / Traceback**

### 7.3 汇总

| 任务 | 编号 | 结果 |
| --- | --- | --- |
| 客户初始化续跑 | #88 | success，38/38 分片 done |
| 客户增量同步 | #90 | success，3781/3781 成员 |
| 客户群同步 | #58 | 被重启打断（failed，未误标解散）；#92 已于 17:19 重新触发 |
| 标签库同步 | #93 | success |
| 定时增量（每 30 分钟） | #98 / #105 / #112 / #119 | 4 轮全部 success，每轮 3781/3781 成员；#126 运行中（19:47 快照） |

- 环境：172.29.107.83（主机名 `idcworkbuddy-uat`）是**唯一的运行环境**（用户 17:32 确认），即本次发布已对全部环境生效
