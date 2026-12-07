# 发布说明 2026-12-07：门店三线趋势 + 朋友圈预警去处置

- **release**：`releases/20261207-1156`（基线 `20261207-1056`）
- **main**：`f5859f5`（`8d06b20` + `f5859f5`）
- **状态**：✅ 已部署（2026-12-07 11:55）
- **类型**：纯前端，无 Python / alembic / env 变更

## 变更内容

### 1. 门店看板客户趋势升级为三线同轴（`8d06b20`）

文件：`static/js/admin.js`、`static/css/admin.css`

- 新增 `multiTrendSVG(series, dates, opt)`：多序列折线共享 Y 轴，刻度用 1/2/5×10^k 整步长，值域强制含 0，跨零画零线，X 轴按点数抽稀，末点标记，悬停竖线 + 多序列圆点 + `.mt-tip` 浮层。
- 门店分析页「区间趋势」卡 → **客户流入流出趋势**：新增客户（`--primary` 实线）/ 流失客户（`--danger` 虚线 `5,3`）/ 净新增（`--success` 点线 `2,4`，= 新增 − 流失，可为负）。图例带区间逐日加总。群消息数迷你图保留。
- 门店分析页为每家门店独立菜单页（`store-<deptId>`）共用同一模板，一处改动覆盖全部。
- 后端 `/api/v1/stats/store-daily` 的 `trend` 点本就含 `negative_feedback`，**接口零改动**。

### 2. 朋友圈数据预警去除处置判断（`f5859f5`）

文件：`static/index.html`、`static/js/admin.js`

- 表格 6 列 → **4 列**：数据日期 / 规则 / 门店任务 / 预警说明，删除「状态」「操作」列。
- 移除筛选区「状态」下拉；`loadMomentAlerts` 不再传 `alert_status`。
- `renderMomentAlertRows` 去掉 `alertDispTag/alertDispOps/bindDispButtons`，colspan 6→4。
- 汇总文案去掉「未处理 N 条」，改总数 + 分规则计数。
- **范围严格限定朋友圈页**：统一预警看板、操作日志预警、W8 预警中心的处置流转全部保留；后端 `/moments/alerts`、`/alerts/{id}/ack` 接口一律不动。

## 部署步骤（已执行）

```bash
# 1) 本地暂存（CRLF→LF）+ md5 基准
for f in static/index.html static/css/admin.css static/js/admin.js; do sed 's/\r$//' "$f" > "../../.stage/$f"; done
( cd ../../.stage && md5sum static/index.html static/css/admin.css static/js/admin.js > w48.md5 && tar -cf w48-static.tar static )

# 2) 上传
scp w48-static.tar w48.md5 appuser@172.29.107.83:/tmp/
scp scripts/deploy/deploy_stage1.sh scripts/deploy/deploy_stage2.sh appuser@172.29.107.83:/tmp/

# 3) stage1（构建 + md5 对照 + 备份 + RUNNING 守卫）
ssh ... "sudo -n bash /tmp/deploy_stage1.sh 20261207-1156 /tmp/w48-static.tar /tmp/w48.md5"

# 4) stage2（切换 + 重启 + 冒烟）
ssh ... "sudo -n bash /tmp/deploy_stage2.sh 20261207-1156"
```

## 验收结果

| 项 | 结果 |
|---|---|
| current | `/opt/apps/wecom-admin/releases/20261207-1156` |
| 服务 | active，PID 327712，11:55:33 启动 |
| healthz | 200（服务器本地 curl） |
| 鉴权守卫 | `/api/v1/auth/me` → 401 |
| 静态资源 | admin.css v=20261207c / admin.js v=20261207d / config-page.js v=20261124c / alert-board.js v=20261207a，全部 200 |
| md5 对照 | 3/3 与本地 LF 基准一致 |
| stderr | 零 Traceback |
| 定时任务 | 8 个全部按原时间注册 |
| 同步任务 | RUNNING=0 |
| 备份 | `backup_20261207-1156.tar.gz`（2.1M） |

## 回滚

```bash
sudo ln -sfn /opt/apps/wecom-admin/releases/20261207-1056 /opt/apps/wecom-admin/current && sudo systemctl restart wecom-admin
```

## CRLF 校验方法（本次实测）

Git Bash 下 `grep -c $'\r'` 不可信（对 CRLF 文件返回总行数）。用字节差判断：

```
index.html   原始=180641 暂存=177792 差=2849  行数=2849  ✅
admin.css    原始=66742  暂存=65873  差=869   行数=869   ✅
admin.js     原始=494577 暂存=485035 差=9542  行数=9542  ✅
```

差值 == 行数，说明每行都去掉了一个 `\r`。
