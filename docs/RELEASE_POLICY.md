# 发布策略与协作要求（所有人必读）

> 生效日期：2026-12-04。适用范围：wecom-scrm-admin 仓库 + 线上服务器 172.29.107.83（/opt/apps/wecom-admin）。
> **协作模式：单人多机开发**（同一人在多台电脑上提交分支）。风险不是和别人冲突，而是**和另一台电脑上的自己冲突**、以及改完没推就换机器导致漏发。

## 〇、单人多机铁律（最重要，就两条）

**GitHub 是唯一真相源，本地只是缓存。任何时刻以 `origin/main` 为准。**

1. **开工必拉**：坐下第一件事 `git fetch origin && git status`。
   - 有未推送的本地分支 → 先 `git pull --rebase origin <分支名>`。
   - main 落后 → `git pull --rebase origin main`（或切分支后再拉）。
   - **`git status` 不干净（有未提交改动）不许开始新工作**——先想清楚这些改动属于哪个分支：提交上去，或 `git stash`（stash 超过 1 天必丢，别依赖）。
2. **收工必推**：离开电脑前 `git add -A && git commit && git push`——**哪怕是半成品**，推到自己的 feat/ 分支上（commit 信息可标 `WIP:`）。
   - **不许留未推送的提交过夜**。换机器/隔天再改，新电脑 pull 下来接着干。
   - 这条也保证：**发布在任何一台电脑做都行**，因为发布的前提（main 最新）永远成立。

**同一分支禁止两台电脑同时改**。典型的自冲突：A 机改了没推，B 机也改了还推了 → A 机 push 被拒、rebase 时自己跟自己打架。守着「收工必推」就不会发生。

**每天开工 30 秒自检**（合并了第五节）：
```bash
git fetch origin && git status          # 干净且最新才开工
git log --oneline origin/main -3        # main 有没有昨天没发布的
cat DEPLOY_LEDGER.md | head -5          # 最新发布记录对照
```

## 一、Git 分支模型（防代码冲突）

### 1.1 分支规则

| 分支 | 用途 | 规则 |
|---|---|---|
| `main` | 可发布基线 | **始终与线上保持一致**（或明确领先且已记录待发布项）。只接受功能分支合入，禁止直接 push main 改业务代码 |
| `feat/<主题>` | 新功能 | 生命周期 **≤ 3 天**，超期必须先 rebase main 再继续 |
| `fix/<主题>` | 缺陷修复 | 同上 |
| `docs/<主题>` | 纯文档 | 同上 |

- 分支命名用简短英文，例：`feat/operlog-store-filter`、`fix/healthz-timeout`。
- **一台电脑一个功能分支**：跨机器切换时先收工推送（见第〇节）。不要在两台电脑上打开同一个分支各改各的。

### 1.2 合并前必做（防冲突三板斧）

1. `git fetch origin && git log --oneline origin/main -5` —— 看 main 是否有别人新提交。
2. 有新提交 → 先把 main 合入自己的分支解决冲突（`git merge origin/main`），**在分支上解决，不在 main 上试**。
3. 合并回 main 用 **no-ff merge**（保留功能边界，方便整体回滚），合并信息写功能主题。

### 1.3 提交规范

- 格式：`类型: 一句话说明`，类型 ∈ feat / fix / docs / test / refactor。
- 一次 commit 只做一件事。发布说明文档（见第三节）与功能代码**同一个分支提交**，不允许代码合了文档没合。

## 二、发布台账（防漏发布——核心机制）

仓库根目录维护 **`DEPLOY_LEDGER.md`（发布台账）**，每发布一次追加一行：

```
| 日期 | main commit | release 目录 | 前端 v= | 验证 | 操作人 |
```

**「漏发布」检查法（每次 push 完 main 后 30 秒做完）：**
1. `git log --oneline origin/main -3` 找到最新功能 commit。
2. 对照 `DEPLOY_LEDGER.md` 最新一行：main commit 不在台账里 = **有代码没发布**。
3. 线上核对命令（服务器本地执行）：
   `curl -s http://127.0.0.1:8000/static/index.html | grep -o 'v=2026[0-9a-z]*' | head -1`
   输出的版本号必须 == main 中 `static/index.html` 的版本号。不一致 = 静态没发或发错。

**前端版本号强制 bump**：每次改 `static/` 下任何文件，`index.html` 的 `?v=` 必须递增（格式 `YYYYMMDD+字母`，同日多次发布字母递增：a→b→c…）。两个人同天都发 = 后发的字母必须更大。**不改版本号 = 用户浏览器缓存旧文件 = 白发**。

## 三、发布流程（固化 7 步，缺一不可）

**发布前提**：功能已合入 main 并 push；已写 `docs/RELEASE_日期_主题.md` 发布说明（含：叠加文件清单、部署步骤、验收清单）。**谁合并谁发布**，不代发。

> ⚠️ 重启需用户/负责人当次明确授权；发布窗口避开整点定时任务（02/06/10/14/18/22 前后 10 分钟）。

1. **现场核实**：`readlink current`（每次发布前重新看，并行会话可能已换 release）；`systemctl is-active`；查 `wecom_sync_task` 无 `status='running'`（SQL 走 heredoc）。
2. **防并行发布**：单人多机模式下，**同一时间只在一台电脑上发布**；发布前 `git fetch` 确认 main 就是自己刚推的那个 commit。发布过程（build→install→重启）不要中途换机器。
3. **构建 release**：
   - `sudo mkdir -p releases/<新目录名> && sudo cp -aL current/. releases/<新目录名>/`——**必须 `-aL`**（`cp -a` 不解引用软链，会做出指向旧 release 的假目录）。
   - 清 `__pycache__`；确认属主 `svc-wecom`。
4. **叠加发布件**：
   - 暂存文件放**独立子目录**（如 `/tmp/w<编号>_install/`），**禁止用 `/tmp/index.html` 这类通用文件名**——会被其他用途的同名文件覆盖（12-04 事故根源）。
   - `sudo install -o svc-wecom -g svc-wecom -m 644 <暂存> <目标>` 逐文件安装。
   - **md5 基准用本地暂存文件**：本地 `md5sum` 与服务器 `md5sum` 输出对照，禁止服务器 `/tmp` 自比自（基线覆盖事故教训）。
5. **static 四道门**（改了 static 才需要）：`node --check` → 整文件加载冒烟（ERRS 为空）→ 交互回归 → 线上拉回归一比对（零「服务器独有」文件）。发布前先备份 tarball。
6. **切换 + 重启 + 验证**：`ln -sfn` 切 current → 授权后 `systemctl restart` → 验证：`is-active`、healthz 200（**服务器本地 curl 127.0.0.1**，外部 curl 会被网关劫持）、新 PID、static `v=` 已变、关键 API 返回 401（路由挂载正常）、`logs/stderr.log` 无 Traceback。
7. **记账**：更新 `DEPLOY_LEDGER.md` 并 push；发布说明文档标记「已部署」。

**回滚预案**（发布前必须先备份）：`sudo tar czf releases/backup_<编号>.tar.gz -C <旧release> <变更文件>`；出问题 `ln -sfn releases/<旧目录> current` + 重启。

## 四、特别事项（违反 = 事故）

1. **迁移**：在**新 release 目录内**执行 `alembic upgrade head`；业务库迁移带锁保护（`lock_wait_timeout` 调短，拿不到锁就退出）；确认无 running 任务后再做。
2. **禁止整树解包**：`git archive` 必须限定路径（`app migrations docs`）或 `':(exclude)static'`——后端仓库旧版 static 曾整树冲掉线上样式。
3. **env 变更**：先备份（`conf/.env.bak_<用途>_<日期>`），改完 diff 确认；涉及增量暂停的必须在收尾时恢复并重启生效（进程只在启动时读 env）。
4. **权限点**：新增 `system_role_perm` 记录须在**重启后**补录。
5. **测试**：一律服务器 QA MySQL（`wecom_admin_qa_roleperm`），禁止 SQLite；测试编号先 `ls tests/` 防撞号。
6. **CRLF**：Windows 开发的发布件先 `tr -d '\r'` 规整为 LF 再上服务器；比 CR 用 `tr -cd '\r' | wc -c`。
7. **敏感信息**：密码/token 不进 git、不进对话；`.env` 永不入库。

## 五、每日自检（30 秒）

- `git pull origin main`——开工先同步，别基于旧 main 开发。
- 台账最新行的 commit == `origin/main` HEAD？不一致就问发布人（或认领发布）。
- 服务器 `readlink current` 指向台账最新 release？

---
*本策略由 2026-12-04 发布事故复盘产生。修改本文件须走 `docs/` 分支 + PR。*
