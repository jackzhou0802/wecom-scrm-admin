# -*- coding: utf-8 -*-
"""moment_store_daily + moment_store_daily_task: 朋友圈门店日报（feat/moment-store-daily）

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-30

说明：
- wecom_moment_store_daily：门店×日聚合（五阶段展示数据拉取产物，口径照参考任务
  moment_pipeline.py）。唯一约束 (stat_date, store_dept_id)，重跑覆盖不新增；
  索引 (store_dept_id, stat_date) 支撑看板单店/趋势查询。不存成员×朋友圈明细，
  external_userid 只计数不落库（无 PII）。
- wecom_moment_store_daily_task：同步台账（wecom_sync_task 同构），拉取计数/耗时/
  失败阶段落库佐证（「任务 success ≠ 有数据」教训）。
- 未归属门店成员不落表（台账 remark 记 unassigned 计数，2026-11-30 用户裁决）。
- 零外键（全库现状）；MySQL-only（1550 起）。downgrade 仅 drop 两张新表。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0011"
down_revision: Union[str, None] = "0010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_AUDIT_COLS = (
    sa.Column('creator', sa.String(length=64), nullable=False, comment='创建人'),
    sa.Column('create_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'),
              nullable=False, comment='记录创建时间'),
    sa.Column('updater', sa.String(length=64), nullable=False, comment='更新人'),
    sa.Column('update_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'),
              nullable=False, comment='记录更新时间'),
    sa.Column('deleted', sa.Integer(), nullable=False, comment='逻辑删除 0/1'),
)


def upgrade() -> None:
    op.create_table(
        'wecom_moment_store_daily',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('stat_date', sa.Date(), nullable=False, comment='统计日（T-1 数据日期）'),
        sa.Column('store_dept_id', sa.BigInteger(), nullable=False,
                  comment='门店本地部门 id（wecom_department.id，is_store=1）'),
        sa.Column('personal_cnt', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='个人发表条数（create_type=1 对数）'),
        sa.Column('corp_cnt', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='企业发表条数(曝光)（口径B：成员×任务对数）'),
        sa.Column('sender_cnt', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='发表员工数（去重 userid）'),
        sa.Column('visible_cnt', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='客户可见人次（企业+个人）'),
        sa.Column('corp_visible', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='企业发表客户可见人次'),
        sa.Column('personal_visible', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='个人发表客户可见人次'),
        sa.Column('delivered_cnt', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='客户送达人次'),
        sa.Column('undelivered_cnt', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='客户未送达人次（Σ max(0, 可见−送达)）'),
        sa.Column('comment_cnt', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='评论数'),
        sa.Column('like_cnt', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='点赞数'),
        sa.Column('api_calls', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='本行拉取消耗的 API 调用次数'),
        sa.Column('source', sa.String(length=32), nullable=False, server_default=sa.text("'sync'"),
                  comment='来源：sync 定时/手动补拉 / backfill 启动补拉'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('stat_date', 'store_dept_id', name='uk_msd_date_store'),
        sa.Index('idx_msd_store_date', 'store_dept_id', 'stat_date'),
        comment='朋友圈门店日报（门店×日聚合，五阶段展示数据拉取产物）',
    )

    op.create_table(
        'wecom_moment_store_daily_task',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('stat_date', sa.Date(), nullable=False, comment='拉取的数据日期（T-1）'),
        sa.Column('status', sa.String(length=16), nullable=False, server_default=sa.text("'running'"),
                  comment='running/failed/partial/success（口径同 wecom_sync_task）'),
        sa.Column('total', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='reach 目标（成员×任务）对数'),
        sa.Column('success', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='成功拉取的对数'),
        sa.Column('fail', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='失败的对数（失败对计 0 继续不中断）'),
        sa.Column('start_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'),
                  nullable=False, comment='开始时间'),
        sa.Column('end_time', sa.DateTime(), nullable=True, comment='结束时间'),
        sa.Column('remark', sa.Text(), nullable=False,
                  comment='观测计数 rows/unassigned/missing_*/api_calls'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.Index('idx_msdt_date', 'stat_date'),
        sa.Index('idx_msdt_status', 'status'),
        comment='朋友圈门店日报同步台账（拉取计数/耗时/失败阶段，落库行数佐证）',
    )


def downgrade() -> None:
    op.drop_table('wecom_moment_store_daily_task')
    op.drop_table('wecom_moment_store_daily')
