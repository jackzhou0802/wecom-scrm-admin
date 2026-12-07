# 发布脚本（两阶段）

配合 `docs/RELEASE_POLICY.md` 第三节「标准部署 SOP」使用。**这两个脚本只做机器活儿，SOP 里的门禁（分支、自验证、合并、记账）不能跳。**

## 完整一次发布

```bash
# ── 阶段 A：分支 ──────────────────────────────────
git fetch origin && git pull --rebase origin main
git checkout -b fix/<主题>
# …改代码，自验证（node --check / 三档无头截图 / QA MySQL 测试）…
git add -A && git commit -m "fix: …" && git push -u origin fix/<主题>

# ── 阶段 C：合并 ──────────────────────────────────
git checkout main && git pull --rebase origin main
git merge --ff-only fix/<主题> && git push origin main

# ── 阶段 D：发布 ──────────────────────────────────
# 1) 本地暂存：CRLF -> LF，算 md5 清单
mkdir -p .stage/static/css .stage/static/js
for f in static/index.html static/css/admin.css static/js/admin.js static/js/alert-board.js; do
  sed 's/\r$//' "$f" > "../../.stage/$f"
done
( cd ../../.stage && md5sum static/index.html static/css/*.css static/js/*.js > w47.md5 && tar -cf w47-static.tar static )
scp ../../.stage/w47-static.tar ../../.stage/w47.md5 user@host:/tmp/
scp scripts/deploy/deploy_stage1.sh scripts/deploy/deploy_stage2.sh user@host:/tmp/
# 注意：脚本从 Windows 传过去先 sed -i 's/\r$//'（或本地先转好）

# 2) stage1：构建 + md5 对照 + 备份 + RUNNING 守卫（不改线上）
ssh user@host "sudo -n bash /tmp/deploy_stage1.sh 20261207-1056 /tmp/w47-static.tar /tmp/w47.md5"

# 3) stage2：切换 + 重启（需用户当次授权）+ 冒烟
ssh user@host "sudo -n bash /tmp/deploy_stage2.sh 20261207-1056"

# 4) 记账：DEPLOY_LEDGER.md + docs/RELEASE_*.md + .workbuddy/memory/YYYY-MM-DD.md
```

## 回滚

```bash
ssh user@host "sudo -n ln -sfn /opt/apps/wecom-admin/releases/<上一版> /opt/apps/wecom-admin/current && sudo -n systemctl restart wecom-admin"
```

## 已知坑

- **发布窗口**：避开 02/06/10/14/18/22 整点前后 10 分钟（客户增量同步）。
- **md5 基准**必须是本地暂存（LF 版），不能在服务器 `/tmp` 自比自。
- **`cp -aL`**：少 `L` 会做出指向旧 release 的软链假目录。
- **鉴权冒烟**用 `/api/v1/auth/me`（真实存在，返 401）。随手挑的路由返 404 说明路径写错，不能当通过。
- **`grep -c $'\r'` 在 Git Bash 不可信**，用 `wc -c` 转换前后差值判断 CRLF 是否清干净。
