# -*- coding: utf-8 -*-
"""moment_visible_detail + moment_interaction: 朋友圈日报本地聚合（降 API 调用）

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-01

说明：
- wecom_moment_visible_detail：get_moment_customer_list 可见客户明细行级落库，
  与 wecom_moment_send_detail 同构（moment_task_id+member_userid+target_key 唯一）。
  官方可见明细约保留 30 天，落库后日报「可见客户数」可从本地聚合（0 API），
  历史趋势永久积累。仅企业发表有本地任务行可挂（个人发表内存聚合不落库）。
- wecom_moment_interaction：get_moment_comments 的 comment/like 计数 pair 级落库，
  (moment_task_id, member_userid) 唯一；兼作「该 pair 已完整同步」标记——
  行存在 = visible/send/comments 三接口均已拉取落库，日报补拉与 poller 落库
  据此幂等跳过（降 API 调用频率的核心机制）。
- 零外键（全库现状）；MySQL-only。downgrade 仅 drop 两张新表。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0013"
down_revision: Union[str, None] = "0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_AUDIT_COLS = (
    sa.Column('creator', sa.String(length=64), nullable=False, server_default=sa.text("'admin'"),
              comment='创建人'),
    sa.Column('create_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'),
              nullable=False, comment='记录创建时间'),
    sa.Column('updater', sa.String(length=64), nullable=False, server_default=sa.text("'admin'"),
              comment='更新人'),
    sa.Column('update_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'),
              nullable=False, comment='记录更新时间'),
    sa.Column('deleted', sa.Integer(), nullable=False, server_default=sa.text('0'),
              comment='逻辑删除 0/1'),
)


def upgrade() -> None:
    op.create_table(
        'wecom_moment_visible_detail',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('moment_task_id', sa.BigInteger(), nullable=False,
                  comment='关联朋友圈任务 id'),
        sa.Column('moment_id', sa.String(length=128), nullable=True, comment='企微朋友圈 id（冗余）'),
        sa.Column('member_userid', sa.String(length=64), nullable=False,
                  comment='发表成员 userid（请求参数）'),
        sa.Column('external_userid', sa.String(length=64), nullable=True,
                  comment='可见客户 external_userid（官方字段名，落库前 strip）'),
        sa.Column('target_key', sa.String(length=64), nullable=False,
                  comment='非空目标键 = external_userid（规避 SQLite NULL 唯一性陷阱）'),
        sa.Column('sync_time', sa.DateTime(), nullable=True, comment='同步时间'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('moment_task_id', 'member_userid', 'target_key',
                            name='uk_mvd_task_member_target'),
        sa.Index('idx_mvd_task_id', 'moment_task_id'),
        sa.Index('idx_mvd_member_userid', 'member_userid'),
        sa.Index('idx_mvd_task_member', 'moment_task_id', 'member_userid'),
        comment='朋友圈可见客户明细（moment_task_id+member_userid+target_key 唯一）',
    )

    op.create_table(
        'wecom_moment_interaction',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('moment_task_id', sa.BigInteger(), nullable=False,
                  comment='关联朋友圈任务 id'),
        sa.Column('moment_id', sa.String(length=128), nullable=True, comment='企微朋友圈 id（冗余）'),
        sa.Column('member_userid', sa.String(length=64), nullable=False, comment='发表成员 userid'),
        sa.Column('comment_cnt', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='评论客户数（len(comment_list)）'),
        sa.Column('like_cnt', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='点赞客户数（len(like_list)）'),
        sa.Column('sync_time', sa.DateTime(), nullable=True, comment='同步时间'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('moment_task_id', 'member_userid', name='uk_mint_task_member'),
        sa.Index('idx_mint_task_id', 'moment_task_id'),
        comment='朋友圈互动 pair 级汇总（兼作 pair 已同步标记）',
    )


def downgrade() -> None:
    op.drop_table('wecom_moment_interaction')
    op.drop_table('wecom_moment_visible_detail')
