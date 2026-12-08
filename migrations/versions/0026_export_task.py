# -*- coding: utf-8 -*-
"""新增异步导出任务表 wecom_export_task。

Revision ID: 0026
Revises: 0025

背景（2026-12-08）：
- 改造前全部导出走「前端循环分页拉取（每页 100）+ 前端内存 concat + 前端拼
  CSV/Excel + Blob 下载」。客户 62 万行需 6200 次串行请求且全量驻留浏览器内存，
  页面卡顿/卡死（用户反馈「导出全部客户数据」直接无响应）。
- 本迁移落地导出任务中心：前端只提交筛选条件，后端异步查询、加工、生成文件，
  前端展示范围/状态/进度并下载。

表设计要点：
- params 只存筛选条件 JSON，**不存任何客户明细**（任务失败/过期也无泄露面）
  （MySQL 8 不允许 TEXT 列带 DEFAULT，故不给 server_default，由应用层显式写入）
- 行级可见域不落库快照：后台执行时按 user_id 重新解析（权限回收即时生效）
- processed/total 支撑进度反馈；file_path/file_name/file_size 支撑下载
- expire_time 支撑过期清理（默认 24h），清理后置 expired 保留历史记录
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0026"
down_revision: Union[str, None] = "0025"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "wecom_export_task",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False, comment="主键"),
        sa.Column("user_id", sa.BigInteger(), nullable=False, comment="提交人 system_user.id"),
        sa.Column("username", sa.String(length=64), nullable=False, comment="提交人用户名快照"),
        sa.Column("export_type", sa.String(length=32), nullable=False, comment="导出类型编码"),
        sa.Column("params", sa.Text(), nullable=False, comment="筛选条件 JSON（不含明细；MySQL 8 不允许 TEXT 带 DEFAULT，由应用层写入）"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending",
                  comment="pending/running/success/failed/expired"),
        sa.Column("total", sa.Integer(), nullable=False, server_default="0", comment="待导出总行数"),
        sa.Column("processed", sa.Integer(), nullable=False, server_default="0", comment="已处理行数"),
        sa.Column("file_path", sa.String(length=512), nullable=True, comment="落盘文件绝对路径"),
        sa.Column("file_name", sa.String(length=255), nullable=True, comment="下载文件名"),
        sa.Column("file_size", sa.Integer(), nullable=False, server_default="0", comment="文件字节数"),
        sa.Column("error_msg", sa.String(length=255), nullable=True, comment="失败原因（脱敏）"),
        sa.Column("start_time", sa.DateTime(), nullable=True, comment="开始执行时间"),
        sa.Column("end_time", sa.DateTime(), nullable=True, comment="终态时间"),
        sa.Column("expire_time", sa.DateTime(), nullable=True, comment="文件过期时间"),
        sa.Column("creator", sa.String(length=64), nullable=False, server_default="admin", comment="创建人"),
        sa.Column("create_time", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"),
                  comment="提交时间"),
        sa.Column("updater", sa.String(length=64), nullable=False, server_default="admin", comment="更新人"),
        sa.Column("update_time", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"),
                  comment="更新时间"),
        sa.Column("deleted", sa.Integer(), nullable=False, server_default="0", comment="逻辑删除 0/1"),
        sa.PrimaryKeyConstraint("id"),
        comment="异步导出任务（前端只传筛选条件，后端加工并生成文件）",
    )
    op.create_index("idx_export_user_time", "wecom_export_task", ["user_id", "create_time"])
    op.create_index("idx_export_status", "wecom_export_task", ["status"])
    op.create_index("idx_export_expire", "wecom_export_task", ["expire_time"])


def downgrade() -> None:
    op.drop_index("idx_export_expire", table_name="wecom_export_task")
    op.drop_index("idx_export_status", table_name="wecom_export_task")
    op.drop_index("idx_export_user_time", table_name="wecom_export_task")
    op.drop_table("wecom_export_task")
