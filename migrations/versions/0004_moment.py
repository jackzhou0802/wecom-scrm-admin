# -*- coding: utf-8 -*-
"""moment: 朋友圈三表（wecom_moment_task / wecom_moment_receipt / wecom_moment_send_detail）

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-25（设计文档 docs/moment_design_2026-11-25.md §3 / §3.4）

说明：
- 本迁移只做 schema，不做数据：权限点回填由启动期 app/moment_perm_bootstrap.ensure_moment_perms()
  幂等落库（沿用 0003「数据 seeding 不写进迁移文件」约定）。
- 只跑 MySQL（SQLite 本地开发由 app.db.init_tables 的 create_all 全量建立新表含索引，
  无需改 db.py），故主键用 sa.BigInteger()；时间戳 server_default 统一 sa.text('CURRENT_TIMESTAMP')。
- 不设外键（与全库「零外键」现状一致）；moment_task_id 与 wecom_moment_task.id 为逻辑关联。
- jobid / moment_id 唯一键允许多个 NULL（MySQL/SQLite 一致）；target_key 非空列规避
  SQLite NULL 唯一性陷阱（同 wecom_msg_send_detail 口径）。
- downgrade 逆序 drop 三表；执行前必须备份（会丢失全部朋友圈任务/回执/送达明细）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ---------------- ① 朋友圈任务主表 ----------------
    op.create_table(
        'wecom_moment_task',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('task_name', sa.String(length=128), nullable=False,
                  comment='任务名称（前端必填，留空取文案前 20 字）'),
        sa.Column('jobid', sa.String(length=128), nullable=True,
                  comment='add_moment_task 返回的异步创建任务 id（24h 有效）'),
        sa.Column('moment_id', sa.String(length=128), nullable=True,
                  comment='get_moment_task_result 返回的朋友圈 id（status=3 后回填）'),
        sa.Column('job_status', sa.Integer(), nullable=True,
                  comment='官方 get_moment_task_result.status：1 开始 / 2 创建中 / 3 已完成'),
        sa.Column('status', sa.String(length=16), nullable=False, server_default=sa.text("'submitting'"),
                  comment='submitting/created/confirming/done/partial/failed'),
        sa.Column('text_content', sa.Text(), nullable=True, comment='文案（≤2000 字 / ≤4000 字节）'),
        sa.Column('attachments', sa.Text(), nullable=True,
                  comment='附件 JSON 数组（msgtype+media_id/title/url+created_at，不存文件内容）'),
        sa.Column('attachment_type', sa.String(length=16), nullable=True,
                  comment='image/video/link/NULL（三选一约束的冗余快照）'),
        sa.Column('sender_userids', sa.Text(), nullable=False,
                  comment='执行成员 userid JSON 数组（visible_range.sender_list.user_list）'),
        sa.Column('sender_department_ids', sa.Text(), nullable=True,
                  comment='官方 department_list 快照（本期不入参，预留）'),
        sa.Column('visible_tag_list', sa.Text(), nullable=True,
                  comment='可见客户标签 id JSON 数组（external_contact_list.tag_list）'),
        sa.Column('visible_type', sa.Integer(), nullable=True, comment='企微对账回填：0 部分可见 / 1 公开'),
        sa.Column('create_type', sa.Integer(), nullable=True, comment='企微对账回填：0 企业 / 1 个人'),
        sa.Column('wecom_create_time', sa.DateTime(), nullable=True,
                  comment='企微对账回填的 create_time（unix 秒转 datetime）'),
        sa.Column('invalid_sender_list', sa.Text(), nullable=True,
                  comment='result.invalid_sender_list JSON 快照（详情页警示）'),
        sa.Column('invalid_external_contact_list', sa.Text(), nullable=True,
                  comment='result.invalid_external_contact_list JSON 快照'),
        sa.Column('reconcile_flag', sa.String(length=16), nullable=True,
                  comment='对账告警标记：suspicious_empty=本地有而企微查到（不自动置完成）；NULL=无告警'),
        sa.Column('fail_errcode', sa.Integer(), nullable=True, comment='失败企微 errcode'),
        sa.Column('fail_errmsg', sa.String(length=512), nullable=True, comment='失败企微 errmsg（脱敏）'),
        sa.Column('sender_count', sa.Integer(), nullable=False, comment='执行成员数（列表冗余，免解析 JSON）'),
        sa.Column('creator_userid', sa.String(length=64), nullable=True,
                  comment='创建人企微成员 userid（纯后台账号 NULL）'),
        sa.Column('last_receipt_time', sa.DateTime(), nullable=True, comment='最近回执拉取时间'),
        sa.Column('last_poll_time', sa.DateTime(), nullable=True, comment='最近轮询时间'),
        sa.Column('poll_count', sa.Integer(), nullable=False, comment='累计轮询次数'),
        sa.Column('creator', sa.String(length=64), nullable=False, comment='创建人（行级可见域过滤唯一依据）'),
        sa.Column('create_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False,
                  comment='记录创建时间'),
        sa.Column('updater', sa.String(length=64), nullable=False, comment='更新人'),
        sa.Column('update_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False,
                  comment='记录更新时间'),
        sa.Column('deleted', sa.Integer(), nullable=False, comment='逻辑删除 0/1'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('moment_id', name='uk_moment_id'),
        sa.UniqueConstraint('jobid', name='uk_moment_jobid'),
        sa.Index('idx_moment_status', 'status'),
        sa.Index('idx_moment_create_time', 'create_time'),
        sa.Index('idx_moment_creator', 'creator'),
        sa.Index('idx_moment_job_status', 'job_status'),
        comment='朋友圈任务（jobid 异步任务 id / moment_id 朋友圈 id；状态机由回执轮询推进）',
    )

    # ---------------- ② 成员级回执表 ----------------
    op.create_table(
        'wecom_moment_receipt',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('moment_task_id', sa.BigInteger(), nullable=False, comment='关联朋友圈任务 id'),
        sa.Column('moment_id', sa.String(length=128), nullable=True,
                  comment='企微朋友圈 id（冗余，便于排查）'),
        sa.Column('member_userid', sa.String(length=64), nullable=False,
                  comment='执行成员 userid（task_list[].userid）'),
        sa.Column('publish_status', sa.Integer(), nullable=False,
                  comment='官方原始码：0 未发表 / 1 已发表'),
        sa.Column('sync_time', sa.DateTime(), nullable=True, comment='回执同步时间'),
        sa.Column('creator', sa.String(length=64), nullable=False, comment='创建人'),
        sa.Column('create_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False,
                  comment='记录创建时间'),
        sa.Column('updater', sa.String(length=64), nullable=False, comment='更新人'),
        sa.Column('update_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False,
                  comment='记录更新时间'),
        sa.Column('deleted', sa.Integer(), nullable=False, comment='逻辑删除 0/1'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('moment_task_id', 'member_userid', name='uk_moment_task_member'),
        # 索引名带 momr 前缀（与 ORM 一致）：避免与既有 wecom_msg_receipt 的
        # idx_mr_member_userid 在 SQLite（索引名库级全局）撞名；MySQL 8.4 同样适用
        sa.Index('idx_momr_task_id', 'moment_task_id'),
        sa.Index('idx_momr_publish_status', 'publish_status'),
        sa.Index('idx_momr_member_userid', 'member_userid'),
        comment='朋友圈任务成员级回执（moment_task_id+member_userid 唯一）',
    )

    # ---------------- ③ 送达客户明细表 ----------------
    op.create_table(
        'wecom_moment_send_detail',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('moment_task_id', sa.BigInteger(), nullable=False, comment='关联朋友圈任务 id'),
        sa.Column('moment_id', sa.String(length=128), nullable=True, comment='企微朋友圈 id（冗余）'),
        sa.Column('member_userid', sa.String(length=64), nullable=False,
                  comment='执行成员 userid（由 get_moment_send_result 的 userid 请求参数补上）'),
        sa.Column('external_userid', sa.String(length=64), nullable=True,
                  comment='送达客户 external_userid（官方字段名，落库前 strip）'),
        sa.Column('target_key', sa.String(length=64), nullable=False,
                  comment='非空目标键 = external_userid（规避 SQLite NULL 唯一性陷阱）'),
        sa.Column('sync_time', sa.DateTime(), nullable=True, comment='同步时间'),
        sa.Column('creator', sa.String(length=64), nullable=False, comment='创建人'),
        sa.Column('create_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False,
                  comment='记录创建时间'),
        sa.Column('updater', sa.String(length=64), nullable=False, comment='更新人'),
        sa.Column('update_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False,
                  comment='记录更新时间'),
        sa.Column('deleted', sa.Integer(), nullable=False, comment='逻辑删除 0/1'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('moment_task_id', 'member_userid', 'target_key', name='uk_moment_detail_target'),
        sa.Index('idx_msd_task_id', 'moment_task_id'),
        sa.Index('idx_msd_member_userid', 'member_userid'),
        sa.Index('idx_msd_task_member', 'moment_task_id', 'member_userid'),
        comment='朋友圈送达客户明细（moment_task_id+member_userid+target_key 唯一）',
    )


def downgrade() -> None:
    op.drop_table('wecom_moment_send_detail')
    op.drop_table('wecom_moment_receipt')
    op.drop_table('wecom_moment_task')
