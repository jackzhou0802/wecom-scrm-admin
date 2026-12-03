# -*- coding: utf-8 -*-
"""perf: wecom_stat_daily 覆盖索引（overview/trend/member-rank 慢查询收口）

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-02（全路线图 #15 慢查询余项）

线上实测（2026-12-02，65 万行，buffer pool 热）：
- _daily_series 30 天（overview + trend 共用）1.82s：优化器走 uk_stat_date_member
  全索引扫 65 万行 + 逐行回表取 SUM(new_contact_cnt, negative_feedback_cnt)；
- member-rank 聚合 1.08s：走 idx_sd_member_userid 全索引扫 + 回表 65 万次；
- total_loss 全期求和 0.16s（全表扫）、distinct 计数 0.107s（uk 覆盖，已最优）。

本迁移建单条覆盖索引，把三个查询全部收口为 covering 扫描（零回表）：
    idx_sd_cover (stat_date, member_userid, store_dept_id,
                  new_contact_cnt, negative_feedback_cnt,
                  chat_cnt, message_cnt, reply_percentage, avg_reply_time)
- _daily_series：stat_date 前导 range，member/store 过滤与聚合列全在索引内；
- member-rank：stat_date range 扫 30 天行（约 10 万索引项）后内存聚合；
- overview 的 today/yesterday/total_loss 条件聚合同索引覆盖。
查询逻辑零改动、口径不变。

写放大评估：该表仅成员统计 05:00 日批 upsert（约 6000 行/日），影响可忽略。
只新增不删除；downgrade 仅删该索引。在线 DDL（INPLACE, LOCK=NONE）。
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0018"
down_revision: Union[str, None] = "0017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "wecom_stat_daily"
_INDEX = "idx_sd_cover"
_COLUMNS = (
    "stat_date",
    "member_userid",
    "store_dept_id",
    "new_contact_cnt",
    "negative_feedback_cnt",
    "chat_cnt",
    "message_cnt",
    "reply_percentage",
    "avg_reply_time",
)


def upgrade() -> None:
    # 裸 DDL：在线建索引（INPLACE 允许并发 DML；Alembic op.create_index 不带算法子句）
    cols = ", ".join(_COLUMNS)
    op.execute(
        f"ALTER TABLE `{_TABLE}` ADD INDEX `{_INDEX}` ({cols}), "
        "ALGORITHM=INPLACE, LOCK=NONE"
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
