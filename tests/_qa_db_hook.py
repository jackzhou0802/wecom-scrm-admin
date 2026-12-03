# -*- coding: utf-8 -*-
"""QA 数据库连接钩子：MySQL 回归通过 SCRM_TEST_DATABASE_URL 注入。

用法（每个测试脚本顶部，必须在 import app 之前）::

    import tests._qa_db_hook  # noqa: F401

行为：
  - 若环境变量 SCRM_TEST_DATABASE_URL 已设置 → 把它赋给 DATABASE_URL，
    使 app.db 在 import 时按注入 DSN 建 engine（默认 sqlite 行为不变）。
  - 若未设置 → 什么都不做，保持原测试脚本的 sqlite 默认。
  - 同时把 SCRM_TEST_DB_LABEL 设为 "mysql" / "sqlite"，供测试脚本
    在报告中标注当前跑的是哪个 dialect（可选读取）。

注意：
  - 本模块只负责 env 注入，不 import app，也不建 engine。
  - 测试脚本仍然保留自己原有的 `os.environ["DATABASE_URL"] = "sqlite:///..."`
    行——钩子优先级高于它（因为 hook 在 PROJECT_DIR 计算前运行，先把
    DATABASE_URL 写进 os.environ；测试脚本里若再硬编码 sqlite，则钩子失效）。
  - 因此：给所有测试脚本加钩子时，必须**同时**把它们原有的
    `os.environ["DATABASE_URL"] = "sqlite:///..."` 行改为
    `os.environ.setdefault("DATABASE_URL", "sqlite:///...")`，
    让 env 已注入时不被覆盖。
"""
import os

_INJECTED = os.getenv("SCRM_TEST_DATABASE_URL", "").strip()

if _INJECTED:
    # 优先尊重既有 DATABASE_URL（部分场景外部脚本已显式注入）
    os.environ["DATABASE_URL"] = _INJECTED
    # 给测试脚本一个 dialect 标签，便于在报告中区分
    if _INJECTED.startswith("mysql"):
        os.environ.setdefault("SCRM_TEST_DB_LABEL", "mysql")
    elif _INJECTED.startswith("postgresql"):
        os.environ.setdefault("SCRM_TEST_DB_LABEL", "postgresql")
    else:
        os.environ.setdefault("SCRM_TEST_DB_LABEL", "other")
else:
    os.environ.setdefault("SCRM_TEST_DB_LABEL", "sqlite")


def reset_mysql_qa_if_needed() -> None:
    """MySQL 模式下清空当前 DSN 指向的 QA 库全部表并重建 schema。

    仅在以下条件下生效：
      1. os.environ["DATABASE_URL"] 以 mysql 开头；
      2. 库名包含 "qa"（防呆：绝不触碰业务库 scrm）。

    在 sqlite 模式下什么都不做。

    重建口径（W11 Alembic 双轨）：
      MySQL 下 `app.db.init_tables()` 只校验 alembic_version 存在性、绝不 create_all，
      因此 reset 后必须执行 `alembic upgrade head` 重建 schema，否则所有测试脚本
      直插/服务子进程都会撞 "Table ... doesn't exist"。
    """
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("mysql"):
        return
    from urllib.parse import urlparse
    parsed = urlparse(db_url.replace("mysql+pymysql://", "mysql://"))
    db_name = parsed.path.lstrip("/")
    if "qa" not in db_name.lower():
        raise RuntimeError(f"拒绝清理非 QA 库: {db_name}")

    import pymysql
    con = pymysql.connect(
        host=parsed.hostname or "127.0.0.1",
        port=parsed.port or 3306,
        user=parsed.username,
        password=parsed.password,
        database=db_name,
        charset="utf8mb4",
    )
    try:
        cur = con.cursor()
        cur.execute("SET FOREIGN_KEY_CHECKS=0")
        cur.execute("SHOW TABLES")
        tables = [r[0] for r in cur.fetchall()]
        for t in tables:
            cur.execute(f"DROP TABLE IF EXISTS `{t}`")
        cur.execute("SET FOREIGN_KEY_CHECKS=1")
        con.commit()
        cur.close()
    finally:
        con.close()
    # 等待 MySQL DDL metadata 锁完全释放（避免与子进程迁移并发冲突：
    # "was skipped since its definition is being modified by concurrent DDL statement"）
    import time
    time.sleep(0.5)

    # 重建 schema：复用 Alembic 迁移（与生产部署口径一致，绝不 create_all）
    _run_alembic_upgrade()


def _run_alembic_upgrade() -> None:
    """在子进程执行 `alembic upgrade head`（PROJECT_DIR=wecom-admin）。

    迁移入口 `migrations/env.py` 复用 `app.db._resolve_database_url()`，
    因此只需继承当前 os.environ（已含 DATABASE_URL / SCRM_KEK）即可对准目标库。
    失败时抛出 RuntimeError，绝不静默吞掉 schema 缺失。
    """
    import subprocess
    import sys
    from pathlib import Path

    project_dir = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    # 显式去重噪声，保持迁移日志可读
    env.setdefault("PYTHONUNBUFFERED", "1")
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(project_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "alembic upgrade head 失败，QA 库 schema 未就绪：\n" + completed.stdout[-4000:]
        )


# ===========================================================================
# 抽象 DB 访问层：qa_execute / qa_query / qa_connect
# ===========================================================================
# 设计口径：
#   - SQL 占位符统一书写为 `?`（sqlite3 风格），抽象层按方言自动转换：
#       sqlite3 → 原样 `?`
#       pymysql → 转为 `%s`
#   - LIKE 中的字面 % 在 pymysql 下需双写转义（%%）；调用方无需关心，
#     由本层在转换时统一处理。
#   - 返回值结构与 sqlite3 原生 cursor 对齐：fetchall() 返回 list[tuple]。
#   - 写入场景（INSERT/UPDATE/DELETE/DDL）默认 commit；只读场景不 commit。
#   - 不提供 mode=ro 区分（MySQL 下无等价概念），调用方按只读使用即可。
# ===========================================================================

def _convert_sql_for_mysql(sql: str) -> str:
    """把 sqlite 风格 SQL 转为 pymysql 兼容形式。

    转换规则：
      1. `?` → `%s`（占位符）
      2. 字符串字面量内的 `%` 双写为 `%%`（避免被 pymysql 当作占位符）
      3. `INSERT OR IGNORE INTO` → `INSERT IGNORE INTO`
      4. `INSERT OR REPLACE INTO` → `REPLACE INTO`
      5. `datetime('now')` → `NOW()`
      6. `datetime('now', '+N seconds')` → `DATE_ADD(NOW(), INTERVAL N SECOND)`
      7. `strftime('%Y-%m-%d', col)` → `DATE_FORMAT(col, '%Y-%m-%d')`
      8. `julianday(a) - julianday(b)` → `DATEDIFF(a, b)`（粗略等价，仅在天数差场景）
    """
    import re

    # 1. 先执行方言函数替换（在 % 转义之前），避免 strftime 格式串被污染
    sql = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT IGNORE INTO", sql, flags=re.IGNORECASE)
    sql = re.sub(r"INSERT\s+OR\s+REPLACE\s+INTO", "REPLACE INTO", sql, flags=re.IGNORECASE)
    sql = re.sub(r"datetime\('now'\)", "NOW()", sql, flags=re.IGNORECASE)
    sql = re.sub(
        r"datetime\('now',\s*'\+(\d+)\s+seconds?'\)",
        r"DATE_ADD(NOW(), INTERVAL \1 SECOND)",
        sql, flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"datetime\('now',\s*'-(\d+)\s+seconds?'\)",
        r"DATE_SUB(NOW(), INTERVAL \1 SECOND)",
        sql, flags=re.IGNORECASE,
    )
    # strftime('%Y-%m-%d', col) → DATE_FORMAT(col, '%Y-%m-%d')
    # 注意：替换后格式串中的 % 是 MySQL DATE_FORMAT 占位符，必须保留单 %
    sql = re.sub(
        r"strftime\('([^']+)',\s*([^)]+)\)",
        r"DATE_FORMAT(\2, '\1')",
        sql, flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"julianday\(([^)]+)\)\s*-\s*julianday\(([^)]+)\)",
        r"DATEDIFF(\1, \2)",
        sql, flags=re.IGNORECASE,
    )

    # 2. 再处理 % 转义（保护 LIKE 中的字面 %，但保留 DATE_FORMAT 中的 %）
    # 策略：先把 DATE_FORMAT('...', '...') 的第二个参数保护起来
    date_format_patterns = []
    def _protect_df(m):
        date_format_patterns.append(m.group(0))
        return f"\x00DF_{len(date_format_patterns)-1}\x00"
    sql = re.sub(r"DATE_FORMAT\([^)]+\)", _protect_df, sql, flags=re.IGNORECASE)

    # 转义剩余 %
    sql = sql.replace("%%", "\x00PERCENT_ESC\x00")
    sql = sql.replace("%", "%%")
    sql = sql.replace("\x00PERCENT_ESC\x00", "%%")

    # 还原 DATE_FORMAT
    for i, df in enumerate(date_format_patterns):
        sql = sql.replace(f"\x00DF_{i}\x00", df)

    # 3. 占位符：? → %s
    sql = sql.replace("?", "%s")

    return sql


def _get_connection(db_url: str | None = None):
    """按当前 DATABASE_URL 返回数据库连接对象。

    参数：
      db_url — 可选显式 DSN；不传时从 os.environ["DATABASE_URL"] 读取。
               用于父进程未设置 env 但已知目标库的场景（如 E2E 子进程
               有独立 DATABASE_URL，父进程直查同一库断言）。
    sqlite3 → sqlite3.Connection
    mysql   → pymysql.Connection
    """
    if db_url is None:
        db_url = os.environ.get("DATABASE_URL", "")
    if db_url.startswith("sqlite:///"):
        import sqlite3
        db_path = db_url.replace("sqlite:///", "", 1)
        return sqlite3.connect(db_path)
    elif db_url.startswith("mysql"):
        import pymysql
        from urllib.parse import urlparse
        parsed = urlparse(db_url.replace("mysql+pymysql://", "mysql://"))
        return pymysql.connect(
            host=parsed.hostname or "127.0.0.1",
            port=parsed.port or 3306,
            user=parsed.username,
            password=parsed.password,
            database=parsed.path.lstrip("/"),
            charset="utf8mb4",
        )
    else:
        raise ValueError(f"不支持的 dialect: {db_url}")


def _is_mysql() -> bool:
    return os.environ.get("DATABASE_URL", "").startswith("mysql")


def qa_execute(sql: str, params=(), *, commit: bool = True, db_url: str | None = None):
    """执行写入 SQL（INSERT/UPDATE/DELETE/DDL），默认 commit。

    参数：
      sql    — sqlite 风格 SQL（占位符用 ?）
      params — 参数元组
      commit — 是否提交（DDL 场景建议 True）
      db_url — 可选显式 DSN（父进程未设 env 时传入）
    返回：
      cursor（可用于 lastrowid / rowcount）
    """
    con = _get_connection(db_url)
    try:
        cur = con.cursor()
        if _is_mysql() or (db_url and db_url.startswith("mysql")):
            sql = _convert_sql_for_mysql(sql)
        cur.execute(sql, params)
        if commit:
            con.commit()
        return cur
    except Exception:
        con.rollback()
        raise
    finally:
        # sqlite3 / pymysql 的 cursor 生命周期与 connection 绑定，
        # 但这里我们返回 cursor 供调用方读 lastrowid，所以不立即 close。
        # 调用方负责后续 close（或依赖 GC）。
        pass


def qa_query(sql: str, params=(), *, db_url: str | None = None):
    """执行只读查询，返回 list[tuple]（与 sqlite3 fetchall 对齐）。

    参数：
      sql    — sqlite 风格 SQL（占位符用 ?）
      params — 参数元组
      db_url — 可选显式 DSN
    返回：
      list[tuple]
    """
    con = _get_connection(db_url)
    try:
        cur = con.cursor()
        if _is_mysql() or (db_url and db_url.startswith("mysql")):
            sql = _convert_sql_for_mysql(sql)
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        con.close()


def qa_executemany(sql: str, seq_params, *, commit: bool = True, db_url: str | None = None):
    """批量执行写入 SQL（executemany），默认 commit。

    参数：
      sql        — sqlite 风格 SQL（占位符用 ?）
      seq_params — 参数序列（list[tuple]）
      commit     — 是否提交
      db_url     — 可选显式 DSN
    返回：
      cursor
    """
    con = _get_connection(db_url)
    try:
        cur = con.cursor()
        if _is_mysql() or (db_url and db_url.startswith("mysql")):
            sql = _convert_sql_for_mysql(sql)
        cur.executemany(sql, seq_params)
        if commit:
            con.commit()
        return cur
    except Exception:
        con.rollback()
        raise


def qa_query_one(sql: str, params=(), *, db_url: str | None = None):
    """执行只读查询，返回第一行（tuple 或 None）。"""
    rows = qa_query(sql, params, db_url=db_url)
    return rows[0] if rows else None


def qa_scalar(sql: str, params=(), *, db_url: str | None = None):
    """执行只读查询，返回第一行第一列（标量值）。"""
    row = qa_query_one(sql, params, db_url=db_url)
    return row[0] if row else None
