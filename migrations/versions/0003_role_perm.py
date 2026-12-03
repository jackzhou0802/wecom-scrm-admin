# -*- coding: utf-8 -*-
"""role_perm: 角色权限配置 + 账号级数据范围

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-25（设计文档 docs/role_perm_design_2026-11-25.md §3.1 / §5 T01）

说明：
- 本迁移只做 schema，不做数据：内置六角色与默认权限点由启动期
  app/role_service.seed_builtin_roles() 幂等落库（§7.8 数据 seeding 不写进迁移文件）。
- 只跑 MySQL（SQLite 本地开发由 app.db.init_tables 的 create_all + _ensure_added_columns 兜底），
  故主键用 sa.BigInteger()；时间戳 server_default 统一 sa.text('CURRENT_TIMESTAMP')。
- 不设外键（与全库「零外键」现状一致）；system_role_perm.role_code 与 system_user.role
  均为逻辑关联。
- downgrade 会删除自定义角色、角色权限点与账号级数据范围（system_user.data_scope_override），
  执行前必须备份。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 账号级数据范围：ROLE / SELF / DEPT / SUB / ALL；NULL 等价于 ROLE（存量行与防御）
    op.add_column(
        'system_user',
        sa.Column('data_scope_override', sa.String(length=8), nullable=True,
                  comment='账号级数据范围 ROLE/SELF/DEPT/SUB/ALL（NULL=ROLE 继承角色档位）'),
    )
    op.create_table(
        'system_role',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('code', sa.String(length=32), nullable=False, comment='角色编码（唯一，创建后不可改）'),
        sa.Column('name', sa.String(length=64), nullable=False, comment='角色名称'),
        sa.Column('data_scope', sa.String(length=8), server_default=sa.text("'SELF'"), nullable=False,
                  comment='角色数据可见域档位 SELF/DEPT/SUB/ALL'),
        sa.Column('builtin', sa.Integer(), nullable=False, comment='1 内置角色 / 0 自定义角色'),
        sa.Column('status', sa.Integer(), nullable=False, comment='1 启用 / 0 停用'),
        sa.Column('remark', sa.String(length=255), nullable=True, comment='备注'),
        sa.Column('creator', sa.String(length=64), nullable=False, comment='创建人'),
        sa.Column('create_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False,
                 comment='创建时间'),
        sa.Column('updater', sa.String(length=64), nullable=False, comment='更新人'),
        sa.Column('update_time', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False,
                 comment='更新时间'),
        sa.Column('deleted', sa.Integer(), nullable=False, comment='逻辑删除 0/1'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('code', name='uk_role_code'),
        comment='角色（内置六角色 + 自定义角色，权限点可配置）',
    )
    op.create_table(
        'system_role_perm',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('role_code', sa.String(length=32), nullable=False,
                  comment='角色编码（逻辑关联 system_role.code）'),
        sa.Column('perm', sa.String(length=64), nullable=False,
                  comment='权限点编码，如 wecom:customer:read'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('role_code', 'perm', name='uk_role_perm'),
        comment='角色-权限点关系（逻辑关联 system_role.code）',
    )


def downgrade() -> None:
    op.drop_table('system_role_perm')
    op.drop_table('system_role')
    op.drop_column('system_user', 'data_scope_override')
