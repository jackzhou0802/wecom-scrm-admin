# -*- coding: utf-8 -*-
"""alert_disposition: V1.05 预警闭环处置（feat/v105-alert-disposition）

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-01

说明：
- 三套预警表各补处置留痕列（V1.05 PRD FR-ALERT-001，方案 B「三表扩展 + 服务层收口」，
  不新增独立处置表——三表已有 status 且各页面在用，避免双状态源漂移）：
  * wecom_alert_record：已有 handle_user/handle_time（V1.0 即有），仅补 handle_note
  * wecom_oper_log_alert / wecom_moment_alert：补 handled_by/handled_at/handle_note
- 状态值扩展（只加值不改既有值，旧数据零迁移）：
  * wecom_alert_record.status(int)：0 pending / 1 resolved(沿用) / 2 ignored(新) / 3 claimed(新)
  * wecom_oper_log_alert.status(str)：pending / done(沿用=resolved) / claimed(新) / ignored(新)
  * wecom_moment_alert.status(int)：0 pending / 1 resolved(沿用) / 2 ignored(新) / 3 claimed(新)
  统一语义映射收口在 app/alert_disposition.py，路由/前端不感知各表差异。
- 全部为可空新增列（在线 DDL 低风险）；零外键（全库现状）；MySQL-only。
- downgrade 仅 drop 新增列。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0015"
down_revision: Union[str, None] = "0014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

def _handled_cols():
    """每次返回全新 Column 对象（Column 附着 Table 后会被原地修改，不可复用）。"""
    return (
        sa.Column('handled_by', sa.String(length=64), nullable=True,
                  comment='处置人（后台用户名；claim/resolve/ignore 时写）'),
        sa.Column('handled_at', sa.DateTime(), nullable=True,
                  comment='最近处置时间'),
        sa.Column('handle_note', sa.String(length=255), nullable=True,
                  comment='处置说明（ignore 必填原因）'),
    )


def upgrade() -> None:
    # W8 预警记录：handle_user/handle_time 已存在（0010 基线），只补说明列
    op.add_column(
        'wecom_alert_record',
        sa.Column('handle_note', sa.String(length=255), nullable=True,
                  comment='处置说明（ignore 必填原因）'),
    )
    # P1 操作预警 + 朋友圈三规则预警
    op.add_column('wecom_oper_log_alert', _handled_cols()[0])
    op.add_column('wecom_oper_log_alert', _handled_cols()[1])
    op.add_column('wecom_oper_log_alert', _handled_cols()[2])
    op.add_column('wecom_moment_alert', _handled_cols()[0])
    op.add_column('wecom_moment_alert', _handled_cols()[1])
    op.add_column('wecom_moment_alert', _handled_cols()[2])


def downgrade() -> None:
    op.drop_column('wecom_moment_alert', 'handle_note')
    op.drop_column('wecom_moment_alert', 'handled_at')
    op.drop_column('wecom_moment_alert', 'handled_by')
    op.drop_column('wecom_oper_log_alert', 'handle_note')
    op.drop_column('wecom_oper_log_alert', 'handled_at')
    op.drop_column('wecom_oper_log_alert', 'handled_by')
    op.drop_column('wecom_alert_record', 'handle_note')
