# -*- coding: utf-8 -*-
"""数据库一键初始化脚本：建库（utf8mb4，幂等） + Alembic 迁移（upgrade head）。

职责边界（严格限定，与旧 `scripts/migrate_sqlite_to_mysql.py` 不同）：
- 旧脚本是「SQLite → MySQL 数据搬运」（create_all + 流式复制），与新版 Alembic
  决策冲突，本脚本绝不复用其逻辑，也绝不改它。
- 本脚本只做两件事：
  1. 在目标 MySQL 实例上「幂等建库」（CREATE DATABASE IF NOT EXISTS，utf8mb4，
     MySQL 8 用 0900_ai_ci，8.0 以下/MariaDB 回退 utf8mb4_general_ci）；
  2. 调用 Alembic `upgrade head` 建立全部 schema（34 张业务表 + alembic_version）。
- 不做任何数据 seed / 业务初始化，schema 只由 Alembic 迁移建立（绝不 create_all）。

连接串单一来源：复用 `app.db._resolve_database_url()`（env DATABASE_URL →
system_db_config 表 → SQLite 兜底），不另写连接串解析逻辑；本脚本仅在必要时
把「显式传入/覆盖后的连接串」临时注入 `DATABASE_URL` 环境变量，使
`migrations/env.py` 走同一条 `_resolve_database_url()` 路径。

用法（在 wecom-admin 目录下，或任意目录均可用绝对路径调用）：
    # 只打印执行计划（不连库）
    python scripts/init_db.py --dry-run

    # 通过环境变量提供真实 MySQL 连接串后真正建库 + 迁移
    set DATABASE_URL=mysql+pymysql://root:xxx@127.0.0.1:3306/scrm?charset=utf8mb4
    python scripts/init_db.py

    # 也可通过 --database-url 参数传入（优先级高于环境变量），并覆盖库名
    python scripts/init_db.py --database-url "mysql+pymysql://root:xxx@127.0.0.1:3306/scrm?charset=utf8mb4" --db-name scrm_qa

    # 只建库不迁移 / 危险重建（需交互确认 yes）
    python scripts/init_db.py --skip-migrate
    python scripts/init_db.py --drop

安全约束：密码绝不打印明文（打印连接串一律脱敏为 ***）；--drop 必须交互确认
`yes`；任何失败清晰报错并返回非零退出码。
"""
import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Optional

# 允许从项目根或任意目录直接运行：把项目根（scripts/ 的上一级）加入 sys.path，
# 保证 `import app.db` / `import app.models` 在 env.py 与脚本内都能解析。
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import create_engine, inspect, text  # noqa: E402
from sqlalchemy.engine import URL, make_url  # noqa: E402

# 复用连接串单一来源（三级优先级：env → system_db_config 表 → SQLite 兜底）
from app.db import _resolve_database_url  # noqa: E402

logger = logging.getLogger("init_db")


def _setup_logging() -> None:
    """初始化/重置日志配置。

    统一 INFO 输出到 stderr。force=True 用于覆盖 `migrations/env.py` 中
    `fileConfig()`（disable_existing_loggers=True）对日志的改动，并恢复本脚本
    logger 的启用态，保证迁移前后打印风格一致。
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        force=True,
    )
    logging.getLogger("init_db").disabled = False


def parse_args() -> argparse.Namespace:
    """解析命令行参数。

    支持的参数：
    - --database-url：显式传入 MySQL 连接串（可选，优先级最高）。
    - --db-name：覆盖连接串中解析出的目标库名（可选）。
    - --drop：危险选项，建库前先 DROP DATABASE IF EXISTS（需交互确认 yes）。
    - --dry-run：只打印执行计划，不实际连接/建库/迁移。
    - --skip-migrate：只建库，不跑 Alembic 迁移。
    """
    parser = argparse.ArgumentParser(
        description="数据库一键初始化：建库（utf8mb4，幂等）+ Alembic upgrade head",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help=(
            "MySQL 连接串（mysql+pymysql://user:pwd@host:3306/db?charset=utf8mb4）。"
            "不传则复用 app.db._resolve_database_url()（env → system_db_config 表 → "
            "SQLite 兜底）。传入时临时注入 DATABASE_URL 环境变量，仍走同一解析路径。"
        ),
    )
    parser.add_argument(
        "--db-name",
        default=None,
        help="覆盖连接串中的目标库名（可选，默认使用连接串解析出的库名）",
    )
    parser.add_argument(
        "--drop",
        action="store_true",
        help="危险：建库前先 DROP DATABASE IF EXISTS（需交互输入 yes 确认，否则中止）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要执行的步骤（解析结果 / 建库 SQL / 迁移命令），不实际执行",
    )
    parser.add_argument(
        "--skip-migrate",
        action="store_true",
        help="只建库，不跑 Alembic 迁移",
    )
    return parser.parse_args()


def _escape_ident(name: str) -> str:
    """转义反引号，避免库名中的 ` 破坏 DDL 语句（MySQL 标识符用 `` 转义）。"""
    return name.replace("`", "``")


def build_create_database_sql(dbname: str, collation: str) -> str:
    """生成幂等的 CREATE DATABASE 语句（utf8mb4 + 指定排序规则）。

    纯函数：不连库、不打印密码，便于 dry-run 展示与单元自测。
    """
    return (
        f"CREATE DATABASE IF NOT EXISTS `{_escape_ident(dbname)}` "
        f"DEFAULT CHARACTER SET utf8mb4 COLLATE {collation};"
    )


def build_drop_database_sql(dbname: str) -> str:
    """生成 DROP DATABASE IF EXISTS 语句（--drop 使用）。"""
    return f"DROP DATABASE IF EXISTS `{_escape_ident(dbname)}`;"


def _build_server_url(url_obj: URL, *, hide_password: bool = False) -> str:
    """构造「不带库名」的服务器连接串（保留 charset 等查询参数）。

    用 URL.create 重建而非 url_obj.set(database=None)：实测 SQLAlchemy 2.0 的
    set(database=None) 不会真正移除库名，而 URL.create 不传 database 能渲染出
    干净的 `mysql+pymysql://user:pwd@host:3306?charset=utf8mb4`（无尾部斜杠）。
    hide_password=True 时密码渲染为 ***（用于打印脱敏）。
    """
    return URL.create(
        drivername=url_obj.drivername,
        username=url_obj.username,
        password=url_obj.password,
        host=url_obj.host,
        port=url_obj.port,
        query=url_obj.query,
    ).render_as_string(hide_password=hide_password)


def _resolve_target_url() -> Optional[tuple[URL, str, str]]:
    """复用 `app.db._resolve_database_url()` 解析目标连接串，并校验必须是 MySQL。

    返回 (URL 对象, 明文原始连接串, 来源标识)；非 MySQL（如 SQLite 兜底）或解析
    失败时打印清晰错误并返回 None，由 main 转为非零退出码。
    """
    raw_url, source = _resolve_database_url()
    try:
        url_obj = make_url(raw_url)
    except Exception as exc:  # noqa: BLE001  捕获一切解析异常，避免脚本崩溃无提示
        logger.error("连接串解析失败（%s）：%s", type(exc).__name__, exc)
        return None
    if not url_obj.drivername.startswith("mysql"):
        logger.error(
            "解析到的连接串不是 MySQL（%s，来源=%s）。本脚本仅负责 MySQL 建库 + "
            "Alembic 迁移，请通过 DATABASE_URL 环境变量或 --database-url 参数提供 "
            "MySQL 连接串后重试。",
            url_obj.render_as_string(hide_password=True),
            source,
        )
        return None
    return url_obj, raw_url, source


def _print_resolved_info(
    url_obj: URL, final_url_obj: URL, server_url_mask: str, source: str
) -> None:
    """打印解析出的连接信息（密码脱敏为 ***）。

    只打印 host/port/user/dbname/驱动/来源与脱敏连接串，绝不打印明文密码。
    """
    logger.info("========== 连接信息（密码已脱敏） ==========")
    logger.info("连接串来源: %s（env / table / sqlite-fallback）", source)
    logger.info("驱动/方言: %s", url_obj.drivername)
    logger.info("主机: %s", url_obj.host or "(未指定)")
    logger.info("端口: %s", url_obj.port or 3306)
    logger.info("用户名: %s", url_obj.username or "(空)")
    logger.info("密码: %s", "***" if url_obj.password else "(空)")
    logger.info("目标库: %s", final_url_obj.database)
    logger.info("完整连接串(脱敏): %s", final_url_obj.render_as_string(hide_password=True))
    logger.info("服务器连接串(脱敏, 不带库名): %s", server_url_mask)
    logger.info("==========================================")


def _print_dry_run_plan(
    args: argparse.Namespace, dbname: str, server_url_mask: str
) -> None:
    """dry-run：只打印将要执行的步骤（建库/迁移计划），不实际连接或执行。"""
    logger.info("========== [dry-run] 执行计划（不实际执行） ==========")
    if args.drop:
        logger.info("1. [危险] 先删除库（运行时需交互输入 yes 确认）: %s",
                    build_drop_database_sql(dbname))
    logger.info(
        "2. 建库 SQL（排序规则运行时探测：MySQL 8 → utf8mb4_0900_ai_ci，"
        "否则 utf8mb4_general_ci）:"
    )
    logger.info("   %s", build_create_database_sql(dbname, "utf8mb4_0900_ai_ci"))
    logger.info("   服务器连接串(脱敏, 不带库名): %s", server_url_mask)
    if args.skip_migrate:
        logger.info("3. [--skip-migrate] 跳过 Alembic 迁移")
    else:
        logger.info("3. 迁移命令: alembic upgrade head（编程式 command.upgrade，复用 migrations/env.py）")
    logger.info("=====================================================")


def _database_exists(engine, dbname: str) -> bool:
    """查询 information_schema 判断目标库是否已存在。"""
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT COUNT(*) FROM information_schema.SCHEMATA "
                "WHERE SCHEMA_NAME = :name"
            ),
            {"name": dbname},
        ).scalar()
    return bool(row)


def _database_table_count(engine, dbname: str) -> int:
    """统计目标库内基础表数量（用于「已有表」提示，避免误覆盖感知）。"""
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = :name AND TABLE_TYPE = 'BASE TABLE'"
            ),
            {"name": dbname},
        ).scalar()
    return int(row or 0)


def _warn_if_existing_tables(engine, dbname: str) -> None:
    """建库前检查库是否已存在、是否已有表，已有表时提示但不覆盖。"""
    if not _database_exists(engine, dbname):
        logger.info("目标库 %s 不存在，将新建", dbname)
        return
    count = _database_table_count(engine, dbname)
    if count:
        logger.warning(
            "目标库 %s 已存在且已有 %d 张表，本次不覆盖数据，仅执行迁移"
            "（如需删除重建请显式加 --drop）",
            dbname,
            count,
        )
    else:
        logger.info("目标库 %s 已存在但为空，将复用", dbname)


def _probe_collation(engine) -> str:
    """探测服务器支持的 utf8mb4 排序规则。

    MySQL 8 支持 utf8mb4_0900_ai_ci（8.0 默认），8.0 以下 / MariaDB 不支持，
    回退 utf8mb4_general_ci。探测失败也安全回退 general_ci，保证建库不因
    collation 探测异常而中断。
    """
    try:
        with engine.connect() as conn:
            found = conn.execute(
                text(
                    "SELECT COUNT(*) FROM information_schema.COLLATIONS "
                    "WHERE COLLATION_NAME = 'utf8mb4_0900_ai_ci'"
                )
            ).scalar()
        if found:
            logger.info("探测到服务器支持 utf8mb4_0900_ai_ci（MySQL 8）")
            return "utf8mb4_0900_ai_ci"
    except Exception as exc:  # noqa: BLE001  探测失败不阻断，回退通用排序规则
        logger.warning(
            "探测 utf8mb4_0900_ai_ci 失败（%s），回退 utf8mb4_general_ci",
            type(exc).__name__,
        )
    logger.info("回退使用 utf8mb4_general_ci（MySQL 8.0 以下 / MariaDB）")
    return "utf8mb4_general_ci"


def _execute_ddl(engine, sql: str, action: str) -> None:
    """执行一条 DDL（建库/删库），失败抛出异常由上层统一报错退出非零。"""
    with engine.begin() as conn:
        conn.execute(text(sql))
    logger.info("%s 执行完成", action)


def _drop_database(engine, dbname: str) -> None:
    """删除目标库（IF EXISTS，幂等）。仅由 --drop 且交互确认后调用。"""
    _execute_ddl(engine, build_drop_database_sql(dbname), "删除库")


def _confirm_drop() -> bool:
    """交互确认 --drop：非交互环境拒绝执行，输入非 yes 也拒绝。"""
    if not sys.stdin.isatty():
        logger.error("--drop 需交互确认，但标准输入不是终端（非交互环境），拒绝执行")
        return False
    try:
        answer = input("输入 yes 确认删除并重建库: ").strip()
    except (EOFError, KeyboardInterrupt):
        logger.error("未能读取确认输入，拒绝执行 --drop")
        return False
    if answer != "yes":
        logger.warning("确认输入不是 yes（得到 %r），已取消 --drop", answer)
        return False
    return True


def _run_alembic_upgrade(final_url: str) -> None:
    """编程式执行 Alembic `upgrade head`，确保与 `migrations/env.py` 走同一路径。

    - 用绝对路径构造 Alembic Config 并覆盖 script_location / prepend_sys_path，
      消除对调用方 cwd 的依赖。
    - 临时把「最终连接串（含 --db-name 覆盖）」注入 DATABASE_URL 环境变量，
      使 env.py 的 `_resolve_database_url()` 返回同一目标库（连接串单一来源不变），
      执行完再恢复环境变量原值。
    """
    from alembic import command  # 延迟导入，避免脚本 import 阶段强依赖 alembic
    from alembic.config import Config

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    cfg.set_main_option("prepend_sys_path", str(PROJECT_ROOT))

    prev_env = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = final_url
    try:
        logger.info("开始执行 Alembic 迁移: upgrade head")
        command.upgrade(cfg, "head")
        logger.info("Alembic 迁移完成")
    finally:
        if prev_env is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_env


def _list_tables(url_str: str) -> list[str]:
    """用 SQLAlchemy inspector 列出目标库全部表名（含 alembic_version）。"""
    engine = create_engine(url_str, echo=False, future=True)
    try:
        return sorted(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def _print_tables_summary(tables: list[str]) -> None:
    """打印迁移后表数量与清单（只打印不硬断言，既有库表数可能不同）。"""
    logger.info("========== 迁移后表清单核对 ==========")
    logger.info("目标库当前共 %d 张表", len(tables))
    for name in tables:
        logger.info("  - %s", name)
    logger.info(
        "提示：全新库预期 34 张业务表 + alembic_version = 35 张；"
        "既有库表数可能不同，以上仅作参考。"
    )
    logger.info("======================================")


def main() -> int:
    """脚本主流程：解析参数 → 校验连接串 → 建库 → 迁移 → 结果核对。"""
    args = parse_args()
    _setup_logging()

    # 显式传入连接串时，注入 env 让 _resolve_database_url 走 env 优先级（单一来源不变）
    if args.database_url:
        os.environ["DATABASE_URL"] = args.database_url

    resolved = _resolve_target_url()
    if resolved is None:
        return 1
    url_obj, _raw_url, source = resolved

    # 目标库名：--db-name 覆盖，否则用连接串解析出的库名
    dbname = args.db_name or url_obj.database
    if not dbname:
        logger.error("连接串中缺少数据库名，请通过 --db-name 指定目标库")
        return 1

    # 应用 --db-name 覆盖后的最终连接串（含明文密码，仅供内部连接，不打印）
    final_url_obj = url_obj.set(database=dbname)
    final_url = final_url_obj.render_as_string(hide_password=False)
    server_url_mask = _build_server_url(url_obj, hide_password=True)

    _print_resolved_info(url_obj, final_url_obj, server_url_mask, source)

    if args.dry_run:
        _print_dry_run_plan(args, dbname, server_url_mask)
        return 0

    # 连接「不带库名」的服务器串：建库 / 删库 / 探测 collation / 查 information_schema
    server_url = _build_server_url(url_obj, hide_password=False)
    server_engine = create_engine(server_url, echo=False, future=True, pool_pre_ping=True)
    try:
        if args.drop:
            if not _confirm_drop():
                return 1
            _drop_database(server_engine, dbname)
        else:
            _warn_if_existing_tables(server_engine, dbname)

        collation = _probe_collation(server_engine)
        create_sql = build_create_database_sql(dbname, collation)
        logger.info("建库 SQL: %s", create_sql)
        _execute_ddl(server_engine, create_sql, "建库")
        logger.info("目标库 %s 已就绪（幂等，已存在则复用）", dbname)

        if args.skip_migrate:
            logger.info("--skip-migrate：已跳过 Alembic 迁移")
        else:
            _run_alembic_upgrade(final_url)
            # env.py 的 fileConfig 会改动日志，重置后打印核对结果
            _setup_logging()

        tables = _list_tables(final_url)
        _print_tables_summary(tables)
        return 0
    except Exception as exc:  # noqa: BLE001  统一兜底：清晰报错 + 非零退出，不静默
        logger.error("初始化失败：%s", exc, exc_info=True)
        return 1
    finally:
        server_engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
