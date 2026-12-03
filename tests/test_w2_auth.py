# -*- coding: utf-8 -*-
"""QA 验证脚本：W2 登录鉴权 + RBAC。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w2_auth.py

覆盖（任务要求全项）：
  UNIT   pbkdf2 哈希格式/校验/恒定时间、token 生成与摘要
  E2E-1  登录成功（token + 用户信息 + 权限点）
  E2E-2  错误密码 → 400 统一提示（防枚举）
  E2E-3  不存在用户 → 400 与错误密码完全同文案
  E2E-4  连续失败 5 次锁定（第 6 次连正确密码也拒绝 423）；锁过期后可登录
  E2E-5  过期会话 → 401（SCRM_SESSION_TTL_SECONDS 加速）
  E2E-6  登出吊销 → 原 token 401
  E2E-7  修改密码 → 该用户全部会话吊销（旧 token 401，新密码可登录）
  E2E-8  无权限访问 → 403（viewer 用户直插 + 登录）
  E2E-9  带 token 访问既有 API 成功；不带 token → 401
  E2E-10 鉴权审计落库（system_auth_log：login 成功/失败/锁定/登出/改密）
  E2E-11 初始账号：无 SCRM_ADMIN_PASSWORD 启动 → 随机密码打印一次；
         重启不覆盖已改密码
  SEC    响应/日志无密码与 token 明文
  FE     登录页/管理壳关键元素与 401 跳转脚本存在
"""
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w2_auth.db"
TEST_DB2 = PROJECT_DIR / "data" / "qa_w2_auth_boot.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w2_report.txt"

ADMIN_PASSWORD = "W2AdminPass_Qa123"
ADMIN_PASSWORD_NEW = "W2AdminNewPass_456"
VIEWER_PASSWORD = "W2ViewerPass_789"
ALL_SECRETS = [ADMIN_PASSWORD, ADMIN_PASSWORD_NEW, VIEWER_PASSWORD]

AUTH_BASE = "/api/v1/auth"
SYNC_BASE = "/api/v1/wecom/sync"
CONFIG_BASE = "/api/v1/wecom/config"

results = []
resp_bodies = []
tokens_seen = []


def record(status: str, name: str, msg: str = "") -> None:
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def call(method: str, path: str, base: str, token: str = None, **kw):
    import httpx

    headers = kw.pop("headers", {})
    if token:
        headers.setdefault("Authorization", f"Bearer {token}")
    r = httpx.request(method, f"{base}{path}", timeout=kw.pop("timeout", 30),
                      headers=headers, **kw)
    # 登录响应按设计返回 token（唯一允许出现明文 token 的响应），SEC 总检时跳过
    is_login_resp = path.rstrip("/").endswith("/auth/login") and r.status_code == 200
    resp_bodies.append((r.text, is_login_resp))
    return r


def login(base: str, username: str, password: str):
    r = call("POST", f"{AUTH_BASE}/login", base, json={"username": username, "password": password})
    return r


# ===========================================================================
# UNIT：pbkdf2 / token 工具
# ===========================================================================
def unit_security():
    from app.security import hash_password, hash_token, new_session_token, verify_password

    # 1. 哈希格式 pbkdf2$iter$salt$hash，迭代 ≥ 24 万
    h = hash_password("UnitPass_001")
    parts = h.split("$")
    assert len(parts) == 4 and parts[0] == "pbkdf2", f"格式错误: {h}"
    assert int(parts[1]) >= 240_000, f"迭代次数不足: {parts[1]}"

    # 2. 校验：正确通过、错误拒绝；恒定时间路径不抛异常
    assert verify_password("UnitPass_001", h)
    assert not verify_password("UnitPass_002", h)
    assert not verify_password("UnitPass_001", None)
    assert not verify_password("UnitPass_001", "garbage")
    assert not verify_password("UnitPass_001", "pbkdf2$abc$zz$zz")

    # 3. 随机盐：同一密码两次哈希不同
    assert hash_password("SamePass_1") != hash_password("SamePass_1")

    # 4. token：随机、url-safe、摘要为 64 位十六进制
    t1, t2 = new_session_token(), new_session_token()
    assert t1 != t2 and len(t1) >= 40
    th = hash_token(t1)
    assert len(th) == 64 and int(th, 16) >= 0
    assert hash_token(t1) == th


# ===========================================================================
# E2E：服务子进程（独立库 + 空闲端口）
# ===========================================================================
def start_server(db_path: Path, log_name: str, env_extra: dict):
    import httpx

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    # MySQL 模式：启动前清空 QA 库（保证每次跑都用全新 schema）
    from tests._qa_db_hook import reset_mysql_qa_if_needed
    reset_mysql_qa_if_needed()
    env = os.environ.copy()
    env.update({
        "SCRM_KEK": KEK_FILE.read_text(encoding="utf-8").strip(),
        # 仅 MySQL 注入时覆盖 db_path（多库用例需各自独立 sqlite 文件）
        "DATABASE_URL": (os.environ.get("DATABASE_URL")
                         if os.environ.get("DATABASE_URL", "").startswith("mysql")
                         else f"sqlite:///{db_path.as_posix()}"),
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    env.update(env_extra)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / log_name
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
                            stdout=log_file, stderr=subprocess.STDOUT)
    ready = False
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            if httpx.get(f"{base}/healthz", timeout=2).status_code == 200:
                ready = True
                break
        except httpx.HTTPError:
            time.sleep(0.3)
    if not ready:
        proc.terminate()
        raise AssertionError(f"服务 {base} 20s 内未就绪")
    return proc, base, log_path


def stop_server(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def run_e2e(base: str, has_external: bool):
    # ---------------- E2E-9a: 不带 token 访问既有 API → 401 ----------------
    for method, path in [
        ("GET", f"{SYNC_BASE}/tasks"),
        ("GET", f"{SYNC_BASE}/departments"),
        ("GET", f"{CONFIG_BASE}/"),
        ("POST", f"{SYNC_BASE}/contacts"),
        ("GET", f"{AUTH_BASE}/me"),
    ]:
        r = call(method, path, base)
        assert r.status_code == 401, f"无 token {method} {path} 应 401: {r.status_code}"
    # 伪造 token → 401
    r = call("GET", f"{AUTH_BASE}/me", base, token="FAKE_TOKEN_xxx")
    assert r.status_code == 401, f"伪造 token 应 401: {r.status_code}"

    # ---------------- E2E-2: 错误密码 → 400 统一提示 ----------------
    r = login(base, "admin", "WrongPassword_0")
    assert r.status_code == 400, f"错误密码应 400: {r.status_code}"
    err_wrong = r.json()["detail"]

    # ---------------- E2E-3: 不存在用户 → 同一文案（防枚举）----------------
    r = login(base, "no_such_user", "Whatever_123")
    assert r.status_code == 400, f"不存在用户应 400: {r.status_code}"
    assert r.json()["detail"] == err_wrong == "用户名或密码错误", \
        f"提示未统一: {err_wrong} vs {r.json()['detail']}"

    # ---------------- E2E-1: 登录成功 ----------------
    r = login(base, "admin", ADMIN_PASSWORD)
    assert r.status_code == 200, f"登录失败: {r.text}"
    data = r.json()
    assert data["token"] and len(data["token"]) >= 40
    tokens_seen.append(data["token"])
    assert data["user"]["username"] == "admin" and data["user"]["role"] == "admin"
    assert data["user"]["role_name"] == "超级管理员" and data["user"]["data_scope"] == "ALL"
    # admin 权限点：本阶段全量
    for perm in ("wecom:config:read", "wecom:config:write", "wecom:sync:read",
                 "wecom:sync:trigger", "wecom:dept:read", "wecom:dept:write",
                 "wecom:member:read"):
        assert perm in data["perms"], f"admin 缺权限点 {perm}"
    admin_token = data["token"]

    # /me 会话校验
    r = call("GET", f"{AUTH_BASE}/me", base, token=admin_token)
    assert r.status_code == 200
    me = r.json()
    assert me["user"]["username"] == "admin" and me["session_expires_at"]
    assert "wecom:config:write" in me["perms"]

    # ---------------- E2E-9b: 带 token 访问既有 API 成功 ----------------
    for method, path in [
        ("GET", f"{SYNC_BASE}/tasks"),
        ("GET", f"{SYNC_BASE}/departments"),
        ("GET", f"{SYNC_BASE}/members"),
        ("GET", f"{CONFIG_BASE}/"),
    ]:
        r = call(method, path, base, token=admin_token)
        assert r.status_code == 200, f"带 token {method} {path} 失败: {r.status_code} {r.text[:120]}"
    # 手动触发同步（写权限点验证；假凭证会优雅 failed，与鉴权无关）
    r = call("POST", f"{SYNC_BASE}/contacts", base, token=admin_token, json={})
    assert r.status_code == 400, f"无企微配置时触发应 400（鉴权已过）: {r.status_code} {r.text[:120]}"
    assert "配置" in r.json()["detail"]

    # ---------------- E2E-8: viewer 用户（直插）→ 无权限 403 ----------------
    from app.security import hash_password

    from tests._qa_db_hook import qa_execute, qa_query
    qa_execute(
        "INSERT INTO system_user (username,password_hash,role,status,failed_login_count,"
        "remark,creator,create_time,updater,update_time,deleted)"
        " VALUES ('viewer1', ?, 'viewer', 1, 0, 'QA 直插', 'qa', ?, 'qa', ?, 0)",
        (hash_password(VIEWER_PASSWORD), "2026-11-21 12:00:00", "2026-11-21 12:00:00"))

    r = login(base, "viewer1", VIEWER_PASSWORD)
    assert r.status_code == 200, f"viewer 登录失败: {r.text}"
    viewer_token = r.json()["token"]
    tokens_seen.append(viewer_token)
    vdata = r.json()
    assert vdata["user"]["role"] == "viewer" and vdata["user"]["role_name"] == "只读访客"
    assert "wecom:config:read" not in vdata["perms"] and "wecom:sync:trigger" not in vdata["perms"]
    assert "wecom:dept:read" in vdata["perms"]

    # 403：无权限访问配置 / 同步触发 / 门店映射维护
    r = call("GET", f"{CONFIG_BASE}/", base, token=viewer_token)
    assert r.status_code == 403, f"viewer 访问配置应 403: {r.status_code}"
    r = call("POST", f"{SYNC_BASE}/contacts", base, token=viewer_token, json={})
    assert r.status_code == 403, f"viewer 触发同步应 403: {r.status_code}"
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base, token=viewer_token,
             json={"department_id": 1, "is_store": True})
    assert r.status_code == 403, f"viewer 维护门店映射应 403: {r.status_code}"
    # 只读权限可用
    r = call("GET", f"{SYNC_BASE}/departments", base, token=viewer_token)
    assert r.status_code == 200, "viewer 部门树只读应可用"
    r = call("GET", f"{SYNC_BASE}/tasks", base, token=viewer_token)
    assert r.status_code == 403, "viewer 无 wecom:sync:read 应 403"

    # ---------------- E2E-4b: 真实用户锁定（viewer1，锁 4s 加速）----------------
    for _ in range(5):
        r = login(base, "viewer1", "BadPass_001")
        assert r.status_code == 400, f"失败尝试应 400: {r.status_code}"
    # 第 6 次：正确密码 → 423 锁定
    r = login(base, "viewer1", VIEWER_PASSWORD)
    assert r.status_code == 423, f"锁定期间正确密码应 423: {r.status_code} {r.text[:120]}"
    assert "锁定" in r.json()["detail"]
    # 锁定倒计时提示存在（分钟数）
    assert any(ch.isdigit() for ch in r.json()["detail"]), "锁定提示应含时长"

    # 等待锁过期（SCRM_LOGIN_LOCKOUT_SECONDS=4）→ 正确密码可登录
    time.sleep(4.5)
    r = login(base, "viewer1", VIEWER_PASSWORD)
    assert r.status_code == 200, f"锁过期后应可登录: {r.status_code} {r.text[:120]}"
    viewer_token2 = r.json()["token"]
    tokens_seen.append(viewer_token2)

    # ---------------- E2E-6: 登出吊销 ----------------
    r = call("POST", f"{AUTH_BASE}/logout", base, token=viewer_token2)
    assert r.status_code == 200
    r = call("GET", f"{AUTH_BASE}/me", base, token=viewer_token2)
    assert r.status_code == 401, f"登出后原 token 应 401: {r.status_code}"
    # 登出后只读接口也 401
    r = call("GET", f"{SYNC_BASE}/departments", base, token=viewer_token2)
    assert r.status_code == 401

    # ---------------- E2E-5: 过期会话 → 401（TTL=3s 加速）----------------
    r = login(base, "admin", ADMIN_PASSWORD)
    assert r.status_code == 200
    short_token = r.json()["token"]
    tokens_seen.append(short_token)
    r = call("GET", f"{AUTH_BASE}/me", base, token=short_token)
    assert r.status_code == 200, "TTL 内应有效"
    time.sleep(3.5)  # SCRM_SESSION_TTL_SECONDS=3
    r = call("GET", f"{AUTH_BASE}/me", base, token=short_token)
    assert r.status_code == 401, f"过期会话应 401: {r.status_code}"

    # ---------------- E2E-7: 修改密码 → 全部会话吊销 ----------------
    r = login(base, "admin", ADMIN_PASSWORD)
    assert r.status_code == 200
    old_token = r.json()["token"]
    tokens_seen.append(old_token)
    # 旧密码错误 → 400
    r = call("PUT", f"{AUTH_BASE}/password", base, token=old_token,
             json={"old_password": "WrongOld_123", "new_password": ADMIN_PASSWORD_NEW})
    assert r.status_code == 400 and "旧密码" in r.json()["detail"], f"旧密码错误应 400: {r.text[:120]}"
    # 新密码过短 → 422（schema min_length=8 先行拦截；且无 input/ctx 回显）
    r = call("PUT", f"{AUTH_BASE}/password", base, token=old_token,
             json={"old_password": ADMIN_PASSWORD, "new_password": "Short1"})
    assert r.status_code == 422, f"过短新密码应 422: {r.status_code}"
    assert "input" not in r.text and '"ctx"' not in r.text, "422 回显"
    # 正常修改
    r = call("PUT", f"{AUTH_BASE}/password", base, token=old_token,
             json={"old_password": ADMIN_PASSWORD, "new_password": ADMIN_PASSWORD_NEW})
    assert r.status_code == 200, f"改密失败: {r.text[:150]}"
    # 改后原会话全部 401
    r = call("GET", f"{AUTH_BASE}/me", base, token=old_token)
    assert r.status_code == 401, "改密后旧 token 应 401"
    r = call("GET", f"{SYNC_BASE}/tasks", base, token=old_token)
    assert r.status_code == 401, "改密后旧 token 访问业务 API 应 401"
    # 旧密码不能再登录，新密码可以
    r = login(base, "admin", ADMIN_PASSWORD)
    assert r.status_code == 400, "改密后旧密码登录应 400"
    r = login(base, "admin", ADMIN_PASSWORD_NEW)
    assert r.status_code == 200, "改密后新密码应可登录"
    tokens_seen.append(r.json()["token"])
    # 还原密码（供后续/重启用例：改回原密码，同时验证新会话可用）
    new_token = r.json()["token"]
    r = call("PUT", f"{AUTH_BASE}/password", base, token=new_token,
             json={"old_password": ADMIN_PASSWORD_NEW, "new_password": ADMIN_PASSWORD})
    assert r.status_code == 200

    # ---------------- E2E-10: 鉴权审计落库 ----------------
    rows = qa_query(
        "SELECT username, action, status, remark FROM system_auth_log ORDER BY id")
    actions = [(u, a, s) for u, a, s, _ in rows]
    assert ("admin", "login", 1) in actions, "缺少登录成功审计"
    assert ("admin", "login", 0) in actions, "缺少登录失败审计"
    assert ("viewer1", "logout", 1) in actions, "缺少登出审计"
    assert ("admin", "password_change", 1) in actions, "缺少改密审计"
    assert ("admin", "password_change", 0) in actions, "缺少改密失败审计"
    lock_remarks = [rm for u, a, s, rm in rows if a == "login" and s == 0 and "锁定" in (rm or "")]
    assert lock_remarks, "缺少锁定审计备注"
    # 审计不落密码/token
    joined_logs = "\n".join(f"{u}|{a}|{s}|{rm}" for u, a, s, rm in rows)
    for sec in ALL_SECRETS:
        assert sec not in joined_logs, f"审计泄露密码: {sec[:6]}***"
    for t in tokens_seen:
        assert t not in joined_logs, "审计泄露 token"


def run_boot_check():
    """E2E-11：初始账号引导。

    - 无 SCRM_ADMIN_PASSWORD 启动 → admin 创建 + 随机密码打印一次（warning 级）
    - 二次重启（带固定密码）→ 不覆盖既有账号（密码仍为随机值不可被环境变量覆盖）

    注意：本用例依赖独立 sqlite 文件库（TEST_DB2）模拟全新首启，
    MySQL 回归模式下语义不适用，直接 SKIP。
    """
    if os.environ.get("DATABASE_URL", "").startswith("mysql"):
        record("SKIP", "E2E-11 初始账号引导（sqlite 多文件库专项，MySQL 模式不适用）")
        return
    if TEST_DB2.exists():
        TEST_DB2.unlink()
    proc, base, log_path = start_server(TEST_DB2, "w2_boot_server.log", {})
    try:
        # 首启：随机密码打印
        time.sleep(0.5)
        log1 = log_path.read_text(encoding="utf-8", errors="replace")
        assert "初始管理员账号已创建" in log1, "未打印初始管理员创建提示"
        assert "初始密码：" in log1, "未打印随机初始密码"
        # 随机密码可用性验证：从日志提取密码并登录（同时证明打印的密码真实有效）
        import re
        m = re.search(r"初始密码：(\S+)", log1)
        assert m, "日志中找不到初始密码行"
        random_pwd = m.group(1)
        r = login(base, "admin", random_pwd)
        assert r.status_code == 200, f"随机初始密码应可登录: {r.status_code} {r.text[:120]}"
        boot_token = r.json()["token"]
        tokens_seen.append(boot_token)
        # 改成固定密码
        r = call("PUT", f"{AUTH_BASE}/password", base, token=boot_token,
                 json={"old_password": random_pwd, "new_password": ADMIN_PASSWORD})
        assert r.status_code == 200
    finally:
        stop_server(proc)

    # 二次启动（这次带 SCRM_ADMIN_PASSWORD）：不覆盖已改密码
    proc2, base2, log_path2 = start_server(TEST_DB2, "w2_boot_server2.log",
                                           {"SCRM_ADMIN_PASSWORD": "OverridePass_999"})
    try:
        log2 = log_path2.read_text(encoding="utf-8", errors="replace")
        assert "初始管理员账号已创建" not in log2, "已有 admin 时不应再次创建/打印密码"
        # 环境变量密码不应覆盖既有密码
        r = login(base2, "admin", "OverridePass_999")
        assert r.status_code == 400, "重启不应被环境变量覆盖密码"
        r = login(base2, "admin", ADMIN_PASSWORD)
        assert r.status_code == 200, "重启后既有密码应仍有效"
    finally:
        stop_server(proc2)


def run_frontend_checks(base: str):
    # 登录页
    r = call("GET", "/static/login.html", base)
    assert r.status_code == 200 and "utf-8" in r.headers.get("content-type", "").lower()
    html = r.text
    for key in ('id="inp-user"', 'id="inp-pass"', 'id="btn-login"', 'id="err-box"',
                "/api/v1/auth/login", "sessionStorage"):
        assert key in html, f"登录页缺少关键元素: {key}"
    assert "localStorage.setItem" not in html and "localStorage.getItem" not in html, \
        "登录页不应使用 localStorage 存取 token"

    # 管理壳：用户区 / 退出登录 / 401 跳转逻辑
    r = call("GET", "/static/index.html", base)
    html = r.text
    for key in ('id="tb-username"', 'id="tb-role"', 'id="btn-logout"', 'id="tb-avatar"'):
        assert key in html, f"管理壳缺少用户区元素: {key}"
    js = call("GET", "/static/js/admin.js", base).text
    for key in ('AUTH_API = "/api/v1/auth"', "sessionStorage", '"Bearer " + TOKEN',
                "gotoLogin", "401", "wecom:config:read"):
        assert key in js, f"admin.js 缺少鉴权逻辑: {key}"
    for sec in ALL_SECRETS:
        assert sec not in html and sec not in js


def run_sec_checks():
    """SEC：响应与服务日志无密码/token 明文（登录响应自身返回的 token 除外）。"""
    for body, is_login_resp in resp_bodies:
        if is_login_resp:
            # 登录响应允许且仅允许出现「它自己签发的那个 token」
            for t in tokens_seen:
                if t in body:
                    import json as _json
                    try:
                        own = _json.loads(body).get("token")
                    except Exception:  # noqa: BLE001
                        own = None
                    assert t == own, "登录响应出现了非本次签发的 token"
            continue
        for sec in ALL_SECRETS:
            assert sec not in body, f"响应泄露密码: {sec[:6]}***"
        for t in tokens_seen:
            assert t not in body, "非登录响应泄露 token"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    for p in (TEST_DB, TEST_DB2):
        if p.exists():
            p.unlink()

    # 确保父进程 DATABASE_URL 已设置（供 _qa_db_hook 抽象层直查断言；MySQL 模式下 hook 已注入）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    print("QA（W2 登录鉴权）开始")

    print("\n== UNIT 密码哈希 / token 工具 ==")
    try:
        unit_security()
        record("PASS", "pbkdf2 格式/校验/随机盐；token 生成与 SHA-256 摘要")
    except AssertionError as exc:
        record("FAIL", "pbkdf2 格式/校验/随机盐；token 生成与 SHA-256 摘要", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "pbkdf2 格式/校验/随机盐；token 生成与 SHA-256 摘要",
               f"非预期异常 {type(exc).__name__}: {exc}")

    # ---- E2E 主服务（TTL 3s / 锁 4s 加速）----
    proc, base, log_path = start_server(TEST_DB, "w2_auth_server.log", {
        "SCRM_ADMIN_PASSWORD": ADMIN_PASSWORD,
        "SCRM_SESSION_TTL_SECONDS": "3",
        "SCRM_LOGIN_LOCKOUT_SECONDS": "4",
    })
    try:
        print(f"\n== E2E 鉴权链路（服务 {base}，独立测试库）==")
        try:
            run_e2e(base, True)
            record("PASS", "E2E 主组：登录/统一提示/锁定/过期/登出/改密吊销/403/带 token 访问/审计")
        except AssertionError as exc:
            record("FAIL", "E2E 主组：登录/统一提示/锁定/过期/登出/改密吊销/403/带 token 访问/审计", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "E2E 主组：登录/统一提示/锁定/过期/登出/改密吊销/403/带 token 访问/审计",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== FE 前端（登录页/管理壳鉴权接入）==")
        try:
            run_frontend_checks(base)
            record("PASS", "登录页/管理壳：关键元素、Bearer 携带、401 跳转、菜单权限过滤")
        except AssertionError as exc:
            record("FAIL", "登录页/管理壳：关键元素、Bearer 携带、401 跳转、菜单权限过滤", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "登录页/管理壳：关键元素、Bearer 携带、401 跳转、菜单权限过滤",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== SEC 安全验证 ==")
        sec_error = None
        try:
            run_sec_checks()
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
            for sec in ALL_SECRETS:
                if sec in log_text:
                    raise AssertionError(f"服务日志泄露密码: {sec[:6]}***")
            for t in tokens_seen:
                if t in log_text:
                    raise AssertionError("服务日志泄露 token")
        except AssertionError as exc:
            sec_error = str(exc)
        if sec_error:
            record("FAIL", "响应/日志无密码与 token 明文", sec_error)
        else:
            record("PASS", "响应/日志无密码与 token 明文")
    finally:
        stop_server(proc)

    # ---- 初始账号引导（独立库两段启动；MySQL 模式下由 run_boot_check 内部 SKIP）----
    print("\n== E2E 初始账号引导 ==")
    if not os.environ.get("DATABASE_URL", "").startswith("mysql"):
        try:
            run_boot_check()
            record("PASS", "admin 首建（随机密码打印一次）/ 重启不覆盖已改密码")
        except AssertionError as exc:
            record("FAIL", "admin 首建（随机密码打印一次）/ 重启不覆盖已改密码", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "admin 首建（随机密码打印一次）/ 重启不覆盖已改密码",
                   f"非预期异常 {type(exc).__name__}: {exc}")

    # ---- 报告 ----
    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    lines = ["", "=" * 72, f"QA（W2）测试报告 | 通过 {n_pass} | 失败 {n_fail}", "=" * 72]
    for s, name, msg in results:
        lines.append(f"[{s:4}] {name}" + (f"  —— {msg}" if msg else ""))
    report = "\n".join(lines)
    print(report)
    REPORT_FILE.write_text(report + "\n", encoding="utf-8")
    print(f"\n报告: {REPORT_FILE}")

    for p in (TEST_DB, TEST_DB2):
        if p.exists() and n_fail == 0:
            p.unlink()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
