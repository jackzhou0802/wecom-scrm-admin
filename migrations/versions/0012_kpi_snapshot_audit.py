# -*- coding: utf-8 -*-
"""kpi_snapshot + audit_log: V1.0 工作台首页/操作审计（feat/v1-dashboard-audit）

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-01

说明：
- wecom_kpi_snapshot：跨表聚合 KPI 时序快照。口径必须复用 app/routers/stats.py 的
  既有聚合逻辑（禁止另算一套，一份口径一份数）。唯一约束 (metric, stat_date,
  store_dept_id)，每日固化 upsert 覆盖不新增；store_dept_id=0 表示全司。
  固化的是「实时算、历史无法回溯」的计数类 KPI（如全司去重客户数），派生类
  （回复率等）仍实时算不入库。
- wecom_audit_log：系统内部账号操作审计（区别于 wecom_member_oper_log 企微成员
  外部数据、区别于 system_auth_log 鉴权侧审计）。仿 SystemAuthLog 只追加、
  不带 creator/updater/deleted；动作 view/export/deny/trigger。
- 零外键（全库现状）；MySQL-only。downgrade 仅 drop 两张新表。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0012"
down_revision: Union[str, None] = "0011"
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
        'wecom_kpi_snapshot',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('metric', sa.String(length=64), nullable=False, comment='指标编码'),
        sa.Column('stat_date', sa.Date(), nullable=False, comment='统计日期（T-1 数据日期）'),
        sa.Column('store_dept_id', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0'),
                  comment='门店本地部门 id（wecom_department.id，is_store=1），0=全司'),
        sa.Column('value', sa.BigInteger(), nullable=False, server_default=sa.text('0'),
                  comment='指标值（计数类）'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('metric', 'stat_date', 'store_dept_id',
                            name='uk_snap_metric_date_store'),
        sa.Index('idx_snap_date', 'stat_date'),
        sa.Index('idx_snap_store_date', 'store_dept_id', 'stat_date'),
        comment='跨表聚合 KPI 时序快照（每日固化，口径复用 stats.py）',
    )

    op.create_table(
        'wecom_audit_log',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=False,
                  comment='操作人 system_user.id'),
        sa.Column('username', sa.String(length=64), nullable=False,
                  comment='操作人用户名快照（避免 join）'),
        sa.Column('action', sa.String(length=32), nullable=False,
                  comment='动作类型：view/export/deny/trigger'),
        sa.Column('target', sa.String(length=64), nullable=True,
                  comment='目标：页面 id 或数据集编码'),
        sa.Column('scope', sa.String(length=255), nullable=True,
                  comment='可见范围/查询参数摘要（脱敏）'),
        sa.Column('client_ip', sa.String(length=64), nullable=True, comment='来源 IP'),
        sa.Column('user_agent', sa.String(length=255), nullable=True, comment='User-Agent'),
        sa.Column('remark', sa.String(length=255), nullable=True, comment='备注（脱敏）'),
        sa.Column('create_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'),
                  nullable=False, comment='操作时间'),
        sa.PrimaryKeyConstraint('id'),
        sa.Index('idx_audit_user_time', 'user_id', 'create_time'),
        sa.Index('idx_audit_action_time', 'action', 'create_time'),
        comment='系统内部账号操作审计（区别于企微成员操作日志 wecom_member_oper_log）',
    )


def downgrade() -> None:
    op.drop_table('wecom_audit_log')
    op.drop_table('wecom_kpi_snapshot')