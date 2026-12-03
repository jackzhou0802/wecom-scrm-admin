# -*- coding: utf-8 -*-
"""feat: 客户规则组标签落库表（W41，「先落库、页面读库」架构）

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-02（客户列表/详情规则组标签展示）

背景（2026-12-02 产品裁决）：
- 页面只展示规则组标签（92114 type=3），个人标签（type=2）不展示。
- 批量接口 92994 官方明示不返回个人标签，规则组标签仅单客户接口 92114 可取；
  逐客户全量同步（42.7 万）受 10 QPS 共享限流约束不可行，故采用「惰性落库」：
  详情/列表访问时对缺失或超过 TTL（SCRM_RULE_TAG_TTL_DAYS，默认 7 天）的客户
  后台拉 92114 回写，页面一律读库（毫秒级返回，首屏永不阻塞）。

两张表：
1. wecom_customer_rule_tag —— 标签行（external_userid / follow_userid /
   group_name / tag_name / fetched_at），整客户删除重插式刷新，
   idx_crt_external 支撑按客户批量读；
2. wecom_customer_rule_tag_state —— 每客户一行的拉取状态（fetched_at /
   tag_count），承载 TTL 判定；空结果（无规则组标签）只写 state 不插标签行，
   避免无标签客户被反复刷新。

只新增表；downgrade 删除两表。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0021"
down_revision: Union[str, None] = "0020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "wecom_customer_rule_tag",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer, "sqlite"),
                  primary_key=True, autoincrement=True),
        sa.Column("external_userid", sa.String(64), nullable=False,
                  comment="外部联系人 userid"),
        sa.Column("follow_userid", sa.String(64), nullable=False,
                  comment="跟进成员（企业成员）userid"),
        sa.Column("group_name", sa.String(128), nullable=True,
                  comment="规则组名（92114 tags[].group_name）"),
        sa.Column("tag_name", sa.String(128), nullable=False, comment="规则组标签名"),
        sa.Column("fetched_at", sa.DateTime, nullable=False, comment="最近拉取时间"),
        sa.Index("idx_crt_external", "external_userid"),
        comment="客户规则组标签（92114 type=3 落库缓存）",
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )
    op.create_table(
        "wecom_customer_rule_tag_state",
        sa.Column("external_userid", sa.String(64), primary_key=True,
                  comment="外部联系人 userid"),
        sa.Column("fetched_at", sa.DateTime, nullable=False, comment="最近拉取时间"),
        sa.Column("tag_count", sa.BigInteger, nullable=False, server_default="0",
                  comment=">=0 最近一次成功拉取的规则组标签数；-1 最近一次拉取失败（走失败短 TTL）"),
        comment="客户规则组标签拉取状态（TTL 判定）",
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )


def downgrade() -> None:
    op.drop_table("wecom_customer_rule_tag_state")
    op.drop_table("wecom_customer_rule_tag")
