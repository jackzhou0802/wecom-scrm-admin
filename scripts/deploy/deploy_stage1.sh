#!/bin/bash
# 发布阶段 1：构建新 release + md5 对照 + 备份 + RUNNING 守卫（不动线上）
# 用法（服务器上执行，需 sudo）：
#   sudo -n bash /tmp/deploy_stage1.sh <REL_NAME> [TARBALL] [MD5LIST]
#   REL_NAME  新 release 目录名，如 20261207-1056
#   TARBALL   叠加包路径（相对 release 根解包），如 /tmp/w47-static.tar；无叠加可省略传 ""
#   MD5LIST   md5 清单文件（格式 "<md5>  static/xxx"，路径相对 release 根），用于精确比对
# 例：
#   sudo -n bash /tmp/deploy_stage1.sh 20261207-1056 /tmp/w47-static.tar /tmp/w47.md5
set -euo pipefail

APP=/opt/apps/wecom-admin
REL_NAME=${1:?usage: deploy_stage1.sh <REL_NAME> [TARBALL] [MD5LIST]}
TARBALL=${2:-}
MD5LIST=${3:-}
REL=$APP/releases/$REL_NAME
BASE=$(readlink -f "$APP/current")

echo "== base release: $BASE"
[ -d "$BASE" ] || { echo "FATAL: base not found"; exit 1; }

echo "== build $REL"
sudo -n rm -rf "$REL"
sudo -n mkdir -p "$REL"
sudo -n cp -aL "$BASE/." "$REL/"

if [ -n "$TARBALL" ]; then
  echo "== overlay $TARBALL"
  [ -f "$TARBALL" ] || { echo "FATAL: tarball missing"; exit 1; }
  sudo -n tar xf "$TARBALL" -C "$REL"
fi

sudo -n find "$REL" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
sudo -n chown -R svc-wecom:svc-wecom "$REL"

if [ -n "$MD5LIST" ]; then
  echo "== md5 verify vs local stage baseline"
  [ -f "$MD5LIST" ] || { echo "FATAL: md5list missing"; exit 1; }
  ( cd "$REL" && md5sum -c "$MD5LIST" ) || { echo "FATAL: md5 mismatch"; exit 1; }
fi

echo "== front-end version tags"
grep -n '?v=' "$REL/static/index.html" || true

# 语法门禁（零依赖）：生产 venv 未装 ruff/flake8，只有 compileall 是可靠的硬闸。
# 能抓出语法/缩进错误——2026-12-08 质检发现 40 处 F401、10 处 F841 都属"能编译但有隐患"，
# 那些由提交侧 pre-commit 的 ruff 拦；这里只保证「能编译」这一最低底线。
echo "== syntax gate (compileall)"
sudo -n "$APP/venv/bin/python" -m compileall -q "$REL/app" "$REL/wecom_client" \
  "$REL/migrations" "$REL/scripts" > /tmp/stage1_compile.log 2>&1 \
  || { echo "FATAL: 语法检查未通过，release 未切换"; tail -30 /tmp/stage1_compile.log; exit 1; }
sudo -n find "$REL" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
echo "compileall OK"

echo "== backup old release"
sudo -n tar czf "$APP/backup_$(echo "$REL_NAME" | tr -d ':')".tar.gz -C "$APP/releases" "$(basename "$BASE")"
ls -lh "$APP"/backup_*.tar.gz | tail -1

echo "== RUNNING guard"
cd "$APP"
sudo -n bash -c 'set -a && source conf/.env && set +a && venv/bin/python -c "
import os, pymysql
from urllib.parse import urlparse
u = urlparse(os.environ[\"DATABASE_URL\"].replace(\"mysql+pymysql://\", \"mysql://\"))
c = pymysql.connect(host=u.hostname, port=u.port or 3306, user=u.username, password=u.password, database=u.path.lstrip(\"/\"))
cur = c.cursor(); cur.execute(\"select count(*) from wecom_sync_task where status=%s\", (\"running\",))
n = cur.fetchone()[0]; print(\"RUNNING=\", n)
assert n == 0, \"sync task running, abort\"
"'

echo "== STAGE1 OK -> $REL (ready to switch)"
