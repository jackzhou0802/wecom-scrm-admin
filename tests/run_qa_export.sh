#!/usr/bin/env bash
# 异步导出中心 QA 冒烟执行器（服务器 /tmp 执行，需 sudo -n bash 整跑）
set -euo pipefail

QA_DIR=/tmp/msd_qa/wecom-admin-export
VENV=/opt/apps/wecom-admin/venv/bin/python
export SCRM_TEST_DATABASE_URL="mysql+pymysql://wecom_admin:f7e17aa630f6467bfd6fef4e9f307068@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4"

cd "$QA_DIR"

echo "=== ⓪ 载入 conf/.env（KEK 等）==="
set -a; . /opt/apps/wecom-admin/conf/.env; set +a
export DATABASE_URL="$SCRM_TEST_DATABASE_URL"

echo ""
echo "=== ① alembic upgrade head（QA 库）==="
"$VENV" -m alembic upgrade head 2>&1 | tail -8

echo ""
echo "=== ② 造 QA admin 账号 ==="
"$VENV" /tmp/_seed_qa_admin.py

echo ""
echo "=== ③ 跑导出中心 QA 冒烟 ==="
export SCRM_EXPORT_DIR=/tmp/msd_qa/export_files
mkdir -p "$SCRM_EXPORT_DIR"
"$VENV" tests/qa_export_center.py
