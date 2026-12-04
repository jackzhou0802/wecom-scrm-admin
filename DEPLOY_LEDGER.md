# 发布台账（DEPLOY_LEDGER）

> 用法见 docs/RELEASE_POLICY.md 第二节。**每发布一次追加一行，最新在上。**
> 「漏发布」检查：main 最新功能 commit 是否出现在本表；线上 static v= 是否 == main 中 index.html 的 v=。

| 日期 | main commit | release 目录 | 前端 v= | 验证 | 操作人 |
|---|---|---|---|---|---|
| 2026-12-04 | a6b0502（99ead39 feat/loss-detail-handover-tag） | releases/20261204-1450 | 20261204c | healthz 200 / loss-detail 401 / static diff 仅 index.html+admin.js / QA MySQL 交接标注 7/7 + 新增口径 10/10 PASS / stderr 无异常 / RUNNING=0 | 小周 |
| 2026-12-04 | bcc3253（abc4960 feat/new-contact-local-caliber） | releases/20261204-1100 | 20261204b | healthz 200 / stats 六端点 401 / QA MySQL 10/10 PASS / stderr 无异常 / RUNNING=0 | 小周 |
| 2026-12-04 | 41f33c3 | releases/20261204-0955 | 20261204a | healthz 200 / oper-log 六端点 401 / stderr 无异常 / RUNNING=0 | 小周 |
| 2026-12-03 | （本地分支发布，未经 GitHub main） | releases/20261203-1710 | 20261203n | healthz 200 | 前会话 |

## 待发布（合并入 main 但未上线的 commit）

（无。若有，在此列出 commit + 功能名，发布后移入上表。）
