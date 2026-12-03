# 发布说明 · 客户列表企业标签 / 规则组标签

> 准备日期：2026-12-03 ｜ 待发布目录：`releases/20261203-1205`（尚未切换 current，尚未重启）
> 线上基线：`releases/20261203-1000`（current）。本次要替换的后端文件与该目录逐字节一致，静态三件套也一致，可以按文件叠加。

## 一、合并结果

| 线 | 分支 | 动作 |
|---|---|---|
| 后端 | `feat/rule-tag-names` @ `5ce0bfc` 快进并入 `feat/store-bench-month` | 基线 `0f1ae04` |
| 界面 | `feat/rule-tag-names-ui` @ `21b67f8` 快进并入 `fix/tab-limit-5` | 基线 `6f79014` |

两套一起发。只发界面时，规则组标签列是空的；只发后端时，页面表头仍是旧的「标签数 / 客户标签」。

## 二、页面口径

- **企业标签**：企业标签库里的名称。库里还没有名称时显示标签 id。右侧数字是这一列的个数。`st` 开头的规则组标签 id 不进这一列。
- **规则组标签**：只显示已经取到的标签名，不显示规则组名。右侧数字是这些名称的个数。名称还没补齐的不出现。
- 导出 CSV 同一口径，名称后附 `（个数）`。
- 静态版本 `admin.js` / `admin.css` = `20261203e`。

## 三、叠加文件（相对 `20261203-1000`）

| 文件 | 来源 |
|---|---|
| `app/sync/rule_tags.py` | 新增。按 `st` 标签 id 补名称 |
| `app/models.py` `app/schemas.py` `app/routers/customers.py` | 替换 |
| `app/sync/customer_delta.py` `customer_init.py` `customers.py` `events.py` | 替换。增量、全量、初始化、单客户事件收尾补名称 |
| `migrations/versions/0022_rule_tag_state_fetched_index.py` | 新增。两张规则组标签表转为 `utf8mb4_unicode_ci`，并给 `fetched_at` 加索引 |
| `migrations/versions/0023_rule_tag_name_catalog.py` | 新增。`wecom_rule_tag_name`、`wecom_rule_tag_scan` |
| `static/index.html` `static/js/admin.js` `static/css/admin.css` | 替换 |

## 四、切换前必须做的迁移

业务库当前在 `0021`。新代码在目录表不存在时客户列表仍能打开，但名称补齐要等 `0023`。

1. 确认 `wecom_sync_task` 没有 `status='running'`。
2. 在新目录里对业务库执行 `alembic upgrade head`（`0021` → `0022` → `0023`）。
3. `0022` 会重写 `wecom_customer_rule_tag`（约 48 万行）和状态表，执行期间这两张表会锁。会话级 `lock_wait_timeout` 设短，拿不到锁就退出，不要用实例默认的超长等待。
4. 迁移完成后再 `ln -sfn releases/20261203-1205 current` 并重启。

回滚代码：`ln -sfn releases/20261203-1000 current` 后重启。`0022` / `0023` 可以留着，旧代码不读目录表。不要在业务高峰把 `0022` 降回去。

## 五、切换后怎么验收

- 客户列表表头为「企业标签」「规则组标签」，名称右侧有个数。
- 打开一个已有规则组标签缓存的客户，详情里蓝色标签仍是标签名。
- 下一轮客户增量任务结束后，任务备注里出现「规则组标签补齐 N」（N 为 0 时不写）。首次会扫跟进关系上的 `st` 标签 id，按种类补名称，不是按 62 万行逐个打详情。
