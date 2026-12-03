# 同步页面性能优化记录（P1）

> 日期：2026-11-24（紧接 P0 之后）
> 范围：`/系统管理/同步任务管理` 页面 + 关联后端接口
> 前置：[P0 优化记录](./sync_perf_optimization_2026-11-24.md)

## 一、P1 改造清单

| # | 改动 | 文件 | 收益 |
|---|---|---|---|
| 1 | 进度接口内联 shards 第一页 | `app/schemas.py` + `app/routers/wecom_sync.py` + `static/js/admin.js` | `loadInitProgress` 请求数 2 → 1 |
| 2 | 乐观 UI：触发同步立即插占位 running 行 | `static/js/admin.js` | 感知延迟归零 |
| 3 | 轮询指数退避（2s → 4s → 8s → 10s 封顶） | `static/js/admin.js` | 长任务停滞期请求量再降 ~80% |

## 二、关键设计

### 2.1 内联 shards（向后兼容）

`CustomerInitProgressResponse` 新增可选字段 `shards: Optional[CustomerInitShardListResponse]`：

- 默认 `include_shards=1`，进度接口返回内联 shards 第一页（按 `shard_index` 升序，20 条）
- 传 `?include_shards=0` 可关闭（保留轻量轮询路径，给未来的 SSE 用）
- 前端 `loadInitProgress`：
  - **常规场景**：用 `p.shards` 内联数据，不发第二次请求
  - **失败排障**（`status=failed` 且 `failed_shards>0`）：仍发 `/shards?status=failed` 单独拉

### 2.2 乐观 UI 与行 diff 的协同

`prependOptimisticRow(taskId, taskType)`：
1. 立即在 `tb-synctask` 顶部插一行 `status=running` 占位（进度 0%、计数 0/0/0）
2. 行签名标为 `"optimistic"`，确保下一次 `loadSyncTasks` 拿到真实数据会触发重写
3. 启动轮询调度（乐观行意味着有 running 任务）

三个触发按钮（`btn-sync-contact` / `btn-cust-init` / `btn-cust-delta`）拿到 `task_id` 后立即调用。

### 2.3 指数退避算法

维护两个状态：
- `_syncPollInterval`：当前轮询间隔（初始 2000ms）
- `_syncLastSig`：上一次 running 任务签名（`id:progress:success:fail` 拼接）

每次 `loadSyncTasks` 完成后调 `_adjustSyncPollBackoff`：
- 签名变化 → `_syncPollInterval = 2000`（重置）
- 签名不变 → `_syncPollInterval = min(10000, interval * 2)`（退避）

`scheduleSyncPoll` 改用 `setTimeout` 自递归（不再 `setInterval`），每次调度前读最新 interval。

UI 提示文案实时反映当前间隔（"每 2 秒自动刷新…" → "每 4 秒…" → "每 10 秒…"），让用户感知系统在工作。

## 三、未做项（P2 留给下一轮）

- **SSE/WebSocket 替代轮询**：新增 `/sync/stream` 接口 + EventSource 改造（治本方案）
- **心跳表**：`task_heartbeat` 独立存进度，减少主表行锁竞争
- **Redis 缓存替换进程内缓存**：跨 worker 共享

## 四、验证

- `python -m py_compile app/routers/wecom_sync.py app/schemas.py` ✅
- `node --check static/js/admin.js` ✅
- 业务语义未变：API 响应新增字段为 Optional，老前端忽略即可；前端 diff 算法对乐观行/真实行一致处理

## 五、回滚

```bash
git checkout -- app/schemas.py app/routers/wecom_sync.py static/js/admin.js
```
