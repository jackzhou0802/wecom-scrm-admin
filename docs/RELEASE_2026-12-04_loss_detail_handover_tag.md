# RELEASE 2026-12-04 流失明细交接识别（W46）

## 背景

线上排查确认：交接（离职继承/管理员分配）会把原跟进人 A 的客户关系解除，
`release_stale_follows` 是关系 1→0 的唯一落库点，不区分原因一律写
`wecom_follow_loss_event`，且 `/loss-detail` 把所有流水标成「删除/拉黑」
→ **交接被误报为客户流失**。线上实证：203 条流失流水里 61 个客户（约 30%）
当前已被其他成员以 add_way∈{201,202} 接手；流失统计数字（overview/日序列/
门店/成员排行）走官方 92132 `negative_feedback_cnt`，官方口径不含交接，不受影响。

## 方案 A（用户拍板）

- `/loss-detail` 按页（≤100 行、单次 IN 查询）判断：客户当前仍被**其他成员**
  以 add_way∈{201,202} 有效持有 → `loss_type="内部交接"`；否则维持「删除/拉黑」。
- 不改落库结构、不改流水行数、不改任何流失统计数字。
- 前端：内部交接用 `tag warning` 黄标区分，删除/拉黑保持 `tag danger`；
  空态文案同步；导出直接透出后端 loss_type。
- 已知近似（注释固化）：交接后又发生真实删除的历史行，按当前持有现状标注。

## 变更文件

- `app/routers/stats.py`：`ADD_WAY_TRANSFER = frozenset((201,202))` 常量 +
  `stat_loss_detail` 页内持有者查询 + `_is_handover` 标注
- `app/schemas.py`：`LossDetailItem` 口径注释更新
- `static/js/admin.js`：流失明细表格标签分色 + 空态文案；版本 v=20261204c
- `static/index.html`：版本升级
- `tests/test_loss_detail_handover_tag_qa.py`：H1~H7 专项回归

## QA（服务器 QA MySQL wecom_admin_qa_roleperm）

- H1 202 持有 → 内部交接 / H2 同成员 202 回流 → 删除/拉黑 / H3 无持有人 →
  删除/拉黑 / H4 add_way=1 持有 → 删除/拉黑 / H5 多个 201 持有人 → 内部交接 /
  H6 成员筛选不漂移 / H7 总量不变 —— **7/7 PASS**
- W44 存量回归 test_stats_new_caliber_qa.py —— **10/10 PASS**（stats.py 改动无副作用）

## 发布记录

| 项 | 值 |
|---|---|
| main commit | a6b0502（feat 99ead39） |
| release 目录 | releases/20261204-1450（base = 20261204-1100 cp -aL + 4 文件叠加） |
| 前端 v= | 20261204c |
| static diff | 仅 index.html + js/admin.js（与 20261204-1100 比对） |
| 回滚备份 | releases/backup_w46_20261204-1450.tar.gz（= 20261204-1100 整目录） |
| 实证 | RUNNING=0 → 切换 → 重启 PID 201736（14:52:33）；healthz 200；loss-detail 401 冒烟；v=20261204c；stderr 无 Traceback |
| 回滚方式 | `ln -sfn releases/20261204-1100 current` + 重启 |

## 排查过程留档（2026-12-04 上午）

- 排查脚本：`check_handover_loss.py` / `check_handover_loss2.py`（只读）
- 关键发现：`wecom_event` 事件表为空（事件通道无数据，流失流水全靠增量快照对比）；
  流水总量 203 << 官方流失总量 26047（流水表 11-25 才建 + 事件通道空，
  与「流失明细与 92132 不可互校」已知结论一致）
