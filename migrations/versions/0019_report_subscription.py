# -*- coding: utf-8 -*-
"""feat: 报表订阅表（V1.2-3 FR-REPORT-001，定时邮件报表）

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-02

wecom_report_subscription：订阅一行 = 一个定时邮件报表任务。
- report_type 本期仅 daily_kpi（T-1 全司 KPI 日报，口径复用 kpi_snapshot 5 项
  + 离职继承待分配总量）；扩展新报表类型时加枚举不改表
- schedule_type：daily 每日 / weekly 每周一；schedule_hour/minute 本地时区
- recipients：逗号/分号分隔收件邮箱（服务端校验格式）
- 幂等：run_due_subscriptions 以 last_run_time < 当日 schedule 时刻判定已发未发，
  15 分钟扫描 job 重复触发不重发
- last_run_time/status/msg：最近一次发送结果（含「SMTP 未配置」类失败原因）
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0019"
down_revision: Union[str, None] = "0018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "wecom_report_subscription",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False, comment="订阅名称"),
        sa.Column("report_type", sa.String(length=32), nullable=False,
                  server_default="daily_kpi", comment="报表类型（本期仅 daily_kpi）"),
        sa.Column("schedule_type", sa.String(length=16), nullable=False,
                  server_default="daily", comment="daily 每日 / weekly 每周一"),
        sa.Column("schedule_hour", sa.Integer(), nullable=False, server_default="9",
                  comment="发送时刻-时（本地时区）"),
        sa.Column("schedule_minute", sa.Integer(), nullable=False, server_default="0",
                  comment="发送时刻-分"),
        sa.Column("recipients", sa.Text(), nullable=False,
                  comment="收件邮箱列表（逗号/分号分隔）"),
        sa.Column("enabled", sa.Integer(), nullable=False, server_default="1",
                  comment="1 启用 / 0 停用"),
        sa.Column("last_run_time", sa.DateTime(), nullable=True, comment="最近发送时间"),
        sa.Column("last_run_status", sa.String(length=16), nullable=True,
                  comment="最近发送状态 success/failed"),
        sa.Column("last_run_msg", sa.String(length=255), nullable=True,
                  comment="最近发送结果说明（含失败原因）"),
        sa.Column("creator", sa.String(length=64), nullable=False, server_default="admin",
                  comment="创建人"),
        sa.Column("create_time", sa.DateTime(), nullable=False,
                  server_default=sa.text("CURRENT_TIMESTAMP"), comment="记录创建时间"),
        sa.Column("updater", sa.String(length=64), nullable=False, server_default="admin",
                  comment="更新人"),
        sa.Column("update_time", sa.DateTime(), nullable=False,
                  server_default=sa.text("CURRENT_TIMESTAMP"),
                  onupdate=sa.text("CURRENT_TIMESTAMP"), comment="记录更新时间"),
        sa.Column("deleted", sa.Integer(), nullable=False, server_default="0",
                  comment="逻辑删除 0/1"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", name="uk_report_sub_name"),
        {"comment": "报表订阅（定时邮件报表任务；15 分钟扫描 job 幂等发送）"},
    )


def downgrade() -> None:
    op.drop_table("wecom_report_subscription")
