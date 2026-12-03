# -*- coding: utf-8 -*-
"""数据库基础设施：SQLAlchemy 2.0 engine / Session / Base（MySQL-only 架构 2026-11-27）。

- 连接串解析（v2：SQLite 本地兜底已移除，全面 MySQL）：
  1. `DATABASE_URL` 环境变量**必填**（首次引导；缺失直接启动失败并给出配置指引）；
  2. 在 env 引导连接上探测业务库 `system_db_config`（status=1）的启用配置，
     有则切换为表配置（密码用 KEK/DEK 信封解密）——配置页切库 + 重启生效；
  3. 探测失败（表不存在/解密失败）告警并沿用 env 连接，绝不阻断启动。
- **方言边界**：生产运行链路仅 MySQL（非 mysql 引导连接不做表配置切换）；
  SQLite 引擎分支与 ORM upsert 回退**仅为测试方言保留**（测试经 env 注入
  sqlite URL + create_all 建表），生产不会走到。
- MySQL 引擎参数：pool_size=10 / max_overflow=20 / pool_pre_ping / pool_recycle=3600 /
  charset=utf8mb4（对冲 MySQL 8 wait_timeout 与网络抖动）。
- 防御口径：配置表读取时若 KEK 缺失/解密失败/表不存在，告警并沿用 env 引导连接，
  不阻断启动；日志零明文。
- `build_engine_from_config(cfg)` 为纯函数，供配置页测试连接端点与未来热切换共用。
"""
import logging
import os
from pathlib import Path
from typing import Any, Generator, Optional

from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

logger = logging.getLogger("wecom.db")

# 项目根目录 = app/ 的上一级
BASE_DIR = Path(__file__).resolve().parent.parent

# 默认本地 SQLite 已移除（MySQL-only 2026-11-27）：DATABASE_URL 必填
# （SQLite URL 仅测试方言经 env 注入，见 _create_engine_for_url 注释）

# 当前生效来源标注：env 环境变量（引导） / table 库内启用配置
DB_SOURCE_ENV = "env"
DB_SOURCE_TABLE = "table"


class Base(DeclarativeBase):
    """所有 ORM 模型的公共基类（SQLAlchemy 2.0 声明式）。"""


def _create_engine_for_url(url: str, *, pool_size: int = 10) -> Engine:
    """按 dialect 创建 engine：MySQL 启用连接池/utf8mb4 参数。

    SQLite 分支**仅为测试方言保留**（测试经 env 注入 sqlite URL + create_all
    建表），生产运行链路不会出现 sqlite URL。
    """
    is_sqlite = url.startswith("sqlite")
    if is_sqlite:
        db_dir = Path(url.replace("sqlite:///", "", 1)).resolve().parent
        db_dir.mkdir(parents=True, exist_ok=True)
        return create_engine(
            url,
            echo=False,
            future=True,
            connect_args={"check_same_thread": False},
        )
    kwargs: dict[str, Any] = {
        "echo": False,
        "future": True,
        "pool_size": pool_size,
        "max_overflow": 20,
        "pool_pre_ping": True,
        "pool_recycle": 3600,
    }
    if url.startswith("mysql"):
        kwargs["connect_args"] = {"charset": "utf8mb4"}
    return create_engine(url, **kwargs)


def build_engine_from_config(cfg: Any) -> Engine:
    """由 DB 配置对象构建独立 engine（纯函数，不影响主 engine）。

    cfg 需具备 db_type/host/port/database_name/username/password_enc/pool_size 属性
    （app.models.WeComDbConfig 或具备同名属性的轻量对象）。
    密码为信封密文元组，此处解密仅内存短暂持有，不落日志。
    仅支持 mysql（SQLite 配置类型已于 2026-11-27 随配置页一并移除）。
    """
    from app.crypto import EnvelopeCipher  # 延迟导入，避免循环依赖

    db_type = getattr(cfg, "db_type", "mysql")
    pool_size = int(getattr(cfg, "pool_size", 10) or 10)
    if db_type != "mysql":
        raise ValueError(f"不支持的数据库类型: {db_type}（仅支持 mysql）")
    password = ""
    if getattr(cfg, "password_enc", None):
        password = EnvelopeCipher().decrypt(cfg.password_enc)
    from urllib.parse import quote_plus

    user = quote_plus(cfg.username or "")
    pwd = quote_plus(password)
    host = cfg.host or "127.0.0.1"
    port = int(cfg.port or 3306)
    url = (
        f"mysql+pymysql://{user}:{pwd}@{host}:{port}/{cfg.database_name}"
        f"?charset=utf8mb4"
    )
    return _create_engine_for_url(url, pool_size=pool_size)


def _load_active_db_url_from_table(meta_engine: Engine) -> Optional[str]:
    """在引导连接上探测 system_db_config 中 status=1 的启用配置并拼装连接串。

    - 仅对 **mysql 引导连接** 生效（SQLite 引导 = 测试方言，直接返回 None，
      保持测试经 env 注入的既有语义）；配置表本身随 alembic 迁移建在业务 MySQL。
    - 防御口径：表不存在（首次启动/全新库）→ None（沿用 env 引导连接）；
      KEK 缺失/解密失败 → 明确告警「存在启用的 MySQL 配置但无法解密，沿用 env」，
      返回 None，不阻断启动；日志绝不出现明文/密文。
    """
    if meta_engine.dialect.name != "mysql":
        return None  # 测试方言（sqlite 引导）不做表配置切换
    try:
        insp = inspect(meta_engine)
        if not insp.has_table("system_db_config"):
            return None
        from sqlalchemy import text

        with meta_engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT db_type, host, port, database_name, username, "
                    "password_enc, pool_size FROM system_db_config "
                    "WHERE status=1 AND deleted=0 ORDER BY id DESC LIMIT 1"
                )
            ).first()
        if row is None:
            return None

        class _Cfg:  # 轻量配置视图，复用 build_engine_from_config 的拼装逻辑
            pass

        cfg = _Cfg()
        (cfg.db_type, cfg.host, cfg.port, cfg.database_name,
         cfg.username, cfg.password_enc, cfg.pool_size) = row
        try:
            tmp_engine = build_engine_from_config(cfg)
        except Exception as exc:  # noqa: BLE001  含 CryptoConfigError/InvalidTag/ValueError
            logger.warning(
                "存在启用的 %s 数据库配置但无法解密/拼装（%s），沿用 env 引导连接",
                cfg.db_type, type(exc).__name__,
            )
            return None
        # SQLAlchemy str(url)/引擎默认会把密码遮成 ***，必须 hide_password=False
        # 否则重启后用表配置连 MySQL 会变成 Access denied（密码字面量 ***）
        url = tmp_engine.url.render_as_string(hide_password=False)
        tmp_engine.dispose()
        return url
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 system_db_config 启用配置失败（%s），沿用 env 引导连接",
                       type(exc).__name__)
        return None


def _resolve_database_url() -> tuple[str, str]:
    """连接串解析（MySQL-only）：DATABASE_URL 必填引导 + 表配置可切换。

    - env 缺失 → RuntimeError 启动失败（SQLite 本地兜底已移除，见模块 docstring）
    - env 为 mysql 时探测业务库 system_db_config(status=1)：有启用配置则切换
      （source=table，配置页切库 + 重启生效）；探测失败沿用 env（source=env）
    """
    env_url = os.getenv("DATABASE_URL")
    if not env_url:
        raise RuntimeError(
            "DATABASE_URL 未设置：MySQL-only 架构要求显式注入业务库连接串"
            "（示例 mysql+pymysql://user:pwd@host:3306/scrm?charset=utf8mb4）"
        )
    meta_engine = _create_engine_for_url(env_url)
    try:
        table_url = _load_active_db_url_from_table(meta_engine)
    finally:
        meta_engine.dispose()
    if table_url:
        return table_url, DB_SOURCE_TABLE
    return env_url, DB_SOURCE_ENV


DATABASE_URL, DB_SOURCE = _resolve_database_url()
engine = _create_engine_for_url(DATABASE_URL)

# expire_on_commit=False：commit 后不再把 ORM 对象属性全部置「过期」，
# 免掉后续属性访问的隐式按行 refresh SELECT（长会话同步引擎与统计路由
# 多次 commit 的隐性放大；架构师审查 2026-11-27 P2）。请求级 get_db 会话
# 用完即弃，不存在跨请求读到陈旧内存对象的问题。
SessionLocal = sessionmaker(
    bind=engine, autoflush=False, autocommit=False, future=True,
    expire_on_commit=False,
)


def get_db() -> Generator[Session, None, None]:
    """FastAPI 依赖：请求级 Session，用完即还。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_tables() -> None:
    """建表入口：按「方言」分流（w10 迁移设计 §1.3；MySQL-only 2026-11-27）。

    - MySQL（生产唯一方言）：schema 只由 `alembic upgrade head` 建立，启动仅做
      alembic_version 存在性校验（缺失告警不阻断），绝不 create_all —— 从根上
      消灭 create_all 与 Alembic 双轨冲突（schema 与版本号脱节）。
    - SQLite（**仅测试方言**：本地/单测 env 注入 sqlite URL）：沿用 create_all +
      增量补列/补索引兜底（既有测试行为不变）。生产不会走到该分支。
    """
    from app import models  # noqa: F401  确保模型注册

    if not DATABASE_URL.startswith("sqlite"):
        _verify_alembic_schema()
        return

    # SQLite（本地兜底 / env 注入的测试库）：保留既有行为，开箱即用
    Base.metadata.create_all(bind=engine)
    _ensure_added_columns()
    _ensure_added_indexes()


def _verify_alembic_schema() -> None:
    """MySQL 启动校验：alembic_version 表存在即视为已由迁移接管；缺失告警不阻断。

    防御口径（team-lead 裁决）：迁移遗漏只告警不阻断启动（与 _load_active_db_url_from_table
    失败回退口径一致），生产部署文档把 `alembic upgrade head` 定为强制前置。
    """
    try:
        insp = inspect(engine)
        if insp.has_table("alembic_version"):
            logger.info("已检测到 alembic_version，schema 由 Alembic 管理")
        else:
            logger.warning(
                "MySQL 库未检测到 alembic_version，请先执行 `alembic upgrade head` 建立 schema"
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Alembic 版本表校验失败（%s），请确认已执行迁移", type(exc).__name__)


def _ensure_added_columns() -> None:
    """增量补列：create_all 不会给已存在的表加新列（W3 存量库平滑升级）。

    只做加法（ALTER TABLE ADD COLUMN，默认 NULL），绝不修改/删除既有列与数据。
    当前补列清单：
    - system_user.dept_scope（W3 行级数据权限）
    - wecom_access_config.callback_token_enc / callback_aes_key_enc（W10 回调凭据，T4 启用）
    - system_user.data_scope_override（角色权限配置：账号级数据范围；补列类型用通用 VARCHAR(8)）
    """
    from sqlalchemy import inspect, text

    pending = [
        ("system_user", "dept_scope", "BIGINT"),
        ("wecom_access_config", "callback_token_enc", "TEXT"),
        ("wecom_access_config", "callback_aes_key_enc", "TEXT"),
        ("system_user", "data_scope_override", "VARCHAR(8)"),
    ]
    insp = inspect(engine)
    for table, column, ddl_type in pending:
        if not insp.has_table(table):
            continue
        existing = {c["name"] for c in insp.get_columns(table)}
        if column in existing:
            continue
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))
        # SQLite 的 PRAGMA/DDL 后刷新 inspector 缓存
        insp = inspect(engine)
        logger.warning("已为存量表 %s 增量添加列 %s（不触碰既有数据）", table, column)


def _ensure_added_indexes() -> None:
    """增量补索引：create_all 不会给已存在的表补建新增索引（W4 P1 性能修复）。

    对比 metadata 中定义的索引与库内实际索引名，缺失即补建
    （SQLite/MySQL 的 CREATE INDEX 均按 dialect 编译，幂等可重入；
    失败仅告警不阻断启动——索引缺失影响性能不影响正确性）。
    例：wecom_customer_follow 的 (customer_id, status) 复合索引对存量库补建。
    """
    from sqlalchemy import inspect

    for table_name in sorted(Base.metadata.tables):
        table = Base.metadata.tables[table_name]
        if not table.indexes:
            continue
        insp = inspect(engine)
        if not insp.has_table(table_name):
            continue  # 新表由 create_all 全量建（含索引）
        existing = {ix["name"] for ix in insp.get_indexes(table_name)}
        for ix in sorted(table.indexes, key=lambda i: i.name or ""):
            if not ix.name or ix.name in existing:
                continue
            try:
                ix.create(bind=engine)
                existing.add(ix.name)
                logger.warning("已为存量表 %s 增量创建索引 %s", table_name, ix.name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("索引 %s.%s 补建失败（可能已存在，不影响正确性）: %s",
                               table_name, ix.name, exc)
