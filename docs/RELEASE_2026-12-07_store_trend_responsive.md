# 发布说明：releases/20261207-1356（门店三线趋势图自适应 + hover 跟手）

- **发布日期**：2026-12-07 13:57
- **main commit**：`acc9e4c`（分支 `fix/store-trend-responsive`）
- **基线 release**：`releases/20261207-1156`
- **前端版本号**：`20261207e`（admin.css / admin.js / alert-board.js 统一）
- **性质**：纯前端静态资源，无 Python、无 alembic、无 env 变更

## 变更文件（3 个）

| 文件 | 改动 |
|---|---|
| `static/js/admin.js` | `multiTrendSVG` 改为 1:1 viewBox 渲染；`_mtRender/_mtWire` 按容器实测宽度重建；hover 改 `getScreenCTM()` 反变换；竖线连续跟随；`_mtClear()` 移出清场；字号/左边距随宽度收缩；X 轴首尾锚点 |
| `static/css/admin.css` | 去掉 `.mt-svg{max-height:340px}`；`.mt-wrap` 加 `width/max-width:100%;min-width:0` |
| `static/index.html` | 三个静态资源版本号 → `20261207e` |

## 修复的两个缺陷

1. **趋势图不自适应**：`max-height:340px` 在宽屏（容器 >1335px）钳住等比高度，SVG 元素变宽扁框，`preserveAspectRatio=meet` 把图缩到中间一小块，两侧大片空白。
2. **hover 不跟鼠标**：`ratio = W / rect.width` 线性换算假设绘制区铺满元素框；meet 生效后绘制区有水平偏移，竖线整体偏到光标一侧（宽屏偏差可达数百像素）。

修法核心：**viewBox 宽度 = 容器实测像素宽，图形 1:1 不做浏览器缩放**，坐标与屏幕像素直接对应。

## 部署步骤（已执行）

```bash
# 1. 生成 LF 暂存包 + md5 基准（本地 Windows 工作区为 CRLF）
#    差值校验：2849 / 869 / 9616 分别等于 index.html / admin.css / admin.js 行数
# 2. scp 到 /tmp，执行 stage1（构建 /opt/apps/wecom-admin/releases/20261207-1356）
sudo -n bash /tmp/deploy_stage1.sh 20261207-1356 /tmp/w49-static.tar /tmp/w49.md5
# 3. 执行 stage2（切换 + 重启 + 冒烟）
sudo -n bash /tmp/deploy_stage2.sh 20261207-1356
```

## 验收结果

| 项 | 结果 |
|---|---|
| current | `/opt/apps/wecom-admin/releases/20261207-1356` |
| 服务 | active，PID 331225（13:57:11 启动） |
| healthz | 200（服务器本地 curl 127.0.0.1） |
| `/api/v1/auth/me` | 401 |
| 静态资源 | 4/4 返回 200 |
| md5 校验 | 3/3 一致 |
| 线上 v= | `20261207e` == main 中 index.html 的 v= |
| stderr | 零 Traceback |
| 定时任务 | 8 个按原时间注册 |
| 运行中同步任务 | RUNNING=0 |
| 备份 | `backup_20261207-1356.tar.gz`（2.1M） |

## 回滚

```bash
sudo ln -sfn /opt/apps/wecom-admin/releases/20261207-1156 /opt/apps/wecom-admin/current && sudo systemctl restart wecom-admin
```

## 功能验证（本地无头 Chrome）

真实函数 harness，`load` + `rAF` 后断言：

| 容器宽 | 铺满 | hover 偏差 | 容器缩到 640 |
|---|---|---|---|
| 1532 | PASS | 0.00px | viewBox 1532→606 PASS |
| 922 | PASS | 0.00px | PASS |
| 438 | PASS | 0.70px | PASS |

跟手判定阈值 2px（逐像素标准）。

> 注：headless Chrome 窗口最小宽度 500px，`--window-size=420` 实为 500 视口裁剪，非布局问题。
