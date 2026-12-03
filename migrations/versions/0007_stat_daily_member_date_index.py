# -*- coding: utf-8 -*-
"""perf: wecom_stat_daily (member_userid, stat_date) 复合索引（成员排行慢查询修复）

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-27（架构师代码审查 P1-2）

背景：/api/v1/wecom/stats/member-rank 实测 ≈2.0s。查询形态为
    where member_userid IN (可见成员集合) and stat_date between [start, end]
    group by member_userid
现有索引：
- uk_stat_date_member (stat_date, member_userid)：日期在前，成员 IN 过滤无法用作前导；
- idx_sd_member_userid (member_userid)：命中后 stat_date 过滤需逐行回表。

新增 (member_userid, stat_date) 后：成员前导 + 日期范围在索引内完成过滤，
仅幸存行回表取聚合列。表体量小（成员数 × 天数），在线 DDL 秒级完成。

只新增不删除：旧代码不依赖新索引，迁移保留无害；downgrade 仅删该索引。
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: Union[str, None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "wecom_stat_daily"


def upgrade() -> None:
    op.create_index("idx_sd_member_date", _TABLE, ["member_userid", "stat_date"])


def downgrade() -> None:
    op.drop_index("idx_sd_member_date", table_name=_TABLE)
