# -*- coding: utf-8 -*-
"""独立 QA 验证脚本（W2 登录鉴权 + RBAC）—— 严过关（Yan）。

与工程师自测脚本（tests/test_w2_auth.py）互补，聚焦其未覆盖的场景：

A  匿名与畸形凭证攻击面：
   A1 全部 16 个业务端点无 token → 401（工程师仅抽查 5 个）
   A2 畸形 Authorization 头（Token/Basic/无值/纯空格）→ 401；
      小写 bearer / 双空格携带真 token → 200（解析口径正向验证）
   A3 篡改 token（改 1 字符）→ 401
B  登录爆破与锁定：
   B1 不存在用户名连续 7 次失败 → 全 400 同文案（防枚举），不误触发锁定 423
   B2 真实账号锁 10s：第 6 次正确密码 423；锁定期间另一账号登录不受影响
C  会话生命周期：
   C1 双会话并发：登出其一，另一会话不受影响
   C2 改密吊销该用户全部会话（含「另一浏览器」会话）
   C3 滑动续期真实生效（TTL=6s：半程后续期 → 原过期点仍 200 → 续期点后 401）
D  RBAC 交叉：
   D1 wecom_member 角色：读 200 / 写 403 / 配置 403（权限集只读）
   D2 ops_manager：可触发同步（用于 creator 归属验证），配置读 403
   D3 403 优先于业务校验（无配置时 viewer 触发同步 → 403 而非 400）
E  存储与响应安全：
   E1 token_hash 摘要链路：sha256(登录响应明文 token) == 库中 token_hash；
      password_hash 为 pbkdf2$ 格式非明文；system_session 无明文 token
   E2 登录请求 422（密码在请求体中）无 input/ctx 回显、无密码值回显
   E3 X-Forwarded-For 审计：登录记录的 client_ip 取 XFF 首段
   E4 登录成功后 failed_login_count 清零（DB 级）
F  业务归属与前端：
   F1 同步任务 creator = 触发登录用户名（非固定 admin）
   F2 登录页/管理壳：sessionStorage 存 token（不落 localStorage）、
      401 跳转、退出登录清 token 的前端逻辑完整
   F3 /docs、/openapi.json 未鉴权（工程师遗留已知接受项，仅确认现状）

运行方式（在 wecom-admin 目录下）::

    python tests/test_w2_qa.py

独立测试库 + 空闲端口（不触碰 8300 与 data/scrm.db）；KEK 取 ../.kek_test。
"""
import hashlib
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
TEST_DB = PROJECT_DIR / "data" / "qa_w2_qa.db"
TEST_DB_TTL = PROJECT_DIR / "data" / "qa_w2_qa_ttl.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w2_report_indep.txt"

ADMIN_PASSWORD = "W2qaAdmin_Indep_001"
ADMIN_PASSWORD_NEW = "W2qaAdmin_Indep_002"
VIEWER_PASSWORD = "W2qaViewer_Indep_01"
MEMBER_PASSWORD = "W2qaMember_Indep_01"
OPS_PASSWORD = "W2qaOps_Indep_0001"
ALL_PASSWORDS = [ADMIN_PASSWORD, ADMIN_PASSWORD_NEW, VIEWER_PASSWORD,
                 MEMBER_PASSWORD, OPS_PASSWORD]

AUTH_BASE = "/api/v1/auth"
SYNC_BASE = "/api/v1/wecom/sync"
CONFIG_BASE = "/api/v1/wecom/config"

results = []
resp_bodies = []   # (text, is_login_ok_response)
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
    is_login_ok = path.rstrip("/").endswith("/auth/login") and r.status_code == 200
    resp_bodies.append((r.text, is_login_ok))
    return r


def login(base: str, username: str, password: str, **kw):
    return call("POST", f"{AUTH_BASE}/login", base,
                json={"username": username, "password": password}, **kw)


def _login_token(base: str, username: str, password: str, **kw) -> str:
    r = login(base, username, password, **kw)
    assert r.status_code == 200, f"登录 {username} 失败: {r.status_code} {r.text[:150]}"
    token = r.json()["token"]
    tokens_seen.append(token)
    return token


# ===========================================================================
# 服务子进程
# ===========================================================================
class Server:
    def __init__(self, db_path: Path, log_name: str, env_extra: dict):
        import httpx

        self.httpx = httpx
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        # MySQL 模式：启动前清空 QA 库（保证每次跑都用全新 schema）
        from tests._qa_db_hook import reset_mysql_qa_if_needed
        reset_mysql_qa_if_needed()
        env = os.environ.copy()
        env.update({
            "SCRM_KEK": KEK_FILE.read_text(encoding="utf-8").strip(),
            "DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{db_path.as_posix()}",
            "SCRM_ADMIN_PASSWORD": ADMIN_PASSWORD,
            "HOST": "127.0.0.1",
            "PORT": str(self.port),
            "PYTHONUNBUFFERED": "1",
        })
        env.update(env_extra)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.log_path = LOG_DIR / log_name
        self.log_file = open(self.log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
            stdout=self.log_file, stderr=subprocess.STDOUT,
        )

    def wait_ready(self, timeout: float = 20.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.httpx.get(f"{self.url}/healthz", timeout=2).status_code == 200:
                    return True
            except self.httpx.HTTPError:
                time.sleep(0.3)
        return False

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log_file.close()


def _query_sql(db_path: Path, sql: str, params=()):
    """只读 helper：MySQL 模式走注入 DSN，sqlite 模式走 db_path 文件。"""
    from tests._qa_db_hook import qa_query
    db_url = os.environ.get("DATABASE_URL", "")
    if db_url.startswith("mysql"):
        return qa_query(sql, params, db_url=db_url)
    return qa_query(sql, params, db_url=f"sqlite:///{db_path.as_posix()}")


def _exec_sql(db_path: Path, sql: str, params=()):
    """写库 helper：MySQL 模式走注入 DSN，sqlite 模式走 db_path 文件。"""
    from tests._qa_db_hook import qa_execute
    db_url = os.environ.get("DATABASE_URL", "")
    if db_url.startswith("mysql"):
        qa_execute(sql, params, db_url=db_url)
    else:
        qa_execute(sql, params, db_url=f"sqlite:///{db_path.as_posix()}")


def _seed_user(db_path: Path, username: str, role: str, password: str):
    from app.security import hash_password

    now = "2026-11-21 12:00:00"
    _exec_sql(db_path,
              "INSERT INTO system_user (username,password_hash,role,status,failed_login_count,"
              "remark,creator,create_time,updater,update_time,deleted)"
              " VALUES (?,?,'?role',1,0,'QA 独立直插','qa',?,'qa',?,0)"
              .replace("?role", role),
              (username, hash_password(password), now, now))


# ===========================================================================
# 主服务（默认 TTL / 锁 10s）上的独立场景
# ===========================================================================
ALL_BUSINESS_ENDPOINTS = [
    ("GET", f"{CONFIG_BASE}/"),
    ("POST", f"{CONFIG_BASE}/"),
    ("POST", f"{CONFIG_BASE}/test-connection"),
    ("POST", f"{CONFIG_BASE}/rotate"),
    ("GET", f"{CONFIG_BASE}/history"),
    ("POST", f"{SYNC_BASE}/contacts"),
    ("GET", f"{SYNC_BASE}/tasks"),
    ("GET", f"{SYNC_BASE}/tasks/1"),
    ("GET", f"{SYNC_BASE}/logs"),
    ("GET", f"{SYNC_BASE}/departments"),
    ("GET", f"{SYNC_BASE}/departments/store-mapping"),
    ("PUT", f"{SYNC_BASE}/departments/store-mapping"),
    ("GET", f"{SYNC_BASE}/members"),
    ("GET", f"{AUTH_BASE}/me"),
    ("POST", f"{AUTH_BASE}/logout"),
    ("PUT", f"{AUTH_BASE}/password"),
]


def run_group_A(base: str):
    """A：匿名与畸形凭证攻击面。"""
    # A1 全端点匿名 → 401
    failed = []
    for method, path in ALL_BUSINESS_ENDPOINTS:
        r = call(method, path, base, json={})
        if r.status_code != 401:
            failed.append(f"{method} {path} → {r.status_code}")
    assert not failed, f"匿名访问应全 401: {failed}"

    # A2 畸形 Authorization 头 → 401
    # 注：带尾随空格的 header 值（"Bearer   "）h11/httpx 协议层无法发送，
    #     其解析行为在下方 _parse_bearer 单元级验证
    admin_token = _login_token(base, "admin", ADMIN_PASSWORD)
    for bad in ("Token abcdef", "Basic YWRtaW4=", "Bearer"):
        r = call("GET", f"{AUTH_BASE}/me", base, headers={"Authorization": bad})
        assert r.status_code == 401, f"畸形头 {bad!r} 应 401: {r.status_code}"
    # 正向：小写 bearer / 双空格也应能解析（解析口径验证）
    r = call("GET", f"{AUTH_BASE}/me", base, headers={"Authorization": f"bearer {admin_token}"})
    assert r.status_code == 200, f"小写 bearer 应可解析: {r.status_code}"
    r = call("GET", f"{AUTH_BASE}/me", base, headers={"Authorization": f"Bearer  {admin_token}"})
    assert r.status_code == 200, f"Bearer 双空格应可解析: {r.status_code}"

    # A3 篡改 token（改末位 1 字符）→ 401
    tampered = admin_token[:-1] + ("A" if admin_token[-1] != "A" else "B")
    r = call("GET", f"{AUTH_BASE}/me", base, token=tampered)
    assert r.status_code == 401, f"篡改 token 应 401: {r.status_code}"
    # 伪造随机 token → 401
    r = call("GET", f"{SYNC_BASE}/tasks", base, token="totally-fake-token-123")
    assert r.status_code == 401

    # A2b 解析单元级：空值/空白 token 一律 None（httpx 发不出的形态在此覆盖）
    from app.rbac import _parse_bearer

    assert _parse_bearer(None) is None
    assert _parse_bearer("") is None
    assert _parse_bearer("Bearer") is None
    assert _parse_bearer("Bearer   ") is None
    assert _parse_bearer("Bearer \t") is None
    assert _parse_bearer("Token abc") is None
    assert _parse_bearer("Basic abc") is None
    assert _parse_bearer(f"Bearer {admin_token}") == admin_token
    assert _parse_bearer(f"bearer {admin_token}") == admin_token, "前缀应大小写不敏感"
    assert _parse_bearer(f"Bearer  {admin_token}") == admin_token, "双空格应容忍"


def run_group_B(base: str):
    """B：登录爆破与锁定。"""
    # B1 不存在用户名连发 7 次：全 400 同文案，不误报 423（无该账号行，无法锁定）
    msgs = set()
    for _ in range(7):
        r = login(base, "ghost_user_no_exist", "Whatever_Pass_9")
        assert r.status_code == 400, f"不存在用户应 400: {r.status_code}"
        msgs.add((r.status_code, r.json()["detail"]))
    assert len(msgs) == 1 and msgs.pop()[1] == "用户名或密码错误", "失败文案不统一（防枚举失效）"
    # 响应不泄露账号存在性线索（无「不存在/未注册」字样）
    r = login(base, "ghost_user_no_exist", "Whatever_Pass_9")
    assert "存在" not in r.json()["detail"] and "注册" not in r.json()["detail"]

    # B2 真实账号锁定（锁 10s）：5 次失败 → 第 6 次正确密码 423
    _seed_user(TEST_DB, "victim1", "viewer", VIEWER_PASSWORD)
    for _ in range(5):
        r = login(base, "victim1", "BadPass_0001")
        assert r.status_code == 400, f"失败尝试应 400: {r.status_code}"
    r = login(base, "victim1", VIEWER_PASSWORD)
    assert r.status_code == 423, f"锁定期间正确密码应 423: {r.status_code} {r.text[:120]}"
    assert "锁定" in r.json()["detail"], f"锁定提示异常: {r.text[:120]}"
    # 锁定期间另一账号（admin）登录不受影响
    r = login(base, "admin", ADMIN_PASSWORD)
    assert r.status_code == 200, f"他人锁定不应影响 admin: {r.status_code}"
    tokens_seen.append(r.json()["token"])
    # 锁定期间错误密码同样 423（先于密码校验）
    r = login(base, "victim1", "BadPass_0002")
    assert r.status_code == 423, f"锁定期间错误密码也应 423: {r.status_code}"


def run_group_C(base: str):
    """C：会话生命周期。"""
    # C1 双会话并发：登出其一不影响另一会话
    t1 = _login_token(base, "admin", ADMIN_PASSWORD)
    t2 = _login_token(base, "admin", ADMIN_PASSWORD)
    assert t1 != t2, "两次登录应签发不同 token"
    r = call("POST", f"{AUTH_BASE}/logout", base, token=t1)
    assert r.status_code == 200
    r = call("GET", f"{AUTH_BASE}/me", base, token=t1)
    assert r.status_code == 401, "登出会话应失效"
    r = call("GET", f"{AUTH_BASE}/me", base, token=t2)
    assert r.status_code == 200, "另一会话不应受登出影响"
    # C2 改密吊销全部会话（含另一会话）
    ta = _login_token(base, "admin", ADMIN_PASSWORD)      # 「另一浏览器」会话
    tb = _login_token(base, "admin", ADMIN_PASSWORD)      # 发起改密的会话
    r = call("PUT", f"{AUTH_BASE}/password", base, token=tb, json={
        "old_password": ADMIN_PASSWORD, "new_password": ADMIN_PASSWORD_NEW})
    assert r.status_code == 200, f"改密失败: {r.text[:150]}"
    for t in (ta, tb):
        r = call("GET", f"{AUTH_BASE}/me", base, token=t)
        assert r.status_code == 401, "改密后所有会话（含另一浏览器）都应 401"
    # 旧密码拒绝、新密码可登录
    r = login(base, "admin", ADMIN_PASSWORD)
    assert r.status_code == 400, "改密后旧密码应 400"
    r = login(base, "admin", ADMIN_PASSWORD_NEW)
    assert r.status_code == 200
    restore_token = r.json()["token"]
    tokens_seen.append(restore_token)
    # 还原密码（供后续用例）
    r = call("PUT", f"{AUTH_BASE}/password", base, token=restore_token, json={
        "old_password": ADMIN_PASSWORD_NEW, "new_password": ADMIN_PASSWORD})
    assert r.status_code == 200


def run_group_D(base: str):
    """D：RBAC 交叉（wecom_member / ops_manager / 403 优先级）。"""
    _seed_user(TEST_DB, "wecom_m1", "wecom_member", MEMBER_PASSWORD)
    _seed_user(TEST_DB, "ops_m1", "ops_manager", OPS_PASSWORD)

    # D1 wecom_member：权限集只读
    r = login(base, "wecom_m1", MEMBER_PASSWORD)
    assert r.status_code == 200, f"wecom_member 登录失败: {r.text[:150]}"
    data = r.json()
    perms = set(data["perms"])
    # W6 追加 wecom:group:read（PRD §2.2 客户群六角色可读，SELF 数据域天然限制）
    assert perms == {"wecom:dept:read", "wecom:member:read", "wecom:customer:read", "wecom:group:read"}, \
        f"wecom_member 权限集应为组织/客户/客户群只读: {perms}"
    assert data["user"]["role_name"] == "企微成员" and data["user"]["data_scope"] == "SELF"
    tm = r.json()["token"]
    tokens_seen.append(tm)
    # 读 200
    r = call("GET", f"{SYNC_BASE}/departments", base, token=tm)
    assert r.status_code == 200, "wecom_member 部门树只读应 200"
    r = call("GET", f"{SYNC_BASE}/members", base, token=tm)
    assert r.status_code == 200, "wecom_member 成员列表只读应 200"
    # 写/配置 403
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base, token=tm,
             json={"department_id": 1, "is_store": True})
    assert r.status_code == 403, "wecom_member 门店映射维护应 403"
    r = call("POST", f"{SYNC_BASE}/contacts", base, token=tm, json={})
    assert r.status_code == 403, "wecom_member 触发同步应 403"
    r = call("GET", f"{CONFIG_BASE}/", base, token=tm)
    assert r.status_code == 403, "wecom_member 配置读取应 403"
    r = call("GET", f"{SYNC_BASE}/tasks", base, token=tm)
    assert r.status_code == 403, "wecom_member 同步任务查看应 403"

    # D3 403 优先于业务校验：无配置时 viewer 触发同步 → 403（鉴权先行）
    tv = _login_token(base, "wecom_m1", MEMBER_PASSWORD)  # 复用只读账号即可
    r = call("POST", f"{SYNC_BASE}/contacts", base, token=tv, json={})
    assert r.status_code == 403, f"权限不足应 403（先于无配置 400）: {r.status_code}"

    # D2 ops_manager：可触发同步（先由 admin 保存配置），配置读 403
    to = _login_token(base, "ops_m1", OPS_PASSWORD)
    r = call("GET", f"{CONFIG_BASE}/", base, token=to)
    assert r.status_code == 403, "ops_manager 无配置读权限应 403"
    r = call("GET", f"{SYNC_BASE}/tasks", base, token=to)
    assert r.status_code == 200, "ops_manager 同步任务查看应 200"
    # 保存配置（admin 身份，假凭证）
    ta = _login_token(base, "admin", ADMIN_PASSWORD)
    r = call("POST", f"{CONFIG_BASE}/", base, token=ta, json={
        "corp_id": "wwW2QACorp000000001", "contact_secret": "W2qaFakeContact_S1",
        "app_secret": "W2qaFakeApp_S2", "agent_id": "1000002"})
    assert r.status_code == 200, f"admin 保存配置失败: {r.text[:150]}"
    # ops_manager 触发同步 → 200（有权限、有配置）
    r = call("POST", f"{SYNC_BASE}/contacts", base, token=to, json={})
    assert r.status_code == 200, f"ops_manager 触发同步应 200: {r.status_code} {r.text[:150]}"
    return r.json()["task_id"], to, ta


def run_group_E(db_path: Path, base: str, task_id: int, ops_token: str):
    """E：存储与响应安全。"""
    # E1 token_hash 摘要链路
    r = login(base, "admin", ADMIN_PASSWORD, headers={"X-Forwarded-For": "9.9.9.9, 10.0.0.1"})
    assert r.status_code == 200
    plain_token = r.json()["token"]
    tokens_seen.append(plain_token)
    th = hashlib.sha256(plain_token.encode("utf-8")).hexdigest()
    rows = _query_sql(db_path,
                      "SELECT token_hash, user_id, revoked FROM system_session WHERE token_hash=?",
                      (th,))
    assert rows, "登录响应明文 token 的 SHA-256 未落库（摘要链路断裂）"
    # 全库 token_hash 均为 64 位十六进制，绝无明文 token
    for (h,) in _query_sql(db_path, "SELECT token_hash FROM system_session"):
        assert len(h) == 64 and int(h, 16) >= 0, f"token_hash 形态异常: {h[:20]}"
        assert h != plain_token
    for t in tokens_seen:
        hashes = [r0[0] for r0 in _query_sql(db_path, "SELECT token_hash FROM system_session")]
        assert t not in hashes, "system_session 出现明文 token！"

    # password_hash 格式
    for (ph,) in _query_sql(db_path, "SELECT password_hash FROM system_user"):
        assert ph.startswith("pbkdf2$") and len(ph.split("$")) == 4, \
            f"password_hash 非 pbkdf2 格式: {ph[:20]}"
        for pwd in ALL_PASSWORDS:
            assert pwd != ph and pwd not in ph, "password_hash 出现明文密码"

    # E3 X-Forwarded-For 审计：client_ip 取 XFF 首段
    xff_rows = _query_sql(db_path,
                          "SELECT client_ip, user_agent FROM system_auth_log "
                          "WHERE username='admin' AND action='login' AND status=1 "
                          "ORDER BY id DESC LIMIT 1")
    assert xff_rows and xff_rows[0][0] == "9.9.9.9", f"XFF 首段未入审计: {xff_rows}"

    # E4 failed_login_count 清零：锁定账号在锁过期后成功登录 → 计数清零
    #（victim1 锁 10s，前面 B 组已触发；这里等待后登录验证）
    time.sleep(10.5)
    r = login(base, "victim1", VIEWER_PASSWORD)
    assert r.status_code == 200, f"锁过期后应可登录: {r.status_code} {r.text[:120]}"
    tokens_seen.append(r.json()["token"])
    cnt = _query_sql(db_path,
                     "SELECT failed_login_count, locked_until FROM system_user "
                     "WHERE username='victim1'")[0]
    assert cnt == (0, None), f"成功登录后计数/锁定未清零: {cnt}"

    # E2 登录请求 422：密码在请求体内，必须无回显
    r = call("POST", f"{AUTH_BASE}/login", base,
             json={"username": "admin", "password": 12345})   # 密码类型错误
    assert r.status_code == 422, f"密码类型错误应 422: {r.status_code}"
    for e in r.json()["detail"]:
        assert set(e.keys()) <= {"type", "loc", "msg"}, f"422 错误项含回显键: {e}"
    assert "12345" not in r.text, "422 回显了密码字段值"
    r = call("POST", f"{AUTH_BASE}/login", base,
             json={"password": ADMIN_PASSWORD})               # 缺 username
    assert r.status_code == 422
    assert ADMIN_PASSWORD not in r.text, "缺字段 422 回显了密码"
    r = call("PUT", f"{AUTH_BASE}/password", base, token=ops_token,
             json={"old_password": OPS_PASSWORD, "new_password": 123})
    assert r.status_code == 422
    assert set(r.json()["detail"][0].keys()) <= {"type", "loc", "msg"}
    assert "123" not in r.text

    # F1 同步任务 creator = 触发登录用户名（ops_manager，非固定 admin）
    creator_rows = _query_sql(db_path,
                              "SELECT id, creator, trigger_type FROM wecom_sync_task "
                              "WHERE id=?", (task_id,))
    assert creator_rows, f"同步任务 #{task_id} 不存在"
    assert creator_rows[0][1] == "ops_m1", \
        f"任务 creator 应为触发登录用户 ops_m1: {creator_rows[0]}"
    assert creator_rows[0][2] == "manual"


def run_group_F(base: str):
    """F：前端鉴权接入。"""
    # 登录页
    r = call("GET", "/static/login.html", base)
    assert r.status_code == 200 and "utf-8" in r.headers.get("content-type", "").lower()
    html = r.text
    for key in ('id="inp-user"', 'id="inp-pass"', 'id="btn-login"', 'id="err-box"',
                "/api/v1/auth/login", 'sessionStorage.setItem("scrm_token"',
                "location.replace"):
        assert key in html, f"登录页缺少关键逻辑: {key}"
    # 仅注释提到 localStorage（说明不使用）；实际 API 调用不得出现
    for api in ("localStorage.setItem", "localStorage.getItem", "localStorage.removeItem"):
        assert api not in html, f"登录页使用了 localStorage: {api}"

    # 管理壳 auth 接线
    js = call("GET", "/static/js/admin.js", base).text
    for key in ('AUTH_API = "/api/v1/auth"', 'sessionStorage.getItem("scrm_token"',
                'sessionStorage.removeItem("scrm_token")', '"Bearer " + TOKEN',
                "gotoLogin", "r.status === 401", 'AUTH_API + "/me"',
                'AUTH_API + "/logout"'):
        assert key in js, f"admin.js 缺少鉴权接线: {key}"
    for api in ("localStorage.setItem", "localStorage.getItem", "localStorage.removeItem"):
        assert api not in js, f"admin.js 使用了 localStorage: {api}"
    # 登录页 423/400 分支处理
    login_html = html
    assert "423" in login_html and "用户名或密码错误" in login_html, "登录页错误分支处理缺失"

    # F3 /docs 与 /openapi.json 未鉴权（已知接受项，仅确认现状）
    r = call("GET", "/openapi.json", base)
    assert r.status_code == 200, "openapi.json 现状应为可匿名访问（已知接受项）"

    # 根路径与静态资源
    r = call("GET", "/", base)
    assert r.status_code in (307, 302)
    for asset in ("/static/css/admin.css", "/static/js/config-page.js"):
        assert call("GET", asset, base).status_code == 200


def _sec_checks(log_path: Path):
    """响应与服务日志无密码明文；token 仅出现在登录成功响应自身。"""
    for body, is_login_ok in resp_bodies:
        for pwd in ALL_PASSWORDS:
            assert pwd not in body, f"响应泄露密码: {pwd[:8]}***"
        if not is_login_ok:
            for t in tokens_seen:
                assert t not in body, "非登录响应泄露 token"
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    for pwd in ALL_PASSWORDS:
        assert pwd not in log_text, f"服务日志泄露密码: {pwd[:8]}***"
    for t in tokens_seen:
        assert t not in log_text, "服务日志泄露 token"
    # 审计表 remark 无密码/token
    joined = "\n".join(str(r0) for r0 in _query_sql(
        TEST_DB, "SELECT username, action, status, remark FROM system_auth_log"))
    for pwd in ALL_PASSWORDS:
        assert pwd not in joined, "鉴权审计泄露密码"
    for t in tokens_seen:
        assert t not in joined, "鉴权审计泄露 token"


# ===========================================================================
# TTL 专用服务：滑动续期与过期
# ===========================================================================
def run_sliding_renewal():
    """C3：TTL=6s 下的滑动续期与过期（独立服务，避免影响主场景）。"""
    server = Server(TEST_DB_TTL, "w2_qa_ttl_server.log",
                    {"SCRM_SESSION_TTL_SECONDS": "6"})
    try:
        assert server.wait_ready(), "TTL 服务启动失败"
        base = server.url
        t0 = time.time()
        r = login(base, "admin", ADMIN_PASSWORD)
        assert r.status_code == 200
        token = r.json()["token"]
        tokens_seen.append(token)
        exp1 = None
        r = call("GET", f"{AUTH_BASE}/me", base, token=token)
        assert r.status_code == 200
        exp1 = r.json()["session_expires_at"]
        # 剩余 > 半程（3s）时不续期：立刻再查，过期时间应不变
        r = call("GET", f"{AUTH_BASE}/me", base, token=token)
        assert r.status_code == 200 and r.json()["session_expires_at"] == exp1, \
            "半程内不应触发续期"
        # t≈4s：剩余 2s < 半程 3s → 触发续期（+6s）
        time.sleep(4.0 - (time.time() - t0))
        r = call("GET", f"{AUTH_BASE}/me", base, token=token)
        assert r.status_code == 200
        exp2 = r.json()["session_expires_at"]
        assert exp2 > exp1, f"半程后应续期: {exp1} → {exp2}"
        # 原过期点（t0+6s）之后仍有效（已续期）
        time.sleep(max(0, (t0 + 6.5) - time.time()))
        r = call("GET", f"{AUTH_BASE}/me", base, token=token)
        assert r.status_code == 200, "原过期点后仍应有效（滑动续期生效）"
        # 续期后的过期点（约 t0+10s）之后 → 401
        time.sleep(max(0, (t0 + 11.5) - time.time()))
        r = call("GET", f"{AUTH_BASE}/me", base, token=token)
        assert r.status_code == 401, "续期后的过期点之后应 401"
    finally:
        server.stop()


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    for p in (TEST_DB, TEST_DB_TTL):
        if p.exists():
            p.unlink()
    print("独立 QA（W2 登录鉴权 + RBAC）开始")
    print(f"独立测试库: {TEST_DB}")

    os.environ["SCRM_KEK"] = KEK_FILE.read_text(encoding="utf-8").strip()
    # 本进程内 import app.*（security/rbac）时的 engine 指向（仅创建 engine，不连接）
    os.environ.setdefault("DATABASE_URL", "sqlite:///" + TEST_DB.as_posix())

    server = Server(TEST_DB, "w2_qa_server.log",
                    {"SCRM_LOGIN_LOCKOUT_SECONDS": "10"})
    try:
        print(f"\n== 主服务 {server.url}（锁 10s / 默认 TTL）==")
        if not server.wait_ready():
            record("FAIL", "服务启动 + GET /healthz（空闲端口，非 8300）", "20s 内未就绪")
            return 1
        record("PASS", "服务启动 + GET /healthz（空闲端口，非 8300）")

        groups = [
            ("A 匿名与畸形凭证攻击面（16 端点 401 / 畸形头 / 篡改 token）", run_group_A),
            ("B 登录爆破防枚举 + 锁定隔离（423 / 他账号不受影响）", run_group_B),
            ("C 会话生命周期（双会话并发 / 登出隔离 / 改密吊销全部会话）", run_group_C),
        ]
        task_id = None
        for name, fn in groups:
            try:
                fn(server.url)
                record("PASS", name)
            except AssertionError as exc:
                record("FAIL", name, str(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

        # D 组需要返回 task_id 供 E/F 组验证 creator
        try:
            task_id, ops_token, admin_token = run_group_D(server.url)
            record("PASS", "D RBAC 交叉（wecom_member 只读 / ops_manager 触发权 / 403 优先级）")
        except AssertionError as exc:
            record("FAIL", "D RBAC 交叉（wecom_member 只读 / ops_manager 触发权 / 403 优先级）", str(exc))
            task_id, ops_token = None, None
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "D RBAC 交叉（wecom_member 只读 / ops_manager 触发权 / 403 优先级）",
                   f"非预期异常 {type(exc).__name__}: {exc}")
            task_id, ops_token = None, None

        if task_id is not None:
            try:
                run_group_E(TEST_DB, server.url, task_id, ops_token)
                record("PASS", "E 存储安全（token_hash 摘要链路 / pbkdf2 / XFF 审计 / 422 无回显 / creator 归属）")
            except AssertionError as exc:
                record("FAIL", "E 存储安全（token_hash 摘要链路 / pbkdf2 / XFF 审计 / 422 无回显 / creator 归属）", str(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", "E 存储安全（token_hash 摘要链路 / pbkdf2 / XFF 审计 / 422 无回显 / creator 归属）",
                       f"非预期异常 {type(exc).__name__}: {exc}")

        try:
            run_group_F(server.url)
            record("PASS", "F 前端鉴权接入（sessionStorage / Bearer / 401 跳转 / 退出清 token / openapi 现状）")
        except AssertionError as exc:
            record("FAIL", "F 前端鉴权接入（sessionStorage / Bearer / 401 跳转 / 退出清 token / openapi 现状）", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "F 前端鉴权接入（sessionStorage / Bearer / 401 跳转 / 退出清 token / openapi 现状）",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== SEC 安全验证 ==")
        try:
            _sec_checks(server.log_path)
            record("PASS", "S 响应/日志/审计无密码与 token 明文")
        except AssertionError as exc:
            record("FAIL", "S 响应/日志/审计无密码与 token 明文", str(exc))
    finally:
        server.stop()

    print("\n== C3 滑动续期（TTL=6s 专用服务）==")
    try:
        run_sliding_renewal()
        record("PASS", "C3 滑动续期真实生效（半程内不续 / 半程后续期 / 原过期点后仍有效 / 续期点后 401）")
    except AssertionError as exc:
        record("FAIL", "C3 滑动续期真实生效（半程内不续 / 半程后续期 / 原过期点后仍有效 / 续期点后 401）", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "C3 滑动续期真实生效（半程内不续 / 半程后续期 / 原过期点后仍有效 / 续期点后 401）",
               f"非预期异常 {type(exc).__name__}: {exc}")

    # ---- 报告 ----
    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    n_skip = sum(1 for s, _, _ in results if s == "SKIP")
    lines = ["", "=" * 72,
             f"独立 QA（W2）测试报告 | 通过 {n_pass} | 失败 {n_fail} | 跳过 {n_skip}",
             "=" * 72]
    for s, name, msg in results:
        lines.append(f"[{s:4}] {name}" + (f"  —— {msg}" if msg else ""))
    report = "\n".join(lines)
    print(report)
    REPORT_FILE.write_text(report + "\n", encoding="utf-8")
    print(f"\n服务日志: {LOG_DIR} | 报告: {REPORT_FILE}")

    for p in (TEST_DB, TEST_DB_TTL):
        if p.exists() and n_fail == 0:
            p.unlink()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
