# -*- coding: utf-8 -*-
"""导出任务补日志字段：耗时 / 结果摘要 / 来源 IP + 日志页筛选索引。

Revision ID: 0027
Revises: 0026

背景（2026-12-08）：
- 需求：导出进度日志页面要能看到每次导出的「操作人、导出参数、开始/结束时间、
  当前进度、状态、耗时、结果、错误信息」，并支持按时间 / 状态 / 操作人筛选。
- 0026 的 wecom_export_task 已有操作人/参数/起止时间/进度/状态/错误，但缺
  「耗时」与「结果」两个字段，且缺按时间、操作人筛选的索引。

本迁移：
- duration_ms   耗时（毫秒）。冗余存储而非实时计算，便于日志页排序/统计
- result_summary 结果摘要（成功：行数 + 文件大小；失败：原因）
- client_ip      提交来源 IP（审计溯源）
- 索引 idx_export_create_time / idx_export_username 支撑日志页筛选

兼容性：全部为可空列 + 新增索引，对既有数据与运行中任务零影响；
回滚只需 drop 索引与列，不丢任何业务数据。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0027"
down_revision: Union[str, None] = "0026"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "wecom_export_task",
        sa.Column("duration_ms", sa.BigInteger(), nullable=True,
                  comment="耗时（毫秒）：end_time - start_time，冗余存储便于排序统计"),
    )
    op.add_column(
        "wecom_export_task",
        sa.Column("result_summary", sa.String(length=255), nullable=True,
                  comment="结果摘要：成功=行数+文件大小；失败=原因"),
    )
    op.add_column(
        "wecom_export_task",
        sa.Column("client_ip", sa.String(length=64), nullable=True,
                  comment="提交来源 IP（审计溯源）"),
    )
    op.create_index("idx_export_create_time", "wecom_export_task", ["create_time"])
    op.create_index("idx_export_username", "wecom_export_task", ["username"])


def downgrade() -> None:
    op.drop_index("idx_export_username", table_name="wecom_export_task")
    op.drop_index("idx_export_create_time", table_name="wecom_export_task")
    op.drop_column("wecom_export_task", "client_ip")
    op.drop_column("wecom_export_task", "result_summary")
    op.drop_column("wecom_export_task", "duration_ms")
