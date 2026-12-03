# -*- coding: utf-8 -*-
"""规则组标签名称目录：一种 st 标签一行，而不是每个客户一行。

Revision ID: 0023
Revises: 0022
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0023"
down_revision: Union[str, None] = "0022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE_KW = dict(mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci")


def upgrade() -> None:
    op.create_table(
        "wecom_rule_tag_name",
        sa.Column("tag_id", sa.String(64), primary_key=True, comment="规则组标签 id（st…）"),
        sa.Column("tag_name", sa.String(128), nullable=True, comment="规则组标签名称；空表示尚未取到"),
        sa.Column("sample_external_userid", sa.String(64), nullable=True, comment="一个带有该标签的客户"),
        sa.Column("fetched_at", sa.DateTime, nullable=True, comment="最近一次尝试取名称的时间"),
        comment="规则组标签名称目录（st 标签 id → 名称）",
        **_TABLE_KW,
    )
    op.create_table(
        "wecom_rule_tag_scan",
        sa.Column("id", sa.Integer, primary_key=True, comment="固定为 1"),
        sa.Column("scanned_at", sa.DateTime, nullable=True, comment="最近一次扫完跟进关系标签 id 的时间"),
        comment="规则组标签 id 扫描标记",
        **_TABLE_KW,
    )


def downgrade() -> None:
    op.drop_table("wecom_rule_tag_scan")
    op.drop_table("wecom_rule_tag_name")
