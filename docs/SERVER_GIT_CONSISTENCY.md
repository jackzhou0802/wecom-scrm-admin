# 服务器与 Git 一致性说明

> 最后核对：2026-12-04 22:36（服务器 `releases/20261204-1710` vs git `main@8e3423e`）
> 核对方式：全量文件指纹比对（`md5sum`，两边统一 `tr -d '\r'` 归一化后再比）

## 结论速览

| 范围 | 状态 |
|---|---|
| **生产运行代码**（`app/` `static/` `wecom_client/` `alembic/` + 根入口 `run.py` / `run_event_worker.py` / `requirements.txt` / `alembic.ini`） | ✅ **完全一致**，不一致 0 / 缺失 0 / 多余 0 |
| `tests/` 测试资产 | ⚠️ **有意保留差异**，见下文 |
| `docs/` 发布文档 | ⚠️ 服务器缺 4 份（发布时未同步） |
| 服务器独有文件 | ✅ 已归档，服务器 `current` 内多余文件 = 0 |

**生产代码不需要动服务器。** 差异 100% 集中在测试与文档，不影响运行时行为。

---

## 一、服务器独有的测试资产（已归档，不入库）

2026-12-04 清理前，服务器 `current/` 内有 **157 个 git 不跟踪的文件**。按「测试脚本不进 git」的原则，
全部**移动**（不是删除）到归档目录，`current/` 已清空。

**归档位置**：`/opt/apps/wecom-admin/server-local/20261204-2235/`（`root:root 700`）

| 子目录 | 数量 | 大小 | 内容 |
|---|---|---|---|
| `tests-only/` | 43 | 704K | `test_w11` ~ `test_w37` 系列脚本、`test_role_perm.py`、`test_moment_*.py`、QA 报告 txt/log |
| `qa_logs/` | 108 | 1.5M | `tests/qa_logs/` 下的运行日志、`w10_bench/` 压测日志 |
| `bak/` | 5 | 692K | `app/main.py.bak-20261203-2340`、`app/routers/oper_log.py.bak-20261203-2330`、`app/sync/member_oper_log.py.bak-20261203-2310`、`static/index.html.bak-20261203-2330`、`static/js/admin.js.bak-20261203-2330` |
| `data/` | 1 | 0 | `data/scrm.db`（**0 字节空文件**，生产代码与 `.env` 均未引用） |

**校验记录**：移动前记录 157 个文件 md5，移动后逐一复校 → **一致 157 / 不一致 0 / 未找到 0**；
原位置残留检查 → **0**。服务器文件总数 411 → 254。

**回滚方式**（如需把文件放回 `current`）：

```bash
ARCH=/opt/apps/wecom-admin/server-local/20261204-2235
C=$(readlink -f /opt/apps/wecom-admin/current)
# 例：恢复全部测试脚本
cd "$ARCH/tests-only" && find . -type f -exec cp --parents {} "$C/" \;
```

**移动前完整备份**（双保险）：`/backup/wecom-admin/pre-cleanup/`
- `tests-dirty-20261204-223416.tar.gz`（604K，222 条目）
- `bak-files-20261204-223416.tar.gz`（168K，6 条目）

**为什么这些文件不入 git**：属于服务器上独立演化的 QA 脚本与运行产物，无 CI 消费、无生产引用
（已 grep 验证 `app/` `run.py` `run_event_worker.py` 均不引用 `tests/` 与 `scrm.db`）。
入库会污染仓库并引入大量一次性产物。

---

## 二、29 个「服务器更新」的测试文件（保留差异，勿覆盖）

`tests/` 下有 29 个文件两边都有但内容不同。**方向是服务器更新，不是落后。**

| 文件 | git 行数 | 服务器行数 | 差 |
|---|---|---|---|
| `tests/test_w8_stats.py` | 1414 | 1708 | +294 |
| `tests/test_w6_groups.py` | 1147 | 1247 | +100 |
| `tests/test_w5_tags.py` | 1008 | 1051 | +43 |
| `tests/test_w5_qa.py` | 1202 | 1221 | +19 |
| `tests/test_w8_qa.py` | 1326 | 1342 | +16 |
| `tests/test_wecom_config.py` | 738 | 751 | +13 |
| `tests/test_w3_qa.py` | 806 | 815 | +9 |
| `tests/test_w10_delta.py` | 426 | 433 | +7 |
| `tests/test_w10_mysql.py` | 736 | 743 | +7 |
| `tests/test_w1_qa.py` | 879 | 886 | +7 |
| `tests/test_w7_msg.py` / `test_w9_transfers.py` / `test_wecom_sync.py` | — | — | +1 each |
| `tests/test_w10_mysql_eng.py` | 433 | 430 | −3（git 更新） |
| `README.md` | 575 | 526 | −49（git 更新） |
| `.gitignore` | 9 | 10 | +1（服务器多 `.pytest_cache/`） |
| 其余 11 个 `qa_*.txt` / `qa_logs/w10_bench/bench_report.json` | — | — | 内容不同 |

**这些不是脏代码。** 抽样 `tests/test_w8_stats.py` 的服务器版本包含真实线上缺陷的回归覆盖：

- **「整库错位一天」缺陷**（2026-11-26 线上）：时间范围 `[start_time, end_time]` 是**闭区间**，
  窗口 `[d0 0点, d0+1 0点]` 会同时返回 d0 与 d0+1 两天；引擎必须按行内 `stat_time` 只取目标日行，
  否则边界次日行会覆盖当日真实值。
- **单成员调用语义**（2026-11-27 实测）：逐成员单查（101 成员 → 101 次出站），
  官方多 `userid` 为总体聚合且行内无 `userid` 字段。
- **连续失败熔断**：单成员失败记 partial，连续失败中止剩余成员。
- **MySQL-only 约束**（2026-11-27）：本地 sqlite 兜底已移除，进程内 unit 导入 `app.db` 前
  必须显式注入测试方言连接串。

服务器 `mtime = 2026-12-04 17:09`（本次发布时刻），本地工作区也 ≠ 服务器，
说明是**服务器上独立演化**的一版，不是从任何本地拷贝过去的。

> ⚠️ **不要用 git 版本覆盖服务器的 `tests/`。** 会丢失上述缺陷回归覆盖。
> 若要统一，应反向把服务器版本提交进 git（需先补齐依赖才能跑通，见「已知限制」）。

---

## 三、服务器缺失的 9 个 git 文件

发布 `releases/20261204-1710` 时未同步以下文件（`tests/` 目录服务器 66 个 vs git 70 个）：

| 文件 | git 最后提交 |
|---|---|
| `DEPLOY_LEDGER.md` | `8e3423e` 2026-12-04 |
| `docs/RELEASE_POLICY.md` | `c5b2f1d` 2026-12-04 |
| `docs/RELEASE_2026-12-03_operalert_rule_store_filter.md` | `a1bc6b8` 2026-12-03 |
| `docs/RELEASE_2026-12-04_loss_detail_handover_tag.md` | — |
| `docs/RELEASE_2026-12-04_operlog_alert_day_store_ho.md` | — |
| `tests/test_loss_detail_handover_tag_qa.py` | `99ead39` 2026-12-04 |
| `tests/test_operlog_store_ho_qa.py` | — |
| `tests/test_stats_new_caliber_qa.py` | — |
| `tests/w10_sim/qa_idempotency_verify.py` | `d66b53e` 2026-12-03 |

均为文档与测试，**不影响生产运行**。下次发布时随包同步即可。

---

## 四、核对方法（复现）

```bash
# 1) git 侧指纹（必须 tr -d '\r' 归一化）
git ls-tree -r --name-only main > /tmp/f.txt
while IFS= read -r f; do
  printf '%s  %s\n' "$(git show "main:$f" | tr -d '\r' | md5sum | cut -d' ' -f1)" "$f"
done < /tmp/f.txt > /tmp/git_md5.txt

# 2) 服务器侧指纹（current 是 symlink，必须先 readlink -f）
C=$(readlink -f /opt/apps/wecom-admin/current)
cd "$C" && find . -type f -not -path './.git/*' -not -name '*.pyc' \
  -not -path '*/__pycache__/*' | sed 's|^\./||' | sort |
  while IFS= read -r f; do
    printf '%s  %s\n' "$(tr -d '\r' < "$f" | md5sum | cut -d' ' -f1)" "$f"
  done > /tmp/srv_md5.txt
```

### 两个必须记住的坑

**1. `current` 是 symlink，`find` 默认不跟随。** 直接 `find /opt/apps/wecom-admin/current` 会返回
0 个文件——曾误判为「服务器是空的」。必须先 `readlink -f`。

**2. 本地 `core.autocrlf=true`，工作区是 CRLF，服务器是 LF。** 直接比 md5 会 14/14 全不一致。
必须 `tr -d '\r'` 后再比。这不代表代码有差异。

---

## 五、已知限制

- 本机（Windows）**无 Python 依赖**（`pip list` 只有 pip，系统 Python312 无 fastapi/pytest），
  `tests/test_*_qa.py` **一个都跑不了**。本次一致性核对是纯静态指纹比对，不含测试执行。
- 这些测试文件是**脚本式**的（文件名 `test_*.py` 但无 `def test_`，靠 `if __name__ == "__main__"`）。
  误跑 `pytest tests/` 会得到 0 用例 + 一堆 import 副作用。
- 仓库**无 CI**，`requirements.txt` 里也没有 pytest。
