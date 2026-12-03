# 发布记录：看板客户双口径 + 门店流失看板昨日/前日对比（2026-11-26 17:38）

- 版本：`releases/20261126-1730`（current），17:38:02 切换重启，用户当次授权「现在就重启」。
- 分支：`feat/customer-follow-dual-metric` @ 34842d2（基线 4b5abf5 = 服务器 current `20261126-1610` 的文件）。
- 前端版本号：`20261126c → 20261126d`。无迁移、无表结构变更。
- 改动文件（5 个，共 42 + 约 125 行）：`app/routers/stats.py`、`app/schemas.py`、`static/index.html`、
  `static/js/admin.js`、`tests/test_w8_stats.py`。

## 1. 数据看板：客户数双口径

背景：用户看到系统客户 40 多万、企业微信 60 多万。核对结果：去重客户 426,9xx、跟进关系 618,3xx；
企业微信「客户联系」统计按关系链计算（官方帮助中心《联系客户统计常见问题》：3 个成员添加同一客户计 3）。

- `GET /api/v1/wecom/stats/overview` 新增 `follow_total`：有效跟进关系数（`wecom_customer_follow`
  行，`status=1`，客户 × 跟进成员，不去重），可见域与 `customer_total` 相同。
- `customer_total` 口径不变（被可见成员跟进的有效客户，按客户去重）。
- 看板 KPI 由 4 卡片改 5 卡片：「客户数（去重）」「跟进关系数」「今日新增」「今日流失」「累计流失」。
- 实测：customer_total 426,932 / follow_total 618,323，与库内 `count(distinct external_userid)` / `count(*)` 一致。
- 性能：新增计数走 `idx_cf_status`，约 0.11s；overview 稳定 1.5~1.8s，与发布前持平。

## 2. 门店流失看板：昨日 / 前日对比，今日未出数显示「待更新」

根因：企业微信行为统计（92132）当晚 24 点才出当日数据，本地由次日 05:00 任务入库；日内「今日」行全为 0。
原页面把今日 0 与昨日相比，环比显示 -100%，且不展示昨日、前日数值。

- `GET /api/v1/wecom/stats/store-loss`：响应新增 `today_data_ready`（全企业今日是否有任意非零值）；
  每行新增 `yesterday_new/yesterday_loss`、`prev_new/prev_loss`（前日）、`mom_loss_prev`、`mom_new`、`mom_new_prev`。
  原字段 `today_*`、`total_loss`、`mom_loss` 保持不变。
- 表格列：门店 / 今日流失 / 今日新增 / 昨日流失 / 昨日新增 / 流失环比 / 累计流失。
  - `today_data_ready=false`：今日两列显示「待更新」，环比 = 昨日 vs 前日，卡片说明写明「今日数据企业微信次日更新」。
  - `today_data_ready=true`：显示今日数值，环比 = 今日 vs 昨日。
  - 旧后端（无新字段）：按已出数处理，昨日/前日显示 0。
- 实测（11-26）：`today_data_ready=false`；26 家门店昨日流失合计 594、前日 382，与 `wecom_stat_daily` 逐日汇总一致。

## 3. 验证

- `tests/test_w8_stats.py`：17 PASS / 0 FAIL。新增断言：overview `follow_total`（管理员 4 / zhangsan 2 / zhangsan+lisi 4）、
  store-loss 昨日/前日数值、今日未出数分支（临时清空今日行 → `today_data_ready=false`，验证后恢复）。
- `tests/test_w8_qa.py`：E2 数值复算、E6 行级矩阵、E7 通过；E4/E5/E8 失败与基线一致（存量，涉及统计触发与预警评估链路）。
- 前端渲染冒烟（node，抽取页面函数）：今日未出数 / 已出数 / 旧后端 / 空数据四种场景输出符合预期。
- 上线后：服务 active、healthz 200、重启后 0 错误；overview/store-loss/customers/groups/moments 接口 200。

## 4. 发布过程

- 以 current（`20261126-1610`）`cp -aL` 为底叠加 5 文件；服务器上这几个源文件原为 CRLF，发布为 LF，
  比对差异时需忽略 CR（内容差异仅限本次改动）。
- 重启打断了客户群同步 #400（manual，16:35 启动，已处理 101,900），需在页面重新触发。
- 客户增量 #409 已于 17:33:34 成功（3,858/3,858）。

## 5. 回滚

```
ln -sfn /opt/apps/wecom-admin/releases/20261126-1610 /opt/apps/wecom-admin/current
systemctl restart wecom-admin      # 需授权；会打断运行中的同步任务
```

## 6. 遗留

- 看板顶部「今日新增 / 今日流失」两张卡片同样受「今日数据未出」影响，日内恒为 0，尚未加「待更新」提示。
- 门店流失看板的今日数据若要做到日内可看，只能改用本地跟进关系推算（新增可按 `add_time`，流失依赖增量同步的软删快照，
  口径与企业微信统计不一致），需产品层面决定。
