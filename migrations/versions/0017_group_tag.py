# -*- coding: utf-8 -*-
"""group_tag: 客户群本地标签表（feat/v11-roadmap G-01）

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-01

说明：
- 企微群接口（externalcontact/groupchat/list|get）不返回任何标签字段，
  「群标签列」数据来源为本地人工维护（口径同门店映射/客户打标的本地维护模式）
- wecom_group_tag：chat_id + tag_name 唯一；PUT /groups/{chat_id}/tags
  整体替换（先删后插），同步引擎不写本表、不覆盖
- 新权限点 wecom:group:mark（代码登记 + 发布后 system_role_perm 补录 SQL），
  默认四角色：admin/ops_manager/store_leader/ops_specialist（与 customer:mark 同列）
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0017"
down_revision: Union[str, None] = "0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _cols():
    """每次返回全新 Column 对象（Column 附着 Table 后会被原地修改，不可复用）。"""
    return (
        sa.Column("id", sa.BIGINT, primary_key=True, autoincrement=True),
        sa.Column("chat_id", sa.String(length=64), nullable=False, comment="客户群 chat_id"),
        sa.Column("tag_name", sa.String(length=32), nullable=False, comment="标签名（展示级，不做字典约束）"),
        sa.Column("creator", sa.String(length=64), nullable=False, server_default="admin", comment="创建人"),
        sa.Column("create_time", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"), comment="记录创建时间"),
        sa.Column("updater", sa.String(length=64), nullable=False, server_default="admin", comment="更新人"),
        sa.Column("update_time", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"), comment="记录更新时间"),
    )


def upgrade() -> None:
    op.create_table(
        "wecom_group_tag",
        *_cols(),
        sa.UniqueConstraint("chat_id", "tag_name", name="uk_group_tag"),
        sa.Index("idx_group_tag_chat", "chat_id"),
        comment="客户群本地标签（chat_id+tag_name 唯一；本地维护，同步不覆盖）",
    )


def downgrade() -> None:
    op.drop_table("wecom_group_tag")
