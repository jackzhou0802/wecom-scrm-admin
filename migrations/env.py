# -*- coding: utf-8 -*-
"""Alembic 迁移运行入口（chatarchive_mysql_alembic_design.md §1.6）。

- 连接串单一来源：复用 `app.db._resolve_database_url()`，禁止各自解析 env / 各自硬编码。
- `target_metadata = Base.metadata`：必须 `import app.models` 把 28+6 张模型全部注册进
  metadata，autogenerate 才能 diff 出全部表。
- 同步 engine：pymysql 为同步驱动，用 NullPool 避免迁移进程常驻连接（勿用 app 的异步语义）。
"""
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.db import Base, _resolve_database_url
import app.models  # noqa: F401  触发 28+6 模型注册

# Alembic Config 对象，供访问 ini 值
config = context.config

# 解析 alembic.ini 中的日志配置（若存在）
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 目标元数据：app.db.Base 上注册的全部表
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """离线模式：仅生成 SQL（不连库），连接串复用 _resolve_database_url。"""
    url, _source = _resolve_database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """在线模式：同步 engine（pymysql）+ NullPool，执行迁移。

    MySQL 下强制 connect_args charset=utf8mb4（与 app/db.py 同口径），
    保证中文表/列 comment 与正文以 utf8mb4 落库，不被连接默认字符集截断。
    """
    url, _source = _resolve_database_url()
    engine_kwargs: dict = {"poolclass": NullPool, "future": True}
    if url.startswith("mysql"):
        engine_kwargs["connect_args"] = {
            "charset": "utf8mb4",
            "init_command": "SET SESSION lock_wait_timeout=15",
        }
    connectable = create_engine(url, **engine_kwargs)
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
