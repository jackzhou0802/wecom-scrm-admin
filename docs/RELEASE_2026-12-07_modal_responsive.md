# 发布说明 2026-12-07：弹窗 / 预警看板 / 预警大屏自适应

- **发布目录**：`releases/20261207-1056`（基线 `20261205-0005`）
- **main commit**：`4496b55`（含 `459393b` + `4496b55` 两个 fix 分支）
- **前端版本号**：`admin.css / admin.js / alert-board.js` → `20261207a~b`（index.html 内 `?v=`）
- **改动性质**：纯前端（CSS + 两处 JS 模板 + index.html）。**无 Python 改动、无 alembic 迁移、无权限点新增、无 env 变更**。
- **回滚**：`sudo ln -sfn /opt/apps/wecom-admin/releases/20261205-0005 /opt/apps/wecom-admin/current && sudo systemctl restart wecom-admin`（备份 `backup_w47_20261207-1056.tar.gz`）

## 一、改动清单（4 个文件）

| 文件 | 改动 |
|---|---|
| `static/css/admin.css` | +120 行：弹窗自适应断点、预警明细表卡片化（≤1100px）、看板 KPI 降列、大屏顶栏窄屏换行；`.ab-hd` 去掉 104px 常驻 padding；`.ab-jump` 移卡片右下 |
| `static/index.html` | 版本号 bump；朋友圈详情底栏按钮组改 `m-ft-btns`；明细表 `<th>` 加 `min-width`、`<tbody>` 加 `ab-tbl` |
| `static/js/admin.js` | 三列/四列内联 grid → `md-kpis / md-kpis4 / md-cfg` 响应式类 |
| `static/js/alert-board.js` | 明细行 `<td>` 补 `data-label`（卡片模式字段名）、明细说明改内层 `div.ab-detail-cell` |

## 二、修的问题

1. **预警明细弹层（含朋友圈类规则）**：1024 宽下「操作」列被裁出屏幕，「明细说明」被压成 3~4 行窄条。
   - 根因：`ab-detail-cell` 的 `max-width:320px` 写在 `<td>` 上，table auto 布局下对单元格无效；弹窗 1040px 定宽 + `max-width:92vw` 兜不住。
2. **朋友圈任务详情 / 群发详情**：`repeat(3,1fr)` / `repeat(4,1fr)` 写死内联，窄屏卡片与字段全挤压。
3. **全局 `.modal`** 无 `max-width`（w420~w880 全固定 px）；`.frow` 标签固定 130px 宽，小窗口挤掉输入区。
4. **预警看板卡片标题**被截成「员工删除客户（单...」——`.ab-hd{padding-right:104px}` 为右上跳转按钮常驻预留，吃掉了 1/3 标题区。
5. **预警大屏 500 宽顶栏重叠**——时钟 `position:absolute;left:50%` 压在标题上。
6. **大屏单列卡片大片留白**——`.ab-side{margin-left:auto}` 把「已认领」推到 968px 卡最右。

## 三、部署步骤（本次实际执行）

```bash
# 0) 现场核实
readlink -f current                      # → releases/20261205-0005
grep -n '?v=' current/static/index.html  # → 20261204h（旧）

# 1) 本地 LF 化 + md5 基准（Windows 工作区是 CRLF，线上是 LF，必须转）
sed 's/\r$//' static/css/admin.css  > ../../.stage/static/css/admin.css
# …同法处理 index.html / admin.js / alert-board.js
tar -cf w47-static.tar static && scp w47-static.tar appuser@172.29.107.83:/tmp/

# 2) stage1：构建 + md5 对照 + 备份 + RUNNING 守卫（脚本走 sudo -n bash）
sudo mkdir -p releases/20261207-1056
sudo cp -aL current/. releases/20261207-1056/
sudo tar xf /tmp/w47-static.tar -C releases/20261207-1056
sudo find releases/20261207-1056 -name __pycache__ -prune -exec rm -rf {} +
sudo chown -R svc-wecom:svc-wecom releases/20261207-1056
sudo tar czf backup_w47_20261207-1056.tar.gz -C releases 20261205-0005

# 3) stage2：切换 + 重启 + 冒烟
sudo ln -sfn releases/20261207-1056 current
sudo systemctl restart wecom-admin
curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/healthz   # 200
curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/api/v1/auth/me  # 401
```

## 四、验收清单（实测结果）

| 项 | 结果 |
|---|---|
| `readlink -f current` | `/opt/apps/wecom-admin/releases/20261207-1056` |
| `systemctl is-active` | `active`，PID 325373（10:57:25） |
| healthz | 200（服务器本地 curl） |
| 鉴权守卫 | `/api/v1/auth/me` → 401 |
| 静态资源 | index / admin.css / admin.js / alert-board.js 全 200 |
| 线上 `?v=` | `20261207b`（css）/ `20261207a`（js×2）== main |
| 文件 md5 | 4/4 与本地 LF 基准一致 |
| `logs/stderr.log` | 零 Traceback |
| 定时任务 | 8 个按原时间注册（02:00/04:00/05:00/05:30/06:00/08:50/每周日19:00/每 4 小时） |
| RUNNING 守卫 | 0 |

## 五、响应式验收（无头 Chrome 截图，本次开发阶段）

| 场景 | 宽度 | 结果 |
|---|---|---|
| 预警明细弹层 | 1366 / 1200 | 7 列完整含操作列，说明列正常换行 |
| 预警明细弹层 | ≤1100 | 转记录卡（字段名 `data-label` + 值），无横滚无裁切 |
| 朋友圈任务详情 | 1366 / 1024 / 768 | 三卡片 3→2→1 列，底栏按钮可换行 |
| 预警处置弹层 | 1366 / 768 / 420 | 标签纵排，无横向溢出 |
| 预警看板 | 1366 / 768 / 500 | 标题完整两行内，KPI 4→2→1 列，卡片单列不溢出 |
| 预警大屏 | 1920 / 1440 / 768 / 500 | 顶栏 900 以下换行（时钟独占一行），卡片墙不溢出 |
