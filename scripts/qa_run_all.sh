#!/bin/bash
# QA 一键回归：依次跑 tests/qa_*.py 并汇总（2026-12-08 质检后建立）
#
# 背景：项目无 CI、发布脚本不跑任何测试，46 个测试脚本全靠人工记得跑——
# 2026-12-08 质检发现的 P2-1（软删导出产物泄漏）若有回归用例早就能拦住。
#
# 用法（服务器上执行）::
#     SCRM_TEST_DATABASE_URL='mysql+pymysql://...' KEK_FILE=/tmp/msd_qa/.kek_test \
#       bash scripts/qa_run_all.sh
#     bash scripts/qa_run_all.sh qa_export      # 只跑文件名含 qa_export 的
#
# DSN **不硬编码**：从环境变量读（生产库凭据不入库）。未设置直接失败退出。
#
# 为什么不迁 pytest：43 个测试脚本里只有 10 个是真 pytest 测试（28 个 test_*.py
# 零 test_ 函数，都是脚本式 runner）。迁 pytest 投入产出比极低，故保留脚本式 + 本 runner。
set -uo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PY=${PYTHON:-$ROOT/venv/bin/python}
[ -x "$PY" ] || PY=$(command -v python3 || command -v python)
FILTER=${1:-}

if [ -z "${SCRM_TEST_DATABASE_URL:-}" ]; then
  echo "FATAL: 未设置 SCRM_TEST_DATABASE_URL（QA 库 DSN，禁止用 SQLite）"
  echo "  例：SCRM_TEST_DATABASE_URL='mysql+pymysql://user:pass@127.0.0.1:3306/db?charset=utf8mb4'"
  exit 2
fi

cd "$ROOT" || exit 2

pass=0
fail=0
known=0
failed_list=()
known_list=()
logdir=$(mktemp -d)

# 已知失效登记（tests/qa_known_fail.txt，一行一个脚本名，# 开头为注释）。
# 为什么需要：存量测试里有断言已过时的（如 SQLite 表数量期望 34 实际 60）。
# 若不区分，runner 每次都报 FAIL → 警报疲劳 → 门禁形同虚设。
# 登记后这些只提示、不计入失败；**修好一个就从表里删一个**，别让名单只增不减。
KNOWN_FILE=${QA_KNOWN_FAIL_FILE:-$ROOT/tests/qa_known_fail.txt}
declare -A KNOWN=()
if [ -f "$KNOWN_FILE" ]; then
  while IFS= read -r line; do
    line=${line%%#*}
    line=$(echo "$line" | tr -d '[:space:]')
    [ -n "$line" ] && KNOWN["$line"]=1
  done < "$KNOWN_FILE"
fi

echo "== QA 回归开始（python=$PY）"

# 前置：补 QA admin 账号。多个测试（qa_export_scale / qa_customers_refactor_regression）
# 直接 resolve_login_grants(db, admin)，缺账号会 AttributeError: 'NoneType' has no 'role'。
# 2026-12-08 实证：这是测试前置数据依赖，不是产品缺陷。
if [ -f tests/_seed_qa_admin.py ]; then
  printf '%-42s ' "_seed_qa_admin（前置）"
  if "$PY" tests/_seed_qa_admin.py > "$logdir/_seed.log" 2>&1; then
    echo "OK"
  else
    echo "WARN（seed 失败，后续依赖 admin 的测试可能失败）"
    tail -5 "$logdir/_seed.log"
  fi
fi

for f in tests/qa_*.py; do
  [ -e "$f" ] || continue
  name=$(basename "$f" .py)
  if [ -n "$FILTER" ] && [[ "$name" != *"$FILTER"* ]]; then
    continue
  fi
  log="$logdir/$name.log"
  printf '%-42s ' "$name"
  if "$PY" "$f" > "$log" 2>&1 \
     && ! grep -qE '^\s*\[FAIL\]|[1-9][0-9]* FAIL' "$log"; then
    echo "PASS"
    pass=$((pass + 1))
  elif [ -n "${KNOWN[$name]:-}" ]; then
    echo "KNOWN-FAIL（已登记，不计入）"
    known=$((known + 1)); known_list+=("$name")
  else
    echo "FAIL"
    fail=$((fail + 1)); failed_list+=("$name")
  fi
done

echo
echo "===== 汇总：$pass PASS / $fail FAIL / $known 已知失效 ====="
if [ "$known" -gt 0 ]; then
  echo "已知失效（见 tests/qa_known_fail.txt 登记原因）：${known_list[*]}"
fi
if [ "$fail" -gt 0 ]; then
  echo "新增失败：${failed_list[*]}"
  echo "日志目录：$logdir"
  for n in "${failed_list[@]}"; do
    echo "----- $n（末尾 15 行）-----"
    tail -15 "$logdir/$n.log"
  done
  exit 1
fi
rm -rf "$logdir"
exit 0
