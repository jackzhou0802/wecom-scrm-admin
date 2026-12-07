#!/bin/bash
# 发布阶段 2：切换 current + 重启 + 冒烟验证
# 用法（服务器上执行，需 sudo + 用户当次授权重启）：
#   sudo -n bash /tmp/deploy_stage2.sh <REL_NAME>
set -euo pipefail

APP=/opt/apps/wecom-admin
REL_NAME=${1:?usage: deploy_stage2.sh <REL_NAME>}
REL_DIR=$APP/releases/$REL_NAME
[ -d "$REL_DIR" ] || { echo "FATAL: $REL_DIR not found (run stage1 first)"; exit 1; }

echo "== switch current -> $REL_NAME"
sudo -n ln -sfn "$REL_DIR" "$APP/current"
readlink -f "$APP/current"

echo "== restart"
sudo -n systemctl restart wecom-admin
sleep 6
sudo -n systemctl is-active wecom-admin
echo "PID=$(sudo -n systemctl show -p MainPID --value wecom-admin)"
echo "STARTED=$(sudo -n systemctl show -p ActiveEnterTimestamp --value wecom-admin)"

echo "== healthz (server-local curl only)"
curl -s -o /dev/null -w "healthz=%{http_code}\n" http://127.0.0.1:8000/healthz

echo "== auth guard (expect 401)"
curl -s -o /dev/null -w "auth_me=%{http_code}\n" http://127.0.0.1:8000/api/v1/auth/me

echo "== static assets"
for u in $(grep -oE '(css|js)/[a-z0-9._-]+\?v=[0-9a-z]+' "$REL_DIR/static/index.html" | sed 's|^|/static/|'); do
  printf "%-44s %s\n" "$u" "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:8000$u")"
done

echo "== served version tags"
curl -s http://127.0.0.1:8000/static/index.html | grep -n '?v=' || true

echo "== stderr Traceback count (expect 0)"
LOG=$APP/logs/stderr.log
sudo -n tail -n 120 "$LOG" | grep -c Traceback || true
sudo -n tail -n 8 "$LOG"

echo "== scheduler registrations"
sudo -n tail -n 200 "$LOG" | grep -c 'Added job' || true

echo "== STAGE2 DONE"
