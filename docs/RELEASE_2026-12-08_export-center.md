# 发布说明 · 2026-12-08 · 异步导出中心 + 导出日志页 + 性能优化

| 项 | 值 |
|---|---|
| main commit | `7ef3722`（merge `feat/async-export-center`） |
| 功能 commit | `a8087a8` 异步导出中心 / `54d32e6` 导出日志页 + 性能优化 |
| release 目录 | `releases/20261208-1050` |
| 前端版本 | `v=20261208b`（admin.css / admin.js / export-center.js / export-log.js） |
| 迁移 | **0025 → 0027**（生产库已执行） |
| env 变更 | 新增 `SCRM_EXPORT_DIR=/opt/apps/wecom-admin/var/exports` |
| 权限点 | 新增 `wecom:export:log`（已补录 admin / ops_manager） |
| 回滚 | `ln -sfn releases/20261207-1450 current && systemctl restart wecom-admin` |

## 一、发布内容

### 1. 异步导出任务中心（`a8087a8`）

**问题**：改造前 6 处导出全是「前端循环分页拉取 → 内存 concat → 前端拼 CSV/Excel →
Blob 下载」。导出全部客户（62 万行）= 6200 次串行请求 + 全量驻留浏览器内存，页面必然卡死。

**改造**：后端异步任务中心，前端只提交筛选条件、轮询进度、点下载。

- 迁移 **0026**：`wecom_export_task`（20 列 + 3 索引）
- `app/exports/engine.py`：任务生命周期、独立线程池、游标分批、流式写盘、进度回写、
  并发闸门、失败留痕、过期清理、启动期崩溃恢复
- `app/exports/exporters.py`：6 个导出器（客户 / 流失明细 / 成员排行 / 群主排行 /
  操作明细 / 朋友圈门店日报），复用路由层 helper 保证与列表同口径
- `app/routers/exports.py`：`/api/v1/wecom/exports`（preview / 提交 / 进度 / 列表 / 下载 / 删除）
- `customers.py`：列表筛选抽为 `build_customer_query`，列表与导出共用同一口径
- 前端 `static/js/export-center.js` + 顶栏「导出任务」入口 + 任务面板

**安全**：
- 行级可见域**不落库快照**——执行时按 `user_id` 重新解析，权限回收即时生效
- 引擎内二次校验权限点
- 任务仅提交人本人可访问/下载（非本人统一 404，防 id 猜测越权）
- `external_userid` 脱敏口径与前端一致，导出文件不落明文

### 2. 导出日志页 + 性能优化（`54d32e6`）

**日志**：每次导出必落记录（提交建 pending → running 记 start_time → 终态写
end_time / duration_ms / result_summary / error_msg），服务重启残留任务由崩溃恢复补齐。

- 迁移 **0027**：`duration_ms` / `result_summary` / `client_ip` +
  `idx_export_create_time` / `idx_export_username`
- `GET /exports/logs`（分页 + 时间 / 状态 / 操作人 / 类型筛选）、
  `GET /exports/logs/summary`（统计卡片）
- 权限点 `wecom:export:log`：有则看全员且 username 筛选生效；无则只看本人且
  **username 筛选被忽略**（收口在 `_log_filters` 最内层，筛选参数不能绕过权限）
- 前端「系统管理 → 导出日志」`static/js/export-log.js`，进行中任务行内原地更新进度

**性能**（生产实测，客户 431,216 行）：

| 阶段 | 耗时 | 吞吐 | 倍数 |
|---|---|---|---|
| 基线（复用列表组装器，batch 2000） | 69.4s | 6,249 行/s | 1.0x |
| 导出专用取数路径（batch 5000） | 31.2s | 13,987 行/s | 2.2x |
| **多进程分片写盘（4 进程）** | **12.19s** | 35,375 行/s | **5.7x** |

瓶颈由 cProfile 实证：基线 60% 耗时在 `_build_customer_items`（列表页通用组装器），
导出复用时做了大量用不到的事——逐行 AES 解密 unionid（导出列里没有）、逐行构造
Pydantic 对象（14,962 次校验）、每批重载全量部门图（216 批 × 867 行）。

## 二、部署步骤（已执行）

1. 合并 `feat/async-export-center` → main（no-ff，`7ef3722`）→ push
2. 本地暂存 25 个变更文件 → CRLF→LF（`od -c` 逐文件确认零 `\r`）→ md5 基准 → 打包
3. `deploy_stage1.sh 20261208-1050`：构建（`cp -aL`）+ 叠加 + **md5 25/25 OK** +
   备份 `backup_20261208-1050.tar.gz` + RUNNING 守卫（=0）
4. 新 release 内 `alembic upgrade head`：**0025 → 0027**
5. env 备份 `conf/.env.bak_export_20261208` → 追加 `SCRM_EXPORT_DIR` → 建目录授权
6. `deploy_stage2.sh 20261208-1050`：切换 + 重启 + 冒烟
7. 补录权限点 `wecom:export:log`（admin 39→40、ops_manager 28→29）
8. 生产 HTTP 端到端实测（临时签发会话，测完吊销）
9. 清理验证数据（task 9~17 软删 + 临时会话物理删 + 导出文件删除）

## 三、验收结果

### 冒烟（stage2）

| 项 | 结果 |
|---|---|
| current 指向 | `releases/20261208-1050` |
| is-active / PID | active / **357600**（10:49:52 启动） |
| healthz（服务器本地 curl） | **200** |
| `/api/v1/auth/me` | **401**（鉴权守卫正常） |
| 静态 6 资源 | 全 **200** |
| 线上 index `v=` | `20261208b` = main v= |
| stderr Traceback | **0** |
| 定时任务注册 | **9**（新增「导出文件过期清理 03:30」） |
| RUNNING 守卫 | 0 |

### 生产 HTTP 端到端（全量客户导出）

| 项 | 结果 |
|---|---|
| preview 全量 | 431,216 行（未超 2,000,000 上限） |
| 提交 → 终态 | **success** |
| **耗时** | **12,434 ms（34,680 行/s，相对基线 69.4s 提速 5.6x）** |
| 文件 | 74.1 MB |
| 逻辑行数（csv.reader 严格解析） | **431,217 = total + 1** |
| 列数 | 12 列全一致，**0 异常行** |
| 日志页 | 含本任务，操作人 / 参数 / 起止时间 / 耗时 / client_ip 齐全 |
| 状态筛选 | `status=success` / `status=failed` 均正确 |
| 越权 | 无 token 401；无 `export:log` 权限者 `scoped_all=False` |

### 精度辨析（两个初判 FAIL 已澄清为校验方法问题）

1. **「BOM 内部 115 个」**：非分片 BOM 重复（分片仅 4 个）。经源库交叉验证，
   `wecom_customer` 有 **59 行**昵称/备注本身含 U+FEFF（如 `\ufeff小努力`），
   115 个含 U+FEFF 的单元格全部来自源数据。
2. **「行数 431,754 ≠ 431,217」**：`splitlines()` 把单元格内换行拆成多行。
   物理换行 431,749 vs 逻辑 431,217，差 532 = 532 个单元格内换行。
   用 `csv.reader` 严格解析后行数精确匹配。

## 四、需后续关注

1. **权限点授权**：`wecom:export:log` 已给 admin / ops_manager；其他角色如需看全员
   导出日志，须在「角色权限配置」页勾选。
2. **导出文件目录**：`SCRM_EXPORT_DIR=/opt/apps/wecom-admin/var/exports`（release 外，
   换版不丢文件），每日 03:30 自动清理过期文件（TTL 24h）。
3. **连接数**：`WORKERS(4) × MAX_CONCURRENT(2) = 8` 连接，在连接池 10+20 之内；
   调大 `SCRM_EXPORT_WORKERS` 前先算这个乘积。
4. **回滚注意**：必须**同时回滚前端静态文件**（export-center.js / export-log.js /
   admin.js / index.html / admin.css），否则菜单会指向不存在的端点。新表保留无害。
5. **口径锚点**：改客户列表口径必须同步 `app/exports/fastrows.py`，
   `tests/qa_export_parity.py` 对拍测试会拦住不一致。

## 五、踩坑记录（勿重犯）

- **Python 多线程对导出无效**：热路径 CPU 密集（pymysql 解包 + 字符串组装 + CSV 编码），
  GIL 让 4 线程 41.3s 比单线程 31.2s **更慢**。必须用 `multiprocessing` spawn。
- **不要「生成器 + 按段序消费 + 背压队列」**：主协程消费完第 0 段才轮到第 1 段，
  后几段 worker 立刻阻塞 → 并行度实际为 1（60k 行 3.62s→6.30s 更慢）。
  正确做法：**每进程直接写自己的 CSV 分片**，父进程最后按段序流式拼接。
- **分片不能带 BOM**：分片用 `utf-8-sig` 会让每段首行多一个 `\ufeff`；
  分片用 `utf-8`，BOM 只由引擎在最终文件写一次。
- **spawn 会 re-import `__main__`**：生产入口 `run.py` 有 `if __name__ == "__main__"`
  保护故安全；但**任何直调脚本必须也加保护**，否则报
  `An attempt has been made to start a new process before the current process has
  finished its bootstrapping phase`（本次发布验证实测踩到，12 条任务因此 failed）。
- **校验导出文件必须用 `csv.reader`**：`splitlines()` 会被单元格内换行误导；
  BOM 判定必须与源库交叉验证，不能只看字节位置。

---
*契约文档：`docs/EXPORT_CENTER_CONTRACT.md`、`docs/EXPORT_LOG_AND_PERF.md`*
