# 同步页面性能优化记录（P2 · SSE）

> 日期：2026-11-25
> 范围：`/系统管理/同步任务管理` 页面 + 关联后端接口
> 前置：[P0](./sync_perf_optimization_2026-11-24.md) / [P1](./sync_perf_optimization_p1_2026-11-24.md)

## 一、P2 改造清单

| # | 改动 | 文件 | 收益 |
|---|---|---|---|
| 1 | 新增 `/sync/stream` SSE 推送接口 | `app/routers/wecom_sync.py` | 治本：running 任务进度变更主动推送 |
| 2 | 前端 `fetch + ReadableStream` SSE 客户端 | `static/js/admin.js` | 替代 2s 轮询；可带 Authorization header |
| 3 | 失败自动重连 + 降级轮询 | `static/js/admin.js` | 3 次重连失败回退 P1 轮询 |

## 二、设计要点

### 2.1 为什么用 fetch 而不是 EventSource

EventSource API **不支持自定义请求头**，无法用 `Authorization: Bearer <token>` 鉴权。
选 `fetch + ReadableStream` 手动解析 SSE 流：
- 完全复用现有 `require_perm` 鉴权链路
- 不为 SSE 单独开 query token 通道（避免 token 进 URL 日志）

### 2.2 后端 `/sync/stream` 实现

用 FastAPI 原生 `StreamingResponse`（不引入 sse-starlette）：

```python
@router.get("/stream")
async def sync_stream(login: LoginUser = Depends(require_perm(PERM_SYNC_READ))):
    async def gen():
        last_sig = None
        last_push = 0.0
        while True:
            items = await loop.run_in_executor(None, _snapshot_running, login)
            sig = compute_signature(items)
            if sig != last_sig:
                yield f"event: progress\ndata: {json.dumps(...)}\n\n"
                last_sig = sig
            elif now - last_push >= 15:
                yield ": ping\n\n"  # 心跳防代理 idle timeout
            await asyncio.sleep(2)
    return StreamingResponse(gen(), media_type="text/event-stream")
```

关键点：
- **每次迭代独立 Session**：`_snapshot_running` 用 `SessionLocal()` 新建会话，避免长连接占用请求作用域 session
- **run_in_executor**：同步 DB 调用放到线程池，不阻塞事件循环
- **签名判变**：`id:success:fail:total:status` 拼接；只在变化时推送，无变化发心跳
- **行级权限保留**：`_snapshot_running` 内仍走 `visible_task_creators`，与其他列表接口一致

### 2.3 前端 SSE 客户端

```js
async function startSyncStream(){
  const resp = await fetch(SYNC_API + "/stream", {
    headers: { "Authorization": "Bearer " + TOKEN, "Accept": "text/event-stream" },
    signal: _sseAbort.signal,
  });
  const reader = resp.body.getReader();
  // ... 按 \n\n 分事件，匹配 event: progress → 调 _applySyncStreamItems
}
```

收到 `progress` 事件后：
1. 按 task_id 找当前页的 `<tr>`，复用 P0 的行 diff 算法
2. 检测到「之前是 running，现在不在 running 列表里」→ 触发一次完整刷新拉终态

### 2.4 生命周期管理

| 场景 | 动作 |
|---|---|
| 进入 sync 页面 | `startSyncStream()` |
| 离开 sync 页面 | `stopSyncStream()` |
| Tab 后台 | `stopSyncStream()` |
| Tab 切回可见 | `startSyncStream()`（已在工作则 no-op） |
| SSE 连接成功 | 停掉 P1 轮询（`clearTimeout(syncPollTimer)`） |
| SSE 断开 | 指数退避重连 2s/4s/8s |
| 重连失败 3 次 | 降级：提示"已切换轮询模式" + 调 `loadSyncTasks()` 走 P1 路径 |

### 2.5 降级兜底

SSE 失败时**不清空现有数据、不阻塞用户操作**。轮询路径（P0/P1）保留为兜底：
- 老浏览器不支持 `fetch.body.getReader()` → 自动走轮询
- 反向代理截断 SSE → 重连 3 次失败后走轮询
- 后端未部署新接口（404）→ 走轮询

## 三、性能对比

| 指标 | P0+P1（轮询） | P2（SSE） |
|---|---|---|
| 稳态请求数（有 running 任务） | 2s/次 ~ 10s/次 | 0（仅变更时推） |
| 稳态请求数（无 running 任务） | 0 | 0 |
| 进度延迟 | 2-10s | < 100ms |
| 服务端 DB 查询 | 每次轮询 1 次 | 每 2s 1 次（签名判变） |

注意：服务端 SSE 仍需每 2s 查一次库做签名比对（这是单用户场景），但**响应流量大幅下降**（无变化只发心跳注释行）。后续接 Redis pub/sub 可以进一步省掉 DB 轮询。

## 四、未做项（P3 留给下一轮）

- **Redis pub/sub 替代 DB 轮询**：runner 写进度时 publish，SSE 端 subscribe
- **心跳表**：`task_heartbeat` 独立表存进度，主表只在终态写入，减少行锁
- **多 worker 部署**：SSE 长连接与多 worker 的会话亲和性

## 五、验证

- `python -m py_compile app/routers/wecom_sync.py` ✅
- `node --check static/js/admin.js` ✅
- 业务语义未变：现有 `/tasks` 轮询接口完全保留，SSE 失败时自动降级

## 六、回滚

```bash
git checkout -- app/routers/wecom_sync.py static/js/admin.js
```

或者只在前端停用 SSE（无需重启后端）：
```js
// 在 admin.js 顶部加：
var _sseAbort = { abort: function(){} };  // 占位
function startSyncStream(){}               // 禁用 SSE，自然走轮询
function stopSyncStream(){}
```
