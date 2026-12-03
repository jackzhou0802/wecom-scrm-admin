# -*- coding: utf-8 -*-
"""follow_loss_event: 跟进关系解除事件流水表（方案 C，2026-11-30）

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-30（口径答疑裁决：客户流失明细从「状态行」改为「事件流水」）

说明：
- 背景：wecom_customer_follow.status 是「当前状态」而非事件——重新添加会覆盖回 1，
  历史解除证据丢失；官方 92132 只有聚合数、92994 不返回删除时间，客户级流失明细
  只能靠本地快照差异，因此解除时追加事件行（不覆盖、可追溯、可累加）。
- 写入点：release_stale_follows（全量/增量/事件三路径共用唯一 1→0 落库点），
  同事务追加，幂等由 uk_fle_uid_euid_loss_time 防呆。
- 存量回填：wecom_customer_follow.status=0 的历史解除行（最早 11-25 17:14）一次性
  回填为本表事件行（loss_time=sync_time）；更早历史官方无明细接口，无法补回。
- 零外键（全库现状）；只跑 MySQL（MySQL-only 2543b47 起）。
- 不改既有表；loss-detail 路由同步改读本表（旧 status=0 行保留无害，仍作
  「当前状态」语义供 follow 主表使用）。downgrade 仅 drop 新表。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0009"
down_revision: Union[str, None] = "0008"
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
        'wecom_follow_loss_event',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('customer_id', sa.BigInteger(), nullable=True,
                  comment='解除时快照 wecom_customer.id'),
        sa.Column('external_userid', sa.String(length=64), nullable=False,
                  comment='客户 external_userid'),
        sa.Column('member_id', sa.BigInteger(), nullable=True,
                  comment='解除时快照 wecom_member.id（行级权限按此过滤）'),
        sa.Column('wecom_userid', sa.String(length=64), nullable=False,
                  comment='解除前的跟进成员 userid'),
        sa.Column('follow_state', sa.String(length=64), nullable=True,
                  comment='解除时快照跟进状态'),
        sa.Column('add_way', sa.Integer(), nullable=True, comment='解除时快照添加来源'),
        sa.Column('add_time', sa.DateTime(), nullable=True, comment='解除时快照关系添加时间'),
        sa.Column('loss_time', sa.DateTime(), nullable=False,
                  comment='解除发现时间（增量同步发现 1→0 的时刻）'),
        sa.Column('sync_task_id', sa.BigInteger(), nullable=True,
                  comment='发现解除的同步任务 id'),
        *_AUDIT_COLS,
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('wecom_userid', 'external_userid', 'loss_time',
                            name='uk_fle_uid_euid_loss_time'),
        sa.Index('idx_fle_loss_time', 'loss_time'),
        sa.Index('idx_fle_member_id', 'member_id'),
        sa.Index('idx_fle_external_userid', 'external_userid'),
        comment='跟进关系解除事件流水（1→0 追加，不覆盖）',
    )

    # 存量回填：status=0 的历史解除行 → 事件行（loss_time = sync_time；sync_time
    # 理论非空——解除时必然写入，防御式 WHERE 兜底 NULL 行跳过）。
    # deleted/create_time/update_time 无 Python 端默认的裸 SQL 插入必须显式带值
    # （deleted 列 nullable=False 且无 server_default，缺列报 1364）。
    op.execute(
        "INSERT INTO wecom_follow_loss_event "
        "  (customer_id, external_userid, member_id, wecom_userid, follow_state, "
        "   add_way, add_time, loss_time, creator, updater, deleted, "
        "   create_time, update_time) "
        "SELECT customer_id, external_userid, member_id, wecom_userid, follow_state, "
        "       add_way, add_time, sync_time, creator, updater, 0, NOW(), NOW() "
        "FROM wecom_customer_follow "
        "WHERE status = 0 AND sync_time IS NOT NULL "
        "ON DUPLICATE KEY UPDATE customer_id = VALUES(customer_id)"
    )


def downgrade() -> None:
    op.drop_table('wecom_follow_loss_event')
