# -*- coding: utf-8 -*-
"""oper_log: 成员操作日志四表（企微 100178，OPER_LOG_tech_2026-11-27.md §3）

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-27（N1 M1 同步链路，交接 HANDOFF_architect_2026-11-27 §四 N1）

说明：
- 四张新表：明细 wecom_member_oper_log / 日汇总 wecom_member_oper_log_daily /
  独立成员快照 wecom_member_oper_log_member / 预警 wecom_oper_log_alert。
- 模块自包含（用户裁决）：不读写 wecom_member 等业务表，成员姓名/部门走独立快照。
- 零外键（与全库「零外键」现状一致）；幂等键 = 明细表 detail_hash 唯一约束
  （重复拉取/补拉/重跑 upsert 覆盖，安全可重入）。
- 预警表 UK (oper_date, rule_code, userid)：R3 全公司口径 userid 存哨兵 __company__；
  按 P1 预警中心口径预设计，后续可并入统一预警中心。
- 只跑 MySQL（开发/QA 同为 MySQL，MySQL-only 2543b47 起无 SQLite 兜底），
  主键用 sa.BigInteger()；时间戳 server_default 统一 sa.text('CURRENT_TIMESTAMP')。
- 不改既有表；downgrade 仅 drop 四张新表（旧代码不读新表，迁移保留无害，§9 回滚口径）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: Union[str, None] = "0007"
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
    # ① 明细表（detail_hash 幂等键）
    op.create_table(
        'wecom_member_oper_log',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('oper_time', sa.DateTime(), nullable=False,
                  comment='操作时间（行内 time 秒级时间戳）'),
        sa.Column('oper_date', sa.Date(), nullable=False,
                  comment='操作日期（冗余列 = oper_time.date）'),
        sa.Column('userid', sa.String(length=64), nullable=False, comment='操作成员 userid'),
        sa.Column('oper_type', sa.Integer(), nullable=False,
                  comment='操作类型码（枚举映射接入后校准）'),
        sa.Column('detail_hash', sa.String(length=32), nullable=False,
                  comment='幂等键 md5(userid|time|oper_type|payload排序JSON)'),
        sa.Column('payload', sa.Text(), nullable=False, comment='原始 payload JSON（键排序序列化）'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('detail_hash', name='uk_ol_detail_hash'),
        sa.Index('idx_ol_time', 'oper_time'),
        sa.Index('idx_ol_date_type', 'oper_date', 'oper_type'),
        sa.Index('idx_ol_user_date', 'userid', 'oper_date'),
        comment='成员操作日志明细（100178，detail_hash 幂等）',
    )
    # ② 日汇总表（看板聚合唯一数据源）
    op.create_table(
        'wecom_member_oper_log_daily',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('oper_date', sa.Date(), nullable=False, comment='操作日期'),
        sa.Column('userid', sa.String(length=64), nullable=False, comment='操作成员 userid'),
        sa.Column('oper_type', sa.Integer(), nullable=False, comment='操作类型码'),
        sa.Column('cnt', sa.Integer(), nullable=False, comment='当日该成员该类型次数'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('oper_date', 'userid', 'oper_type', name='uk_old_date_user_type'),
        sa.Index('idx_old_date', 'oper_date'),
        comment='成员操作日志日汇总（看板聚合唯一数据源）',
    )
    # ③ 独立成员快照表（模块自包含，不与 wecom_member 挂钩）
    op.create_table(
        'wecom_member_oper_log_member',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('userid', sa.String(length=64), nullable=False, comment='成员 userid'),
        sa.Column('name', sa.String(length=128), nullable=True, comment='成员姓名'),
        sa.Column('dept_names', sa.String(length=512), nullable=True,
                  comment='所属部门名（顿号拼接，快照口径）'),
        sa.Column('sync_date', sa.Date(), nullable=True, comment='最近快照刷新日期'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('userid', name='uk_olm_userid'),
        comment='成员操作日志·独立成员快照（模块自包含）',
    )
    # ④ 预警表（按 P1 预警中心口径预设计）
    op.create_table(
        'wecom_oper_log_alert',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('oper_date', sa.Date(), nullable=False, comment='预警归属日期（T-1）'),
        sa.Column('rule_code', sa.String(length=16), nullable=False,
                  comment='规则码（R2=单成员单日同类 / R3=单日类型总量；R1/R4 占位）'),
        sa.Column('userid', sa.String(length=64), nullable=False,
                  comment='成员 userid（R3 全公司口径存哨兵 __company__）'),
        sa.Column('level', sa.String(length=16), nullable=False, comment='预警级别（high/mid）'),
        sa.Column('detail', sa.Text(), nullable=False, comment='预警明细 JSON（触发项列表）'),
        sa.Column('status', sa.String(length=16), nullable=False,
                  comment='处理状态（pending/done）'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('oper_date', 'rule_code', 'userid', name='uk_ola_date_rule_user'),
        sa.Index('idx_ola_date_status', 'oper_date', 'status'),
        comment='成员操作日志预警（R2/R3，同日同规则同成员去重）',
    )


def downgrade() -> None:
    op.drop_table('wecom_oper_log_alert')
    op.drop_table('wecom_member_oper_log_member')
    op.drop_table('wecom_member_oper_log_daily')
    op.drop_table('wecom_member_oper_log')
