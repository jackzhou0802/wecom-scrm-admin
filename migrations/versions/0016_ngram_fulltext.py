# -*- coding: utf-8 -*-
"""ngram_fulltext: 客户关键字搜索 ngram 全文索引（feat/v11-roadmap W30）

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-01

说明：
- 客户列表关键字 `LIKE %x%` 是硬成本：43 万客户实测 2~3.4s（2026-12-01 线上口径），
  无法走 B+ 树索引。改为 FULLTEXT ngram 索引 + 布尔短语检索（近似子串语义），
  查询侧在 app/routers/customers.py（FT 零命中/索引缺失时回退 LIKE，召回不变）。
- 两个索引：
  * wecom_customer (name, local_remark) 联合 FULLTEXT ngram
  * wecom_customer_follow (wecom_remark) 单列 FULLTEXT ngram
- ngram parser（WITH PARSER ngram）需 MySQL 5.7.6+；线上 MySQL 8 满足。
  token_size 取服务端默认 2，查询侧 ≥2 字才走 FT。
- FULLTEXT 索引创建在线 DDL 一次完成（43 万 + 61 万行秒级~十秒级）；
  downgrade 仅 drop 索引，不动数据。
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0016"
down_revision: Union[str, None] = "0015"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 注：不用 op.create_index(mysql_using=...)——SQLAlchemy 渲染为 `USING ngram`，
    # MySQL FULLTEXT 语法要求 `WITH PARSER ngram`，USING 会报 1064
    op.execute(
        "ALTER TABLE wecom_customer ADD FULLTEXT INDEX idx_cust_ft_ngram "
        "(name, local_remark) WITH PARSER ngram"
    )
    op.execute(
        "ALTER TABLE wecom_customer_follow ADD FULLTEXT INDEX idx_cfollow_ft_ngram "
        "(wecom_remark) WITH PARSER ngram"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE wecom_customer_follow DROP INDEX idx_cfollow_ft_ngram")
    op.execute("ALTER TABLE wecom_customer DROP INDEX idx_cust_ft_ngram")
