# -*- coding: utf-8 -*-
"""一次性迁移文件生成器（本轮无真实 MySQL，用 Alembic autogenerate 渲染替代）。

用法（项目根）：  PYTHONPATH=. python scripts/_gen_migrations.py

原理：不连库，直接用 SQLAlchemy metadata -> Alembic CreateTableOp/CreateIndexOp ->
render_python_code 生成「等价于 autogenerate 对 MySQL 生成」的迁移文件内容，
再把 BigIntPK 的 with_variant 清理为 sa.BigInteger()（迁移只跑 MySQL，无需 sqlite 变体）。

产出：
  migrations/versions/0001_w1_w10_baseline.py   （28 张既有表 baseline）
  migrations/versions/0002_chatarchive_6_tables.py（会话存档 6 张新表）
"""
import os
from pathlib import Path

from alembic.autogenerate import render_python_code
from alembic.operations import ops

from app.db import Base
import app.models  # noqa: F401  注册全部 34 张表

BASE_DIR = Path(__file__).resolve().parent.parent
VERSIONS_DIR = BASE_DIR / "migrations" / "versions"

# 会话存档 6 张新表（其余 28 张归 baseline）
CHATARCHIVE_TABLES = {
    "wecom_chat_archive_config",
    "wecom_chat_archive_member",
    "wecom_chat_archive_msg",
    "wecom_chat_archive_cursor",
    "wecom_chat_archive_stat_daily",
    "wecom_chat_archive_deadletter",
}


def _clean(source: str) -> str:
    """清理渲染产物：BigIntPK 的 with_variant -> sa.BigInteger()（迁移只跑 MySQL）。"""
    return source.replace(
        "sa.BigInteger().with_variant(sa.Integer(), 'sqlite')",
        "sa.BigInteger()",
    )


def _render_ops(table_names: list) -> tuple:
    """为给定表集合渲染 (upgrade_code, downgrade_code)。"""
    tables = [Base.metadata.tables[n] for n in table_names]
    up = ops.UpgradeOps(ops=[])
    # 先建表（含唯一约束/主键），再建普通索引（与 autogenerate 同序）
    for table in tables:
        up.ops.append(ops.CreateTableOp.from_table(table))
    for table in tables:
        for idx in sorted(table.indexes, key=lambda i: i.name or ""):
            up.ops.append(ops.CreateIndexOp.from_index(idx))

    # 降级：倒序 drop_table（MySQL DROP TABLE 自动连带索引）
    down = ops.DowngradeOps(ops=[
        ops.DropTableOp(table_name=table.name) for table in reversed(tables)
    ])

    upgrade_code = _clean(render_python_code(up))
    downgrade_code = _clean(render_python_code(down))
    return upgrade_code, downgrade_code


def _write_migration(filename: str, revision: str, down_revision: str,
                     message: str, upgrade_code: str, downgrade_code: str) -> None:
    """按固定模板写出迁移文件（中文 docstring + 手工组装的 revision 头）。"""
    content = f'''# -*- coding: utf-8 -*-
"""{message}

Revision ID: {revision}
Revises: {down_revision}
Create Date: 由 scripts/_gen_migrations.py 生成（本轮无真实 MySQL，用 autogenerate 渲染等价产物）

说明：本迁移只跑 MySQL（SQLite 本地开发由 app.db.init_tables 的 create_all 兜底），
故 BigIntPK 已清理为 sa.BigInteger()；时间戳 server_default 统一 sa.text('CURRENT_TIMESTAMP')。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "{revision}"
down_revision: Union[str, None] = {repr(down_revision) if down_revision else "None"}
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
{upgrade_code}


def downgrade() -> None:
{downgrade_code}
'''
    target = VERSIONS_DIR / filename
    target.write_text(content, encoding="utf-8")
    print(f"已生成 {target.relative_to(BASE_DIR)} ({len(content)} 字节)")


def main() -> None:
    all_names = sorted(Base.metadata.tables)
    baseline_names = [n for n in all_names if n not in CHATARCHIVE_TABLES]
    chatarchive_names = [n for n in all_names if n in CHATARCHIVE_TABLES]
    print(f"baseline {len(baseline_names)} 表，chatarchive {len(chatarchive_names)} 表")

    VERSIONS_DIR.mkdir(parents=True, exist_ok=True)

    up1, down1 = _render_ops(baseline_names)
    _write_migration(
        "0001_w1_w10_baseline.py", "0001", None,
        "baseline: W1-W10 既有 28 张业务表（MySQL 基线）",
        up1, down1,
    )

    up2, down2 = _render_ops(chatarchive_names)
    _write_migration(
        "0002_chatarchive_6_tables.py", "0002", "0001",
        "chatarchive: 会话内容存档 6 张新表",
        up2, down2,
    )


if __name__ == "__main__":
    main()
