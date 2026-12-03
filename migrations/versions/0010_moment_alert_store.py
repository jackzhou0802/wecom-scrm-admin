# -*- coding: utf-8 -*-
"""moment_task_store + moment_alert: 朋友圈门店关联与预警记录（feat/moment-alert-dashboard）

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-30

说明：
- wecom_moment_task_store：任务门店关联（任务门店 = 执行成员沿部门树上溯最近
  is_store=1 节点，与 groups._member_store_depts 口径同源）。行级数据权限
  （任一执行成员命中可见门店即可见）与门店筛选/门店列的唯一依据。
  存量回填不在迁移内做（部门树上溯需 Python 逻辑），由启动引导
  app/moment_alerts.py bootstrap_moment_store_backfill() 幂等补齐。
- wecom_moment_alert：朋友圈预警记录，口径参考 WorkBuddy「朋友圈日报每日刷新」
  定时任务 warn_calc.py 三规则（本地数据代理：发表率偏低/触达骤降/触达大增）。
  去重键 (rule_code, alert_date, store_dept_id, moment_task_id)，门店级规则
  moment_task_id=0、任务级规则 store_dept_id=0 哨兵规避 MySQL NULL 唯一性。
- 零外键（全库现状）；MySQL-only（1550 起）。downgrade 仅 drop 两张新表。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0010"
down_revision: Union[str, None] = "0009"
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
        'wecom_moment_task_store',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('moment_task_id', sa.BigInteger(), nullable=False,
                  comment='朋友圈任务 id'),
        sa.Column('store_dept_id', sa.BigInteger(), nullable=False,
                  comment='门店本地部门 id（wecom_department.id，is_store=1）'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('moment_task_id', 'store_dept_id', name='uk_mts_task_store'),
        sa.Index('idx_mts_store', 'store_dept_id'),
        comment='朋友圈任务门店关联（执行成员归属门店集合；行级权限/筛选唯一依据）',
    )

    op.create_table(
        'wecom_moment_alert',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('rule_code', sa.String(length=32), nullable=False,
                  comment='publish_low/reach_drop/reach_spike'),
        sa.Column('rule_name', sa.String(length=64), nullable=False,
                  comment='规则名快照（评估时规则文案）'),
        sa.Column('alert_date', sa.Date(), nullable=False,
                  comment='预警数据日期（任务数据日期/触达日期）'),
        sa.Column('store_dept_id', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0'), comment='门店本地部门 id（任务级规则=0 哨兵）'),
        sa.Column('store_name', sa.String(length=128), nullable=False,
                  server_default=sa.text("''"), comment='门店名快照（任务级规则=空）'),
        sa.Column('moment_task_id', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0'), comment='关联任务 id（门店级规则=0 哨兵）'),
        sa.Column('task_name', sa.String(length=128), nullable=False,
                  server_default=sa.text("''"), comment='任务名快照（门店级规则=空）'),
        sa.Column('hit_value', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='命中值（任务=已发表成员数 / 门店=当日送达客户人次）'),
        sa.Column('baseline_value', sa.Integer(), nullable=True,
                  comment='基准值（任务=执行成员数 / 门店=前 7 个有数据日均值，四舍五入）'),
        sa.Column('detail', sa.Text(), nullable=False,
                  comment='预警说明（可解释文案，口径同参考任务 warn_calc）'),
        sa.Column('status', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='处理状态：0 未处理 / 1 已处理'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('rule_code', 'alert_date', 'store_dept_id', 'moment_task_id',
                            name='uk_malert_rule_date_store_task'),
        sa.Index('idx_malert_date', 'alert_date'),
        sa.Index('idx_malert_store', 'store_dept_id'),
        sa.Index('idx_malert_status', 'status'),
        comment='朋友圈预警记录（逐店逐日骤降/大增 + 逐任务发表率偏低）',
    )


def downgrade() -> None:
    op.drop_table('wecom_moment_alert')
    op.drop_table('wecom_moment_task_store')
