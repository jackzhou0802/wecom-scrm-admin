# 修复说明：企业微信标签接口契约错配（标签无法同步）

- 日期：2026-11-25
- 现象：用户反馈「标签无法同步」——标签库页面为空，每次手动同步都显示成功但「有效 0 个」
- 状态：**已上线**。`releases/20261125-2039` 于 2026-11-25 20:56 切换并重启（用户当次授权），现为 current；存量回填已触发，结果见第八节

---

## 一、根因（线上实证）

**不是配置问题，也不是权限问题。** 接口调用成功（errcode=0），企微也确实返回了标签；
是代码按**错误的字段名**去解析，解析出 0 个，任务却报「成功」。同类错配共三处：

| # | 位置 | 企微官方格式（文档 92117 / batch/get_by_user） | 代码原来读写的 | 后果 |
|---|---|---|---|---|
| 1 | 拉取标签库 `get_corp_tag_list` | 返回 `tag_group[].{group_id, group_name, tag[].{id, name}}` | 读 `taglist[].groupid` / `tag[].tag_id` | 标签库恒为空（4 次同步全部「有效 0 个」） |
| 2 | 客户跟进信息 `batch/get_by_user` | `follow_info.tag_id: ["etXXX", ...]` | 读 `follow_info.tags` | **617,734 条**跟进关系的标签字段全为空，`wecom_customer_tag` 0 行 |
| 3 | 新建标签 `add_corp_tag` | 请求 `{"group_id" 或 "group_name", "tag": [{"name": ...}]}`；返回 `tag_group.tag[].id` | 发 `{"tag_name": "..."}`；读 `data["tag_id"]` | 新建标签必被企微拒绝；「独立标签」企微根本不支持 |

`del_corp_tag`、`mark_tag` 的格式是正确的。

**为什么一直没被发现**：两套既有测试（`test_w5_tags.py`、`test_w5_qa.py`）的 mock 企微
用的是同一套错误字段——测试和代码错在同一处，所以测试全绿、线上全坏。
标签同步任务对「0 个标签」也照常报「成功」，没有任何告警。

**探针方法**（只读，可复现）：在服务器上用应用自身的客户端直接调企微，
打印原始响应的键名（`tag_group`、`follow_info.tag_id`），与代码读取的键名逐个对照。

---

## 二、改动清单

| 文件 | 改动 |
|---|---|
| `wecom_client/corptag.py` | `add_corp_tag` 改为官方请求体；响应从 `tag_group` 提取 `tag_id` / `group_id` / `group_name` 便捷键；无 `group_id` 且无 `group_name` 时前置抛错不发请求 |
| `app/sync/tags.py` | `_flatten_taglist` 按官方 `tag_group` 解析（兼容历史 mock 形态）；新增 `_assert_recognizable` 结构守卫：认不出标签列表键 → 任务 `failed` |
| `app/sync/customer_common.py` | 新增 `_follow_tag_ids`：官方 `tag_id` 优先，兼容 `tags`（字符串数组 / 对象数组）；去重排序 |
| `app/routers/tags.py` | 新建标签必须选分组（企微规则），未选 → 400 明确提示；分组名以企微返回为准 |
| `app/schemas.py` | `CorpTagCreateRequest`：标签名上限 64 → **30**（企微限制）；`group_id` 说明改为必填。**仅此一个类**，不含本地仓里另一条工作线的角色权限改动 |
| `static/index.html` | 新建标签弹窗文案；标签名上限 30；版本号 `20261125f` → `20261125g` |
| `static/js/admin.js` | 未选分组时前端拦截并提示；标签名 >30 拦截 |
| `tests/test_w5_tags.py`、`tests/test_w5_qa.py` | mock 企微改为**严格**官方契约（请求体不合规返回 40063）；断言改为官方格式 |
| `tests/test_tag_contract.py`（新增） | 金标准用例：夹具取自线上真实响应的原始结构，钉死官方契约 |

发布包以服务器运行版本为底、只覆盖上述文件。**构建方式**：`schemas.py`、`index.html`、`admin.js`
三个文件在本地仓里同时有另一条工作线（角色权限）的在途改动，因此没有直接上传本地文件，
而是在服务器版本上只套用本次的替换（每处断言恰好命中一次）。

---

## 三、行为口径

- 标签库同步：官方格式正常落库；响应结构认不出 → 任务 `failed`（remark 以 `[SHAPE]` 开头），不再静默成功
- 客户标签：跟进关系的 `tag_ids`、客户级 `wecom_customer_tag` 按企微返回的 `tag_id` 落库；
  标签名仍由标签库解析（先同步标签库，客户页才显示标签名）
- 新建标签：必须选择已有分组；需要新分组请在企业微信管理后台建好后再同步标签库
- 删除标签、给客户打标签：未改动

---

## 四、存量数据回填（发布后必须做一次）

已入库的 617,734 条跟进关系标签字段为空，不会自己补上——增量同步只处理新增关系。

- 操作：发布后依次执行
  1. 同步标签库（`POST /api/v1/wecom/sync/tags`，秒级）→ 标签名入库
  2. 触发客户初始化（`POST /api/v1/wecom/sync/customer-init`）→ 38 分片并行，重新拉全部客户详情，
     关系带标签的行会被更新（`action=update`）
- 耗时参考：当天 5 次初始化全量约 105 万对象，54–81 分钟
- 影响：初始化运行期间，定时增量会被互斥跳过（409 / MUTEX），初始化结束后自动恢复；客户群同步可并行
- 验收：
  - `SELECT COUNT(*) FROM wecom_corp_tag WHERE status=1;` > 0
  - `SELECT COUNT(*) FROM wecom_customer_follow WHERE tag_ids IS NOT NULL AND tag_ids <> '[]';` > 0
  - `SELECT COUNT(*) FROM wecom_customer_tag;` > 0
  - 标签库页面显示分组与标签；客户详情显示标签名

---

## 五、测试

| 套件 | 结果 |
|---|---|
| `tests/test_tag_contract.py`（金标准，新增） | 5/5 |
| `tests/test_w5_tags.py` | 5/5 |
| `tests/test_w5_qa.py` | 12/12 |
| `tests/test_w4_customers.py` | 7/7 |
| `tests/test_w6_groups.py` | 5/5 |
| `tests/test_w10_delta.py` | 11/11 |
| `tests/test_w10_events.py` | 12/12 |
| `tests/test_member_skip.py` | 19/19 |
| `tests/test_w10_init.py` | 首个用例即崩：SQLite `cannot commit transaction`。**改动前既有**——对未改动的运行版本做对照，两份输出逐行零差异 |

说明：本地仓当晚有另一条工作线（角色权限）的在途改动，`app/main.py` 引用了尚未创建的
`roles` 路由模块，本地应用无法启动，端到端类套件无法在本地运行。全部回归改在服务器临时副本
（运行版本 + 本次文件，隔离环境、独立 SQLite、本地 mock 企微）中执行。

---

## 六、发布步骤（需用户当次授权重启）

```bash
# 1) 切换前确认运行中的同步任务：重启会打断它们（客户群全量需重跑约 3 小时）
#    SELECT id,task_type,status FROM wecom_sync_task WHERE status='running';
# 2) 切换并重启
ln -sfn /opt/apps/wecom-admin/releases/<时间戳> /opt/apps/wecom-admin/current
systemctl restart wecom-admin
systemctl is-active wecom-admin && curl -s http://127.0.0.1:8000/healthz
# 3) 存量回填（见第四节）
#    POST /api/v1/wecom/sync/tags
#    POST /api/v1/wecom/sync/customer-init
# 4) 被重启打断的客户群同步重新触发：POST /api/v1/wecom/sync/groups
```

回滚：切回 `releases/20261125-1954` 并重启（无 schema 变更、无新依赖；会恢复「标签恒为空」的旧行为）。

---

## 七、教训

1. **对外部接口的假设必须用真实响应验证一次**。三处错配都源于照着想象中的字段名写代码和 mock。
2. **mock 的职责是「像真实系统」**。mock 与实现同源、错在一起时，测试通过没有信息量。
   新接外部接口，至少留一组取自真实响应原始结构的金标准用例（本文件配套的 `test_tag_contract.py`）。
3. **「0 个」不是成功**。全量同步得到空结果时应显式失败或告警，不能照常报成功。

---

## 八、上线与存量回填结果

| 步骤 | 任务 | 时间 | 结果 |
|---|---|---|---|
| 切换重启 | `current → releases/20261125-2039` | 20:56:14 | service active，`/healthz` 200，进程 cwd 为新目录，前端版本 `20261125g`，启动日志无异常 |
| 重启影响 | 客户群任务 #134 | — | 已处理 102,050 个对象后置 failed（未进入收尾失效解除，无数据误标）；定时增量 #143 在重启前已 success |
| ① 同步标签库 | #147 | 20:58:22 → 20:58:23 | success，**有效 356 个 / 31 个分组**，软删 0 个（修复前 4 次同步全部「有效 0 个」） |
| ② 初始化回填 | #148（init_task_id=3） | 20:59:54 起 | 38 分片并行，回填 617,734 条跟进关系 |
| ③ 重新触发客户群 | #149 | 21:01:05 起 | 与初始化并行（两者不互斥） |

回填基线（20:59）：带标签关系 0 条，`wecom_customer_tag` 0 行。
中途快照（21:03：运行 3.5 分钟，1/38 分片 done）：带标签关系 **6,020 条**，`wecom_customer_tag` 2,072 行；无 ERROR / Traceback。

验收 SQL（初始化 #148 结束后执行）：

```sql
SELECT finished_shards, failed_shards, follow_updated, progress
  FROM wecom_customer_init_task WHERE id = 3;            -- 期望 38 / 0 / 100
SELECT COUNT(*) FROM wecom_customer_follow
 WHERE tag_ids IS NOT NULL AND tag_ids <> '[]';           -- 期望远大于 0
SELECT COUNT(*) FROM wecom_customer_tag;                  -- 期望远大于 0
```

标签最多的分组（标签库）：购车日 31、生日日 31、BMW车系 26、车系 25、行业 22、海南地区-地域 22、兴趣爱好 22、深圳地区-居住区域 17。
