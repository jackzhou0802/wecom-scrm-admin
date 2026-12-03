# -*- coding: utf-8 -*-
"""moment_task.delivered_cnt_total: 任务级送达计数落表（总览聚合 5s→ms）

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-01

说明：
- 背景：触达运营总览的区间「送达客户人次」对 wecom_moment_send_detail 做
  IN(区间全任务) COUNT——30 天窗口实测扫 296 万行耗时 ~5s（CPU 逐行计数，
  与总表行数无关但随窗口线性涨）。改为读任务级冗余计数列：
  SUM(300 行任务表的 delivered_cnt_total) < 5ms。
- 维护策略（稳定性优先，不做实时增量——bulk upsert 冲突行无法精确知道
  新增数，实时累加必漂移）：
  ① 全量重算（UPDATE JOIN GROUP BY，~5s）：poller 30 分钟对账轮次末尾 +
     08:50 日报 job 后，幂等自愈；
  ② 单任务重算（点查 1ms）：refresh_moment_task 落库后对该任务刷新，
     活跃任务计数准实时。
- fallback：接口层窗口内计数全为 0（从未重算）时回退实时 COUNT 路径，
  上线瞬间不显示错误数字。
- 300 行小表加列（MySQL 8 INSTANT DDL，秒级）；downgrade 仅 drop 列。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0014"
down_revision: Union[str, None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'wecom_moment_task',
        sa.Column('delivered_cnt_total', sa.Integer(), nullable=False,
                  server_default=sa.text('0'),
                  comment='送达客户人次冗余计数（send_detail 行数；poller 定时重算 + 单任务刷新，总览聚合读此列免实时 COUNT）'),
    )


def downgrade() -> None:
    op.drop_column('wecom_moment_task', 'delivered_cnt_total')
