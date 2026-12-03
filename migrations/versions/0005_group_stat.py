# -*- coding: utf-8 -*-
"""group_stat: 客户群数据日统计表 wecom_group_stat_daily（92133）

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-25（设计文档 docs/group_stat_design_2026-11-25.md §3.1）

说明：
- 数据来源：企微「群聊数据统计」externalcontact/groupchat/statistic（92133），
  按群主日粒度落库（T-1 口径：day_begin_time 只能取昨天至前 180 天）。
- (stat_date, owner_userid) 唯一键：幂等可重入，重复拉取覆盖当日
  （同 wecom_stat_daily 口径）；本地持久化即「不受企微 180 天保留限制」的解决方案。
- store_dept_id 冗余本地门店部门 id（同步时按「群主→部门树上溯 is_store=1」解析，
  复用 W8 的解析器），门店/公司维度直接 GROUP BY，查询期不 join 部门树。
- 日趋势（全公司/门店）= GROUP BY stat_date 聚合，不建第二张日表（设计 §3.1）。
- 只跑 MySQL（SQLite 本地开发由 app.db init_tables 的 create_all 全量建表含索引），
  故主键用 sa.BigInteger()；时间戳 server_default 统一 sa.text('CURRENT_TIMESTAMP')。
- 不设外键（与全库「零外键」现状一致）；owner_userid 与 wecom_member.wecom_userid
  为逻辑关联（行级可见域按该列 IN 注入）。
- 不改既有表；downgrade 仅 drop 本表（旧代码不读新表，迁移保留无害，设计 §10 回滚口径）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'wecom_group_stat_daily',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('stat_date', sa.Date(), nullable=False, comment='统计日期（T-1 口径，昨日）'),
        sa.Column('owner_userid', sa.String(length=64), nullable=False,
                  comment='群主企微 userid（行级可见域按此列过滤）'),
        sa.Column('store_dept_id', sa.BigInteger(), nullable=True,
                  comment='群主归属门店本地部门 id（部门树上溯 is_store=1，无则 NULL）'),
        sa.Column('new_chat_cnt', sa.Integer(), nullable=False, comment='新增客户群数量'),
        sa.Column('chat_total', sa.Integer(), nullable=False, comment='截至当天客户群总数（期末快照）'),
        sa.Column('chat_has_msg', sa.Integer(), nullable=False, comment='截至当天有发过消息的群数量'),
        sa.Column('new_member_cnt', sa.Integer(), nullable=False, comment='客户群新增群人数'),
        sa.Column('member_total', sa.Integer(), nullable=False, comment='截至当天群总人数'),
        sa.Column('member_has_msg', sa.Integer(), nullable=False, comment='截至当天有发过消息的群成员数'),
        sa.Column('msg_total', sa.Integer(), nullable=False, comment='截至当天群消息总数'),
        sa.Column('migrate_trainee_chat_cnt', sa.Integer(), nullable=False,
                  comment='新增迁移群数（仅教培行业返回，非教培恒 0；前端不展示）'),
        sa.Column('creator', sa.String(length=64), nullable=False, comment='创建人'),
        sa.Column('create_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False,
                  comment='记录创建时间'),
        sa.Column('updater', sa.String(length=64), nullable=False, comment='更新人'),
        sa.Column('update_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False,
                  comment='记录更新时间'),
        sa.Column('deleted', sa.Integer(), nullable=False, comment='逻辑删除 0/1'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('stat_date', 'owner_userid', name='uk_gsd_date_owner'),
        sa.Index('idx_gsd_store_date', 'store_dept_id', 'stat_date'),
        sa.Index('idx_gsd_date', 'stat_date'),
        sa.Index('idx_gsd_owner', 'owner_userid'),
        comment='客户群数据日统计（92133 按群主日粒度；门店经冗余列聚合）',
    )


def downgrade() -> None:
    op.drop_table('wecom_group_stat_daily')
