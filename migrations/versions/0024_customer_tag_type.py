# -*- coding: utf-8 -*-
"""客户标签表加 tag_type 列：个人标签（type=2）与规则组标签（type=3）同表共存。

Revision ID: 0024
Revises: 0023

W43：个人标签只在 92114 客户详情里出现（无 tag_id），与规则组标签同一次读取
即可带出，共用落库表，用 tag_type 区分；group_name 转为存个人标签分组名。
执行时点线上表已清空（62 万企业标签副本行已删除），加列瞬间完成、无锁风险。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0024"
down_revision: Union[str, None] = "0023"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "wecom_customer_rule_tag",
        sa.Column("tag_type", sa.Integer, nullable=False, server_default="3",
                  comment="2 个人标签 / 3 规则组标签"),
    )
    op.alter_column(
        "wecom_customer_rule_tag", "group_name",
        existing_type=sa.String(128),
        comment="个人标签分组名（tag_type=2）；规则组标签为空",
    )
    op.alter_column(
        "wecom_customer_rule_tag", "tag_name",
        existing_type=sa.String(128),
        comment="标签名称（92114 tags[].tag_name）",
    )


def downgrade() -> None:
    op.drop_column("wecom_customer_rule_tag", "tag_type")
