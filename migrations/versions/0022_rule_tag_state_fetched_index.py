# -*- coding: utf-8 -*-
"""规则组标签表对齐 utf8mb4_unicode_ci，并给拉取时间加索引。

0021 建表只写了 utf8mb4，MySQL 8 默认落到 utf8mb4_0900_ai_ci。
客户主表是库默认的 utf8mb4_unicode_ci，两列直接比较会报 Illegal mix of collations，
同步任务就无法找出还没补过名称的客户。

Revision ID: 0022
Revises: 0021
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0022"
down_revision: Union[str, None] = "0021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_UNICODE = "utf8mb4_unicode_ci"
_MYSQL8_DEFAULT = "utf8mb4_0900_ai_ci"


def _convert(collation: str) -> None:
    bind = op.get_bind()
    if bind.dialect.name != "mysql":
        return
    for table in ("wecom_customer_rule_tag", "wecom_customer_rule_tag_state"):
        op.execute(
            f"ALTER TABLE `{table}` CONVERT TO CHARACTER SET utf8mb4 COLLATE {collation}"
        )


def upgrade() -> None:
    _convert(_UNICODE)
    op.create_index(
        "idx_crts_fetched",
        "wecom_customer_rule_tag_state",
        ["fetched_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_crts_fetched", table_name="wecom_customer_rule_tag_state")
    _convert(_MYSQL8_DEFAULT)
