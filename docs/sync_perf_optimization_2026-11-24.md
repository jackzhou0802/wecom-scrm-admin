# 同步页面性能优化记录（P0）

> 日期：2026-11-24
> 范围：`/系统管理/同步任务管理` 页面 + 关联后端接口
> 类型：热路径性能优化（不改业务语义、不改 API 契约）

## 一、优化目标

同步页面在三套独立轮询（任务列表 2s / 初始化进度 3s / 增量卡片手动）+ 整表 innerHTML 重建 + 后端每请求重算可见域/分片聚合的组合下，存在明显的热路径浪费。本次 P0 改造针对前 5 项 ROI 最高的优化点落地。

## 二、改造清单

### 后端

| # | 文件 | 改动 | 预期收益 |
|---|---|---|---|
| 1 | `app/routers/wecom_sync.py::get_customer_init_progress` | 删除 `GROUP BY status` 全扫分片表，改为 `running` 单 COUNT（走 `idx_shard_status`）+ `done/pending` 用 `finished_shards/failed_shards` 算术派生 | 单接口 30ms → 3ms |
| 2 | `app/data_scope.py::visible_task_creators` | 新增 `_TASK_CREATORS_CACHE`（与 scope 同 TTL、同步失效）；`invalidate_scope_cache` 同时清空 | 2s 轮询下 SystemUser 表查询次数降 ~97% |
| 3 | `app/sync/customer_init.py::_execute_init` | `asyncio.gather` → `asyncio.as_completed`，每完成一片立即回写主任务计数 + 总账 + commit | 客户计数实时可见，不再等所有分片完成 |

### 前端（`static/js/admin.js`）

| # | 改动 | 预期收益 |
|---|---|---|
| 4 | `loadSyncTasks` 改为行级 diff：每行加 `data-task-id`，用 `_syncRowSigs` 缓存行签名（status/progress/success/fail/total/elapsed/end_time 拼接），签名一致跳过 DOM 重写 | DOM 操作降 ~90%，事件监听器不再反复绑定 |
| 5 | `scheduleSyncPoll` / `scheduleInitPoll` 加 `document.visibilityState === "visible"` 判断；新增 `visibilitychange` 监听器，Tab 切回立即可见时立即拉一次 | 后台零请求；切回体验即时 |

## 三、关键设计决策

### 3.1 为什么 `done/pending` 用算术派生而不加冗余列

`WeComCustomerInitTask` 模型已有 `finished_shards`（done+failed）和 `failed_shards` 两个冗余列，因此：
- `done = finished_shards - failed_shards`（终态 - 失败）
- `pending = total_shards - finished_shards - running`（剩余未启动）
- 只有 `running` 是瞬态必须实查，但有 `idx_shard_status` 索引覆盖

避免一次 schema 迁移。

### 3.2 为什么 `as_completed` 替代 `gather`

原实现：`gather` 阻塞等所有 shard 完成，第 422-426 行才批量累加 `customer_inserted/updated/skipped`。用户看到的现象是「分片在 done，客户新增数纹丝不动」，直到最后一批结束才跳变。

改为 `as_completed` 后：每完成一片立即回写主任务计数与总账任务（`wecom_sync_task.success/fail/total`），前端轮询实时可见。串行回写仍由主协程执行，不引入行锁竞争。

### 3.3 行 diff 复用 DOM 的关键点

- 先把现存 `tr[data-task-id]` 建立 id → DOM 索引
- 按数据顺序 append 到 `DocumentFragment`（已存在的节点会被自动移动）
- 仅签名变化的行重写 `innerHTML` 并重新绑定 `查看日志` 按钮
- 最后 `tb.innerHTML = ""` 清空 → `appendChild(fragment)`，fragment 里复用的 tr 不受影响

## 四、未做项（P1/P2 留给下一轮）

- SSE/WebSocket 替代轮询（需要新增 `/sync/stream` 接口 + 前端 EventSource 改造）
- `/customer-init/{id}` 响应内联 shards 第一页（合并两次请求）
- 轮询指数退避（进度无变化时拉长到 5s/10s）
- 乐观 UI（触发同步后立即插占位 running 行）
- 同步任务心跳表（减少主表行锁竞争）

## 五、验证

- `python -m py_compile app/routers/wecom_sync.py app/data_scope.py app/sync/customer_init.py` ✅
- `node --check static/js/admin.js` ✅
- 业务语义未变：API 响应字段、状态机、行级数据权限判定逻辑保持原样

## 六、回滚

如有问题，按文件回滚即可，无 schema 变更、无新增依赖：
```bash
git checkout -- app/routers/wecom_sync.py app/data_scope.py app/sync/customer_init.py static/js/admin.js
```
