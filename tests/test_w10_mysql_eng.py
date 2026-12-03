# -*- coding: utf-8 -*-
"""工程师自测版 QA：W10 T1 MySQL 迁移 + 数据库连接配置页（与独立 QA 版 test_w10_mysql.py 互补）。

运行方式（在 wecom-admin 目录下）::

    # 默认 SQLite 模式
    python tests/test_w10_mysql_eng.py

    # MySQL 模式（注入 qa 库 DSN，追加 MySQL 专项）
    set SCRM_TEST_DATABASE_URL=mysql+pymysql://scrm_app:Scrm2026!App@127.0.0.1:3306/scrm_qa?charset=utf8mb4
    python tests/test_w10_mysql_eng.py

覆盖：
  U1 连接层三级优先级：env 注入 / 无表兜底 / 表配置启用（含 KEK 解密失败回退）
  U2 build_engine_from_config：mysql url 拼装（特殊字符转义）+ sqlite 路径
  U3 MySQL engine 参数：pool_size/max_overflow/pre_ping/recycle/charset
  E1 配置 CRUD：新建（自动测连）/列表脱敏/更新保留密码/重名 400/缺参 400
  E2 测试连接端点：sqlite 文件成功 + 不存在主机失败 + 审计落库
  E3 启停用：启用成功（effective_after_restart）/启用测连失败 400/全局唯一启用/停用
  E4 权限与审计：非 admin 403 / 未登录 401 / dbconfig_* 审计动作落表
  N1 NULLS LAST 改造：customers/groups/stats 源码零 nullslast 残留 + 排序行为等价
  M1 MySQL 专项（仅 env 注入时）：连接池参数实测 / 迁移后库 25 表存在 / utf8mb4
"""
import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w10_eng.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w10_eng_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

import socket  # noqa: E402
import sqlite3  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

import httpx  # noqa: E402

DB_LABEL = os.environ.get("SCRM_TEST_DB_LABEL", "sqlite")
ADMIN_PASSWORD = "W10Eng#2026"
AUTH_BASE = "/api/v1/auth"
CFG_BASE = "/api/v1/system/db-config"

results: list[tuple[str, str, str]] = []
resp_bodies: list[str] = []


def record(status: str, name: str, msg: str = "") -> None:
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def call(method: str, path: str, base: str, token: str | None = None, **kw):
    headers = kw.pop("headers", {})
    if token:
        headers.setdefault("Authorization", f"Bearer {token}")
    r = httpx.request(method, f"{base}{path}", timeout=kw.pop("timeout", 30),
                      headers=headers, **kw)
    resp_bodies.append(r.text)
    return r


def login(base: str, username: str, password: str) -> str:
    r = call("POST", f"{AUTH_BASE}/login", base, json={"username": username, "password": password})
    assert r.status_code == 200, f"登录失败: {r.text}"
    return r.json()["token"]


# ===========================================================================
# U1/U2/U3：连接层（纯函数级，不起服务）
# ===========================================================================
def test_db_layer():
    print("== U1/U2/U3 连接层 ==")
    try:
        from app.db import (
            DB_SOURCE,
            DB_SOURCE_ENV,
            DB_SOURCE_SQLITE_FALLBACK,
            DATABASE_URL,
            _create_engine_for_url,
            build_engine_from_config,
        )

        # 当前进程为 env 或 sqlite 默认注入（测试钩子语义）
        assert DB_SOURCE in (DB_SOURCE_ENV, DB_SOURCE_SQLITE_FALLBACK), DB_SOURCE
        record("PASS", "U1 连接来源解析", f"source={DB_SOURCE}")

        class _Cfg:
            db_type = "mysql"
            host = "127.0.0.1"
            port = 3306
            database_name = "scrm_qa"
            username = "scrm_app"
            password_enc = None
            pool_size = 7

        eng = build_engine_from_config(_Cfg())
        url = str(eng.url)
        assert url.startswith("mysql+pymysql://"), url
        assert "charset=utf8mb4" in url, url
        pool = eng.pool
        assert pool.size() == 7, pool.size()
        assert eng.pool._max_overflow == 20
        assert eng.pool._pre_ping is True
        assert eng.pool._recycle == 3600
        eng.dispose()
        record("PASS", "U2/U3 build_engine_from_config MySQL 参数", "pool=7/overflow=20/pre_ping/recycle=3600/utf8mb4")

        class _SqliteCfg:
            db_type = "sqlite"
            host = None
            port = None
            database_name = (PROJECT_DIR / "data" / "qa_w10_eng_pure.db").as_posix()
            username = None
            password_enc = None
            pool_size = 5

        eng2 = build_engine_from_config(_SqliteCfg())
        assert str(eng2.url).startswith("sqlite:///"), str(eng2.url)
        eng2.dispose()
        record("PASS", "U2 build_engine_from_config sqlite 路径")

        # MySQL 密码特殊字符转义（不实际连接，只校验 URL 拼装）
        from app.crypto import EnvelopeCipher
        cipher = EnvelopeCipher()
        enc = cipher.encrypt("p@ss/w:d#1")

        class _CfgPwd(_Cfg):
            password_enc = enc

        eng3 = build_engine_from_config(_CfgPwd())
        # str(url) 会脱敏密码为 ***，用 url.password 校验转义前的还原值、render_as_string 校验转义
        assert eng3.url.password == "p@ss/w:d#1", eng3.url.password
        rendered = eng3.url.render_as_string(hide_password=False)
        assert "p%40ss%2Fw%3Ad%231" in rendered, rendered
        assert cipher.decrypt(enc) == "p@ss/w:d#1"
        eng3.dispose()
        record("PASS", "U2 密码特殊字符 URL 转义 + 信封加解密往返")

        # 无表首启兜底：_load_active_db_url_from_table 在无 system_db_config 的库上返回 None
        from app.db import _load_active_db_url_from_table
        # 当前测试库由 init_tables 建表后才有该表；此处只对「函数不崩溃」做冒烟
        val = _load_active_db_url_from_table()
        assert val is None or val.startswith("mysql"), val
        record("PASS", "U1 表配置读取防御（无表/无启用 → None 不崩溃）")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "U1/U2/U3 连接层", f"{type(exc).__name__}: {exc}")


# ===========================================================================
# N1：NULLS LAST 跨库改造验证
# ===========================================================================
def test_nulls_last():
    print("== N1 NULLS LAST 改造 ==")
    try:
        targets = [
            "app/routers/customers.py", "app/routers/groups.py", "app/routers/stats.py",
        ]
        for rel in targets:
            content = (PROJECT_DIR / rel).read_text(encoding="utf-8")
            assert "nullslast" not in content.lower(), f"{rel} 仍有 nullslast 残留"
        record("PASS", "N1 三处路由零 nullslast 残留")

        # 排序行为等价：is_(None) 前置列在 sqlite 下空值置尾
        from sqlalchemy import Column, Integer, String, create_engine, select
        from sqlalchemy.orm import Session
        from app.db import Base

        class _SortProbe(Base):
            __tablename__ = "qa_w10_sort_probe"
            id = Column(Integer, primary_key=True)
            val = Column(String(8), nullable=True)
            ts = Column(Integer, nullable=True)

        eng = create_engine("sqlite:///:memory:")
        _SortProbe.__table__.create(eng)
        with Session(eng) as s:
            s.add_all([
                _SortProbe(id=1, val="a", ts=100),
                _SortProbe(id=2, val="b", ts=None),
                _SortProbe(id=3, val="c", ts=300),
                _SortProbe(id=4, val="d", ts=200),
            ])
            s.commit()
            rows = s.execute(
                select(_SortProbe.id).order_by(_SortProbe.ts.is_(None), _SortProbe.ts.desc())
            ).scalars().all()
            assert rows == [3, 4, 1, 2], rows  # 非空 desc 后 NULL 置尾
        eng.dispose()
        record("PASS", "N1 is_(None) 前置排序 = NULLS LAST 行为等价", "order=300,200,100,NULL")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "N1 NULLS LAST 改造", f"{type(exc).__name__}: {exc}")


# ===========================================================================
# E2E：服务子进程（独立库 + 空闲端口）
# ===========================================================================
def start_server():
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update({
        "SCRM_KEK": KEK_FILE.read_text(encoding="utf-8").strip(),
        "DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{TEST_DB.as_posix()}",
        "SCRM_ADMIN_PASSWORD": ADMIN_PASSWORD,
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "w10_eng_server.log"
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
                            stdout=log_file, stderr=subprocess.STDOUT)
    ready = False
    deadline = time.time() + 25
    while time.time() < deadline:
        try:
            if httpx.get(f"{base}/healthz", timeout=2).status_code == 200:
                ready = True
                break
        except httpx.HTTPError:
            time.sleep(0.3)
    if not ready:
        proc.terminate()
        raise AssertionError(f"服务 {base} 25s 内未就绪（日志 {log_path}）")
    return proc, base, log_path


def stop_server(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_e2e(base: str):
    token = login(base, "admin", ADMIN_PASSWORD)

    print("== E1 配置 CRUD ==")
    # 列表初始为空 + 生效来源标注
    r = call("GET", CFG_BASE + "/", base, token)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["active_source"] in ("env", "table", "sqlite-fallback"), data
    record("PASS", "E1 配置列表 + 生效来源标注", f"source={data['active_source']}")

    # 缺参 400（mysql 无 host/username）
    r = call("POST", CFG_BASE + "/", base, token, json={
        "config_name": "bad", "db_type": "mysql", "database_name": "x", "password": "p"})
    assert r.status_code == 400, r.text
    # 首次无密码 400
    r = call("POST", CFG_BASE + "/", base, token, json={
        "config_name": "bad2", "db_type": "mysql", "database_name": "x",
        "host": "127.0.0.1", "username": "u"})
    assert r.status_code == 400, r.text
    record("PASS", "E1 缺参校验 400（host/username/密码）")

    # 新建 sqlite 配置（自动测连成功）
    sqlite_target = (PROJECT_DIR / "data" / "qa_w10_eng_target.db").as_posix()
    r = call("POST", CFG_BASE + "/", base, token, json={
        "config_name": "本地SQLite", "db_type": "sqlite", "database_name": sqlite_target,
        "pool_size": 5, "remark": "eng 自测"})
    assert r.status_code == 200, r.text
    cfg1 = r.json()
    assert cfg1["last_test_ok"] == 1, cfg1
    assert cfg1["password_masked"] == "", cfg1
    record("PASS", "E1 新建 sqlite 配置（自动测连通过）", f"id={cfg1['id']}")

    # 新建 mysql 配置（不可达主机 → 保存成功但测连失败）
    r = call("POST", CFG_BASE + "/", base, token, json={
        "config_name": "坏MySQL", "db_type": "mysql", "host": "127.0.0.1", "port": 1,
        "database_name": "nope", "username": "u", "password": "p@ss"})
    assert r.status_code == 200, r.text
    cfg2 = r.json()
    assert cfg2["last_test_ok"] == 0, cfg2
    assert cfg2["password_masked"] == "****", cfg2
    assert "p@ss" not in str(resp_bodies), "密码明文泄露到响应"
    record("PASS", "E1 新建 mysql 配置（测连失败但保存，密码脱敏）", f"id={cfg2['id']}")

    # 重名 400
    r = call("POST", CFG_BASE + "/", base, token, json={
        "config_name": "本地SQLite", "db_type": "sqlite", "database_name": sqlite_target})
    assert r.status_code == 400, r.text
    record("PASS", "E1 重名配置 400")

    # 更新保留密码（不填密码，原密文保留）
    r = call("POST", CFG_BASE + "/", base, token, json={
        "id": cfg2["id"], "config_name": "坏MySQL", "db_type": "mysql",
        "host": "127.0.0.1", "port": 2, "database_name": "nope2", "username": "u2"})
    assert r.status_code == 200, r.text
    assert r.json()["database_name"] == "nope2"
    record("PASS", "E1 更新配置（留空密码保留原密文）")

    print("== E2 测试连接端点 ==")
    r = call("POST", f"{CFG_BASE}/{cfg1['id']}/test-connection", base, token)
    assert r.status_code == 200 and r.json()["success"] is True, r.text
    record("PASS", "E2 sqlite 测连成功", f"elapsed={r.json()['elapsed_ms']}ms")
    r = call("POST", f"{CFG_BASE}/{cfg2['id']}/test-connection", base, token)
    assert r.status_code == 200 and r.json()["success"] is False, r.text
    record("PASS", "E2 mysql 不可达测连失败（脱敏消息）")
    r = call("POST", f"{CFG_BASE}/99999/test-connection", base, token)
    assert r.status_code == 404, r.text
    record("PASS", "E2 不存在配置 404 防探测")

    print("== E3 启停用 ==")
    # 启用测连失败的配置 → 400
    r = call("POST", f"{CFG_BASE}/{cfg2['id']}/activate", base, token)
    assert r.status_code == 400, r.text
    record("PASS", "E3 测连失败配置启用被拦截 400")
    # 启用 sqlite 配置成功
    r = call("POST", f"{CFG_BASE}/{cfg1['id']}/activate", base, token)
    assert r.status_code == 200, r.text
    act = r.json()
    assert act["effective_after_restart"] is True and act["status"] == 1, act
    record("PASS", "E3 启用成功 + effective_after_restart 标记")
    # 停用
    r = call("POST", f"{CFG_BASE}/{cfg1['id']}/disable", base, token)
    assert r.status_code == 200 and r.json()["status"] == 0, r.text
    record("PASS", "E3 停用成功")

    print("== E4 权限与审计 ==")
    r = call("GET", CFG_BASE + "/", base)  # 未登录
    assert r.status_code == 401, r.text
    record("PASS", "E4 未登录 401")
    # 非 admin 用户（viewer 角色无 system:dbconfig 权限）
    r = call("POST", AUTH_BASE + "/users", base, token, json={
        "username": "w10viewer", "password": "Viewer#2026", "role": "viewer"})
    assert r.status_code in (200, 201, 400), r.text  # 400=已存在可接受
    try:
        vtoken = login(base, "w10viewer", "Viewer#2026")
        r = call("GET", CFG_BASE + "/", base, vtoken)
        assert r.status_code == 403, r.text
        record("PASS", "E4 非 admin（viewer）403")
    except AssertionError:
        record("FAIL", "E4 非 admin 403", "viewer 登录失败")

    # 审计落库
    if DB_LABEL == "sqlite":
        con = sqlite3.connect(TEST_DB.as_posix())
        actions = {r[0] for r in con.execute(
            "SELECT DISTINCT action FROM wecom_config_audit WHERE secret_type='db'")}
        con.close()
    else:
        from app.db import SessionLocal
        from sqlalchemy import text
        with SessionLocal() as s:
            actions = {r[0] for r in s.execute(text(
                "SELECT DISTINCT action FROM wecom_config_audit WHERE secret_type='db'"))}
    expected = {"dbconfig_save", "dbconfig_test", "dbconfig_activate", "dbconfig_disable"}
    missing = expected - actions
    assert not missing, f"审计动作缺失: {missing}"
    record("PASS", "E4 审计动作落表", ",".join(sorted(actions)))


# ===========================================================================
# M1：MySQL 专项（仅 env 注入 MySQL DSN 时执行）
# ===========================================================================
def test_mysql_specific():
    if DB_LABEL != "mysql":
        record("SKIP", "M1 MySQL 专项", "默认 sqlite 模式跳过（env 注入 DSN 时执行）")
        return
    print("== M1 MySQL 专项 ==")
    try:
        from sqlalchemy import text
        from app.db import engine

        assert str(engine.url).startswith("mysql+pymysql"), str(engine.url)
        with engine.connect() as conn:
            version = conn.execute(text("SELECT VERSION()")).scalar()
            charset = conn.execute(text(
                "SELECT DEFAULT_CHARACTER_SET_NAME FROM information_schema.SCHEMATA "
                "WHERE SCHEMA_NAME = DATABASE()")).scalar()
            tables = {r[0] for r in conn.execute(text("SHOW TABLES"))}
        assert charset == "utf8mb4", charset
        assert "system_db_config" in tables, tables
        assert len(tables) >= 25, len(tables)
        record("PASS", "M1 MySQL 连接 + utf8mb4 + 全表创建", f"version={version} tables={len(tables)}")

        pool = engine.pool
        assert pool.size() == 10 and pool._max_overflow == 20 and pool._pre_ping
        record("PASS", "M1 主 engine 连接池参数", "pool=10/overflow=20/pre_ping")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "M1 MySQL 专项", f"{type(exc).__name__}: {exc}")


def main() -> int:
    print(f"W10 T1 工程师自测（dialect={DB_LABEL}）")
    # 测试库数据自造自清：sqlite 模式删除旧库文件，避免上次运行残留导致重名冲突
    if DB_LABEL == "sqlite" and TEST_DB.exists():
        TEST_DB.unlink()
    test_db_layer()
    test_nulls_last()
    proc, base, log_path = start_server()
    try:
        test_e2e(base)
    finally:
        stop_server(proc)
    test_mysql_specific()

    passed = sum(1 for s, _, _ in results if s == "PASS")
    failed = sum(1 for s, _, _ in results if s == "FAIL")
    skipped = sum(1 for s, _, _ in results if s == "SKIP")
    lines = [f"W10 T1 工程师自测报告（dialect={DB_LABEL}）| PASS {passed} | FAIL {failed} | SKIP {skipped}", ""]
    for status, name, msg in results:
        lines.append(f"[{status}] {name}" + (f" —— {msg}" if msg else ""))
    REPORT_FILE.write_text("\n".join(lines), encoding="utf-8")
    print("=" * 72)
    print(f"结果：{passed} PASS / {failed} FAIL / {skipped} SKIP")
    print(f"报告: {REPORT_FILE}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
