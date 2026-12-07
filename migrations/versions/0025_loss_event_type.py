# -*- coding: utf-8 -*-
"""follow_loss_event: 解除原因分类列（loss_type / match_confidence / match_detail）。

Revision ID: 0025
Revises: 0024

背景（2026-12-07 核查结论）：
- wecom_follow_loss_event 记录**一切** 1→0 解除，不区分原因；原 loss-detail 路由
  只能在读取时按「客户当前是否被其他成员以 add_way∈{201,202} 持有」现算交接，
  既无法持久化，也无法识别「员工主动删除客户」。
- 企微 100178 成员操作日志 oper_type=2（删除外部联系人）payload 形如
  `{"detail_info": "微信联系人昵称：xxx", ...}`，**不含 external_userid**，
  只能按「成员 + 客户昵称 + 时间窗」匹配；线上实证 213 条事件中 207 条单命中
  （97.2%）、1 条多命中、5 条未命中（客户改名 / 无对应日志 / 昵称含分隔符）。
- 客户删除/拉黑员工侧：企微 externalcontact/list 仍返回关系、详情无删除标识，
  官方仅提供成员级 negative_feedback_cnt 聚合，**无法生成客户级标识**——
  因此本迁移只加员工侧可判定的两类 + unknown，不造客户侧伪标识。

列语义：
- loss_type：transfer（内部交接）/ employee_delete（员工删除客户）/ unknown（未判定）
- match_confidence：high（唯一命中）/ medium（多候选或弱匹配）/ low（无证据）
- match_detail：判定依据摘要（命中的操作日志 id / 候选数 / 原因），≤255

存量行不回填在迁移内做（需联表计算），由 scripts/backfill_loss_type.py 一次性执行；
新增行由 release_stale_follows 落库后经 app/loss_classify.classify_pending 增量判定。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0025"
down_revision: Union[str, None] = "0024"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "wecom_follow_loss_event",
        sa.Column(
            "loss_type", sa.String(length=16), nullable=False, server_default="unknown",
            comment="解除原因：transfer 内部交接 / employee_delete 员工删除客户 / unknown 未判定",
        ),
    )
    op.add_column(
        "wecom_follow_loss_event",
        sa.Column(
            "match_confidence", sa.String(length=16), nullable=True,
            comment="判定置信度：high 唯一命中 / medium 多候选或弱匹配 / low 无证据",
        ),
    )
    op.add_column(
        "wecom_follow_loss_event",
        sa.Column(
            "match_detail", sa.String(length=255), nullable=True,
            comment="判定依据摘要（命中操作日志 id / 候选数 / 未判定原因）",
        ),
    )
    op.create_index("idx_fle_loss_type", "wecom_follow_loss_event", ["loss_type"])


def downgrade() -> None:
    op.drop_index("idx_fle_loss_type", table_name="wecom_follow_loss_event")
    op.drop_column("wecom_follow_loss_event", "match_detail")
    op.drop_column("wecom_follow_loss_event", "match_confidence")
    op.drop_column("wecom_follow_loss_event", "loss_type")
