# -*- coding: utf-8 -*-
"""独立 QA 验证脚本（W3 行级数据权限）—— 严过关（Yan）。

与工程师自测脚本（tests/test_w3_scope.py）互补，聚焦其未覆盖的攻击面：

组织树（比工程师更深一层，SUB 递归必须到第 3 层）：
    根(1) ─ 门店A(10,is_store) ─ A子1(1001) ─ A子2(1002)
         └ 门店B(20,is_store) ─ B子1(2001)
    成员：root_m(根) a_mgr(门店A) a_s1(A子1) a_s2(A子2) b_mgr(门店B) b_s1(B子1) multi_m(A子1+B子1)

S  越权矩阵（含最易错的 DEPT 边界）：
   S1 admin=ALL 全量（6 部门 7 成员）
   S2 SUB(dept_scope=门店A)：子树闭包到第 3 层（A子2 成员可见），不含 B 侧任何数据
   S3 DEPT(绑定 b_mgr)：仅门店B 本部门成员 b_mgr——**B子1 的 b_s1/multi_m 必须不可见**
   S4 SELF(绑定 multi_m)：仅本人；部门树两节点（A子1/B子1）父不可见均提升为根
   S5 NONE(纯后台无绑定)：全空
H  水平越权：DEPT 用户以 B子1/A子1 的 department_id 与 keyword 篡改参数 → 空集（200 不报错）；
   不可见任务详情 404 与不存在任务 404 **响应逐字节一致**（防探测）
T  任务/日志：SUB 可见创建人=本人+可见成员绑定账号；viewer 无 sync:read → 403
C  缓存生命周期（TTL=5s 实测）：
   C1 TTL 内脏数据变更不可见（缓存命中）→ TTL 过期后可见（直查生效）
   C2 同步完成钩子 invalidate：触发（假凭证失败）后立即可见，不等 TTL
   C3 缓存键含 wecom_userid：管理员改绑定后立即生效（不等 TTL）
U  用户管理（admin 专用）：
   U1 六角色账号各一创建成功；非法角色 422 无回显；密码 422 无回显
   U2 PUT 字段级语义：缺 role 字段=不改；显式 dept_scope=null=清空（两次 GET 验差异）；
      显式 role=null 不改（422 由类型系统先行？实测口径）
   U3 reset-password：既有会话全 401 + **锁定计数清零（锁定期重置后立即可登录）**
   U4 末位管理员保护补集：存在第二个 admin 时降权允许（唯一时才拒绝）
   U5 非 admin（ops_manager）调全部 4 端点 → 403
   U6 审计 user_create/user_update/user_reset_password 落库且无密码明文
X  升级兼容：手工构造 W2 旧库（system_user 无 dept_scope 列）→ 启动 ALTER 补列、
   旧账号密码哈希原样、可登录
E  安全常规：响应/日志无密码/token/secret 明文；422 无 input/ctx
F  前端：用户管理页关键元素与权限点控显隐

运行方式（在 wecom-admin 目录下）::

    python tests/test_w3_qa.py

独立测试库 + 空闲端口（不触碰 8300 与 data/scrm.db）；KEK 取 ../.kek_test。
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
TEST_DB = PROJECT_DIR / "data" / "qa_w3_indep.db"
TEST_DB_LEGACY = PROJECT_DIR / "data" / "qa_w3_legacy.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w3_report_indep.txt"

ADMIN_PASSWORD = "W3qaAdmin_Indep_01"
PWD_SUB = "W3qaSub_Indep_0001"
PWD_DEPT = "W3qaDept_Indep_001"
PWD_SELF = "W3qaSelf_Indep_001"
PWD_NONE = "W3qaNone_Indep_001"
PWD_FIELD = "W3qaField_Indep_01"
PWD_LOCK = "W3qaLock_Indep_001"
PWD_ADMIN2 = "W3qaAdmin2_Indep_1"
PWD_RESET = "W3qaReset_Indep_01"
ALL_SECRETS = [ADMIN_PASSWORD, PWD_SUB, PWD_DEPT, PWD_SELF, PWD_NONE, PWD_FIELD,
               PWD_LOCK, PWD_ADMIN2, PWD_RESET,
               "W3qaFakeContact_S3", "W3qaFakeApp_S4"]
FAKE_CONTACT_SECRET = "W3qaFakeContact_S3"
FAKE_APP_SECRET = "W3qaFakeApp_S4"
CORP_ID = "wwW3QACorp000000003"

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
SYNC_BASE = "/api/v1/wecom/sync"
CONFIG_BASE = "/api/v1/wecom/config"

# 组织数据（local id 按插入顺序）：
# 1 根(we1)  2 门店A(we10,is_store)  3 A子1(we1001,parent2)  4 A子2(we1002,parent3)
# 5 门店B(we20,is_store)  6 B子1(we2001,parent5)
SEED_DEPTS = [
    (1, "根部门", None, 1, 0),
    (10, "门店A", 1, 2, 1),
    (1001, "A子1", 2, 3, 0),
    (1002, "A子2", 3, 4, 0),
    (20, "门店B", 1, 5, 1),
    (2001, "B子1", 5, 6, 0),
]
# (wecom_userid, name, mobile, [local dept ids])
SEED_MEMBERS = [
    ("root_m", "根成员", "13900000001", [1]),
    ("a_mgr", "A店长", "13900000002", [2]),
    ("a_s1", "A子一员工", "13900000003", [3]),
    ("a_s2", "A子二员工", "13900000004", [4]),
    ("b_mgr", "B店长", "13900000005", [5]),
    ("b_s1", "B子一员工", "13900000006", [6]),
    ("multi_m", "多部门员工", "13900000007", [3, 6]),
]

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
    is_login_ok = path.rstrip("/").endswith("/auth/login") and r.status_code == 200
    resp_bodies.append((r.text, is_login_ok))
    return r


def login(base: str, username: str, password: str):
    return call("POST", f"{AUTH_BASE}/login", base,
                json={"username": username, "password": password})


def _login_token(base: str, username: str, password: str) -> str:
    r = login(base, username, password)
    assert r.status_code == 200, f"登录 {username} 失败: {r.status_code} {r.text[:150]}"
    token = r.json()["token"]
    tokens_seen.append(token)
    return token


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
            # legacy/兼容性子进程：仅外部显式注入 MySQL DSN 时继承，
            # 否则强制用本用例独立库（避免 main() setdefault 的主库 env 泄漏到 legacy 子进程）
            "DATABASE_URL": os.environ.get("SCRM_TEST_DATABASE_URL") or f"sqlite:///{db_path.as_posix()}",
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


def _exec_sql(db_path: Path, sql: str, params=()):
    """写库 helper：MySQL 模式走注入 DSN，sqlite 模式走 db_path 文件。"""
    from tests._qa_db_hook import qa_execute
    db_url = os.environ.get("DATABASE_URL", "")
    if db_url.startswith("mysql"):
        qa_execute(sql, params, db_url=db_url)
    else:
        qa_execute(sql, params, db_url=f"sqlite:///{db_path.as_posix()}")


def _query_sql(db_path: Path, sql: str, params=()):
    """只读 helper：MySQL 模式走注入 DSN，sqlite 模式走 db_path 文件。"""
    from tests._qa_db_hook import qa_query
    db_url = os.environ.get("DATABASE_URL", "")
    if db_url.startswith("mysql"):
        return qa_query(sql, params, db_url=db_url)
    return qa_query(sql, params, db_url=f"sqlite:///{db_path.as_posix()}")


def seed_org_data():
    """直插组织数据 + 直插两条任务（creator 归属可见性测试用）。"""
    now = "2026-11-21 12:00:00"
    for wecom_id, name, parent, order, is_store in SEED_DEPTS:
        _exec_sql(TEST_DB,
            "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,order_no,"
            "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (wecom_id, name, parent, wecom_id, order, is_store, name, now, now, now))
    for userid, name, mobile, dept_list in SEED_MEMBERS:
        _exec_sql(TEST_DB,
            "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,is_leader,"
            "status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,NULL,0,1,?,'admin',?,'admin',?,0)",
            (userid, name, mobile, dept_list[0], now, now, now))
        for dep in dept_list:
            _exec_sql(TEST_DB,
                "INSERT INTO wecom_member_dept (member_id,department_id) "
                " VALUES ((SELECT id FROM wecom_member WHERE wecom_userid=?), ?)",
                (userid, dep))
    # 直插任务（self_view / dept_lead 名义创建；供 SUB 可见创建人测试）
    for creator in ("self_view", "dept_lead"):
        _exec_sql(TEST_DB,
            "INSERT INTO wecom_sync_task (task_type,trigger_type,status,total,success,fail,"
            "start_time,end_time,remark,creator,create_time,updater,update_time,deleted)"
            " VALUES ('contact','manual','success',1,1,0,?,?,NULL,?,?,'admin',?,0)",
            (now, now, creator, now, now))


def _member_ids(base: str, token: str) -> set:
    r = call("GET", f"{SYNC_BASE}/members?page=1&page_size=100", base, token=token)
    assert r.status_code == 200, f"成员列表失败: {r.status_code} {r.text[:150]}"
    return {m["wecom_userid"] for m in r.json()["items"]}, r.json()["total"]


def _flat_depts(tree):
    out = []
    for n in tree or []:
        out.append(n)
        out.extend(_flat_depts(n.get("children") or []))
    return out


def _dept_tree(base: str, token: str):
    r = call("GET", f"{SYNC_BASE}/departments", base, token=token)
    assert r.status_code == 200, f"部门树失败: {r.status_code}"
    return r.json()["items"]


# ===========================================================================
# 主服务场景
# ===========================================================================
def run_scope_matrix(base: str):
    """S/H/T：越权矩阵 + 水平越权 + 任务日志可见性。"""
    admin_token = _login_token(base, "admin", ADMIN_PASSWORD)
    seed_org_data()

    # 创建五档账号（六角色在 U1 一起造，此处先造档位账号）
    accounts = [
        ("sub_ops", PWD_SUB, {"role": "ops_manager", "dept_scope": 10}),       # SUB 门店A
        ("dept_lead", PWD_DEPT, {"role": "store_leader", "wecom_userid": "b_mgr"}),  # DEPT 门店B
        ("self_view", PWD_SELF, {"role": "viewer", "wecom_userid": "multi_m"}),      # SELF
        ("none_acct", PWD_NONE, {"role": "ops_specialist"}),                         # NONE
    ]
    for username, password, extra in accounts:
        r = call("POST", f"{USERS_BASE}", base, token=admin_token,
                 json={"username": username, "password": password, **extra})
        assert r.status_code == 200, f"创建 {username} 失败: {r.status_code} {r.text[:150]}"

    toks = {u: _login_token(base, u, p) for u, p, _ in accounts}

    # ---- S1 admin 全量 ----
    ids, total = _member_ids(base, admin_token)
    assert total == 7 and len(ids) == 7, f"admin 应见全部 7 成员: {total}"
    flat = _flat_depts(_dept_tree(base, admin_token))
    assert {n["wecom_dept_id"] for n in flat} == {1, 10, 1001, 1002, 20, 2001}, "admin 部门全量错误"

    # ---- S2 SUB(dept_scope=门店A)：递归到第 3 层 ----
    ids, total = _member_ids(base, toks["sub_ops"])
    assert ids == {"a_mgr", "a_s1", "a_s2", "multi_m"}, \
        f"SUB 可见成员错误（应含第 3 层 A子2 的 a_s2）: {ids}"
    flat = _flat_depts(_dept_tree(base, toks["sub_ops"]))
    wid_set = {n["wecom_dept_id"] for n in flat}
    assert wid_set == {10, 1001, 1002}, f"SUB 子树闭包错误: {wid_set}"
    # 树形结构：门店A 为根，A子1 为其子，A子2 为 A子1 之子
    root_a = [n for n in _dept_tree(base, toks["sub_ops"]) if n["wecom_dept_id"] == 10][0]
    c1 = root_a["children"][0]
    assert c1["wecom_dept_id"] == 1001 and c1["children"][0]["wecom_dept_id"] == 1002, \
        "SUB 树形层级错误"
    # 不含 B 侧与根
    assert "b_mgr" not in ids and "root_m" not in ids, "SUB 泄露 B 侧/根成员"

    # ---- S3 DEPT(绑定 b_mgr)：仅门店B 本部门（KEY：B子1 成员不可见） ----
    ids, total = _member_ids(base, toks["dept_lead"])
    assert ids == {"b_mgr"}, f"DEPT 应仅门店B 本部门成员 b_mgr: {ids}"
    # 最易错边界：B子1 的 b_s1 / multi_m（跨部门归属 B子1）必须不可见
    assert "b_s1" not in ids and "multi_m" not in ids, "DEPT 档泄露子部门成员（核心边界失败）"
    flat = _flat_depts(_dept_tree(base, toks["dept_lead"]))
    assert {n["wecom_dept_id"] for n in flat} == {20}, f"DEPT 部门应仅门店B: {flat}"

    # ---- S4 SELF(绑定 multi_m)：仅本人 + 双部门节点提升为根 ----
    ids, total = _member_ids(base, toks["self_view"])
    assert ids == {"multi_m"}, f"SELF 应仅本人: {ids}"
    roots = _dept_tree(base, toks["self_view"])
    root_wids = [n["wecom_dept_id"] for n in roots]
    assert root_wids == [1001, 2001], f"SELF 两部门节点应均为根（父不可见提升）: {root_wids}"

    # ---- S5 NONE：全空 ----
    ids, total = _member_ids(base, toks["none_acct"])
    assert total == 0 and ids == set(), "NONE 应空集"
    roots = _dept_tree(base, toks["none_acct"])
    assert roots == [], "NONE 部门应空集"

    # ---- H 水平越权：篡改筛选参数 → 空集（不报错、不泄露） ----
    # dept_lead 以 B子1(local 6) 筛选——B子1 是门店B 的子部门，DEPT 不含 → 空集
    r = call("GET", f"{SYNC_BASE}/members?department_id=6", base, token=toks["dept_lead"])
    assert r.status_code == 200 and r.json()["total"] == 0, \
        f"DEPT 越权筛选 B子1 应空集: {r.status_code} {r.json()['total']}"
    # dept_lead 以 A子1(local 3) 筛选 → 空集
    r = call("GET", f"{SYNC_BASE}/members?department_id=3", base, token=toks["dept_lead"])
    assert r.status_code == 200 and r.json()["total"] == 0
    # keyword 命中他人成员 → 空集
    r = call("GET", f"{SYNC_BASE}/members?keyword=A子", base, token=toks["dept_lead"])
    assert r.status_code == 200 and r.json()["total"] == 0, "DEPT 关键字命中他人成员应空集"
    # self_view 以门店A(local 2) 筛选 → 空集
    r = call("GET", f"{SYNC_BASE}/members?department_id=2", base, token=toks["self_view"])
    assert r.status_code == 200 and r.json()["total"] == 0
    # admin 对照组：B子1 筛选正常返回 2（b_s1 + multi_m）
    r = call("GET", f"{SYNC_BASE}/members?department_id=6", base, token=admin_token)
    assert r.json()["total"] == 2, "admin B子1 筛选对照组失败"

    # ---- T 任务/日志可见性 ----
    # 触发两个真实任务（admin 与 sub_ops 各一；假凭证会优雅 failed）
    r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token, json={
        "corp_id": CORP_ID, "contact_secret": FAKE_CONTACT_SECRET,
        "app_secret": FAKE_APP_SECRET, "agent_id": "1000002"})
    assert r.status_code == 200, f"保存配置失败: {r.text[:150]}"
    r = call("POST", f"{SYNC_BASE}/contacts", base, token=admin_token, json={})
    assert r.status_code == 200, f"admin 触发失败: {r.text[:150]}"
    task_admin = r.json()["task_id"]
    # 等待任务终态（假凭证快速失败）再触发第二个，避免 DB 级 409 running 拦截
    deadline = time.time() + 90
    while time.time() < deadline:
        d = call("GET", f"{SYNC_BASE}/tasks/{task_admin}", base, token=admin_token)
        if d.status_code == 200 and d.json()["status"] != "running":
            break
        time.sleep(0.5)
    else:
        raise AssertionError(f"admin 任务 #{task_admin} 未结束")
    r = call("POST", f"{SYNC_BASE}/contacts", base, token=toks["sub_ops"], json={})
    assert r.status_code == 200, f"sub_ops 触发失败: {r.text[:150]}"
    task_sub = r.json()["task_id"]
    # sub_ops 的任务也等终态（避免影响后续 409/可见性判定时的 running 状态）
    deadline = time.time() + 90
    while time.time() < deadline:
        d = call("GET", f"{SYNC_BASE}/tasks/{task_sub}", base, token=admin_token)
        if d.status_code == 200 and d.json()["status"] != "running":
            break
        time.sleep(0.5)
    else:
        raise AssertionError(f"sub_ops 任务 #{task_sub} 未结束")

    # sub_ops 视角：可见 = 自己触发 + 直插的 self_view 任务（multi_m 绑定账号在可见域内）
    r = call("GET", f"{SYNC_BASE}/tasks?page=1&page_size=100", base, token=toks["sub_ops"])
    assert r.status_code == 200
    sub_visible_total = r.json()["total"]
    # 期望：sub_ops 自己 1 条 + self_view 直插 1 条 = 2（admin、dept_lead 的不可见）
    assert sub_visible_total == 2, f"SUB 可见任务数应 2: {sub_visible_total}"
    # admin 视角全量：2 触发 + 2 直插 = 4
    r = call("GET", f"{SYNC_BASE}/tasks?page=1&page_size=100", base, token=admin_token)
    assert r.json()["total"] == 4, f"admin 应见全部 4 任务: {r.json()['total']}"
    # 不可见任务详情 404 与不存在任务 404 响应一致（防探测）
    r_inv = call("GET", f"{SYNC_BASE}/tasks/{task_admin}", base, token=toks["sub_ops"])
    r_non = call("GET", f"{SYNC_BASE}/tasks/999999", base, token=toks["sub_ops"])
    assert r_inv.status_code == 404 and r_non.status_code == 404, \
        f"不可见/不存在任务均应 404: {r_inv.status_code}/{r_non.status_code}"
    assert r_inv.text == r_non.text.replace("999999", str(task_admin)), \
        f"404 响应可区分（泄露存在性）: {r_inv.text} vs {r_non.text}"
    # 可见任务详情 200
    r = call("GET", f"{SYNC_BASE}/tasks/{task_sub}", base, token=toks["sub_ops"])
    assert r.status_code == 200, "自己触发的任务详情应 200"
    # 不可见任务的日志 → 空集（task_admin 由 admin 触发）
    r = call("GET", f"{SYNC_BASE}/logs?task_id={task_admin}", base, token=toks["sub_ops"])
    assert r.status_code == 200 and r.json()["total"] == 0, "不可见任务日志应空集"
    # viewer 无 sync:read → 403（垂直越权）
    r = call("GET", f"{SYNC_BASE}/tasks", base, token=toks["self_view"])
    assert r.status_code == 403
    return toks, admin_token


def run_cache_lifecycle(base: str, toks: dict, admin_token: str):
    """C：缓存 TTL / 同步失效钩子 / 缓存键敏感（TTL=5s 实测）。"""
    # C1 TTL 内变更不可见 → 过期后可见
    ids, total = _member_ids(base, toks["dept_lead"])  # 预热缓存：{b_mgr}
    assert total == 1
    # 直插脏数据：b_s1 加入门店B（local 5）
    _exec_sql(TEST_DB, "INSERT INTO wecom_member_dept (member_id,department_id) "
                       "SELECT id, 5 FROM wecom_member WHERE wecom_userid='b_s1'")
    ids, total = _member_ids(base, toks["dept_lead"])  # 缓存命中：仍 1
    assert total == 1, f"TTL 内应命中缓存（脏数据不可见）: {total}"
    time.sleep(5.5)  # 过 TTL
    ids, total = _member_ids(base, toks["dept_lead"])  # 直查：2
    assert total == 2 and "b_s1" in ids, f"TTL 过期后应见新归属: {total} {ids}"

    # C2 同步完成钩子：触发（假凭证失败）后立即失效，不等 TTL
    _exec_sql(TEST_DB, "INSERT INTO wecom_member_dept (member_id,department_id) "
                       "SELECT id, 5 FROM wecom_member WHERE wecom_userid='a_s1'")
    ids, total = _member_ids(base, toks["dept_lead"])  # 预热：仍 2
    assert total == 2, f"预热应 2: {total}"
    t0 = time.time()
    r = call("POST", f"{SYNC_BASE}/contacts", base, token=admin_token, json={})
    assert r.status_code == 200, f"触发同步失败: {r.text[:150]}"
    tid = r.json()["task_id"]
    # 等任务终态（假凭证快速失败）
    deadline = time.time() + 60
    while time.time() < deadline:
        d = call("GET", f"{SYNC_BASE}/tasks/{tid}", base, token=admin_token)
        if d.status_code == 200 and d.json()["status"] != "running":
            break
        time.sleep(0.5)
    else:
        raise AssertionError("同步任务未结束")
    ids, total = _member_ids(base, toks["dept_lead"])  # 钩子失效后：3（不等 TTL）
    elapsed = time.time() - t0
    assert total == 3 and "a_s1" in ids, \
        f"同步后缓存未失效（应立即见 3 个成员）: {total} {ids}"
    assert elapsed < 5.0, f"同步失效钩子未生效（耗时 {elapsed:.1f}s 仍拿到新数据？可能为 TTL 过期巧合）"

    # C3 缓存键含绑定：管理员改 dept_lead 绑定 → 立即生效（不等 TTL）
    r = call("GET", f"{USERS_BASE}?keyword=dept_lead", base, token=admin_token)
    dept_lead_id = r.json()["items"][0]["id"]
    ids, total = _member_ids(base, toks["dept_lead"])  # 预热：3
    assert total == 3
    # 改绑 a_s2（A子2）→ DEPT 根变 A子2 → 仅 a_s2
    r = call("PUT", f"{USERS_BASE}/{dept_lead_id}", base, token=admin_token,
             json={"wecom_userid": "a_s2"})
    assert r.status_code == 200, f"改绑定失败: {r.text[:150]}"
    ids, total = _member_ids(base, toks["dept_lead"])  # 新键 → 立即新结果
    assert total == 1 and ids == {"a_s2"}, \
        f"改绑定后可见域应立即切换（缓存键未含 wecom_userid？）: {total} {ids}"
    # 还原绑定
    r = call("PUT", f"{USERS_BASE}/{dept_lead_id}", base, token=admin_token,
             json={"wecom_userid": "b_mgr"})
    assert r.status_code == 200


def run_user_mgmt(base: str, admin_token: str, toks: dict):
    """U：用户管理 API 独立场景。"""
    # U1 六角色账号各一（admin 已存在，再造其余五角色 + 第二个 admin）
    roles = ["admin", "ops_manager", "store_leader", "ops_specialist", "viewer", "wecom_member"]
    created = {}
    for role in roles:
        username = f"u_{role}"
        r = call("POST", f"{USERS_BASE}", base, token=admin_token,
                 json={"username": username, "password": PWD_FIELD, "role": role,
                       "remark": f"角色档 {role}"})
        assert r.status_code == 200, f"创建 {role} 失败: {r.status_code} {r.text[:150]}"
        item = r.json()
        created[role] = item
        assert item["role"] == role and item["data_scope"] == {
            "admin": "ALL", "ops_manager": "SUB", "store_leader": "DEPT",
            "ops_specialist": "SELF", "viewer": "SELF", "wecom_member": "SELF",
        }[role], f"{role} 档位映射错误: {item['data_scope']}"
        assert "password" not in item, "用户项不应含 password 字段"
    # 非法角色 → 422 无回显
    r = call("POST", f"{USERS_BASE}", base, token=admin_token,
             json={"username": "u_bad", "password": PWD_FIELD, "role": "superuser"})
    assert r.status_code == 422, f"非法角色应 422: {r.status_code}"
    for e in r.json()["detail"]:
        assert set(e.keys()) <= {"type", "loc", "msg"}, f"422 回显键: {e}"
    assert "superuser" not in r.text, "422 回显角色值"
    # 密码过短 → 422 无回显
    r = call("POST", f"{USERS_BASE}", base, token=admin_token,
             json={"username": "u_short", "password": "Sh0rt", "role": "viewer"})
    assert r.status_code == 422 and "Sh0rt" not in r.text, "短密码 422 回显"

    # U5 非 admin 调全部 4 端点 → 403（ops_manager 有一定权限但仍无用户管理权）
    r = login(base, "u_ops_manager", PWD_FIELD)
    assert r.status_code == 200
    ops_tok = r.json()["token"]
    tokens_seen.append(ops_tok)
    uid = created["viewer"]["id"]
    for method, path, kw in [
        ("GET", "", {}),
        ("POST", "", {"json": {"username": "hack9", "password": PWD_FIELD, "role": "admin"}}),
        ("PUT", f"/{uid}", {"json": {"role": "admin"}}),
        ("POST", f"/{uid}/reset-password", {"json": {"new_password": PWD_RESET}}),
    ]:
        r = call(method, f"{USERS_BASE}{path}", base, token=ops_tok, **kw)
        assert r.status_code == 403, f"非 admin {method} {path} 应 403: {r.status_code}"
    # 无 token → 401
    r = call("GET", f"{USERS_BASE}", base)
    assert r.status_code == 401

    # U2 字段级语义（u_field 账号，dept_scope=1001）
    r = call("POST", f"{USERS_BASE}", base, token=admin_token,
             json={"username": "u_field", "password": PWD_FIELD, "role": "viewer",
                   "dept_scope": 1001})
    assert r.status_code == 200, f"创建失败: {r.text[:150]}"
    fid = r.json()["id"]
    r = call("GET", f"{USERS_BASE}?keyword=u_field", base, token=admin_token)
    before = r.json()["items"][0]
    # 请求缺 role 字段（仅 remark）→ role/dept_scope 不变
    r = call("PUT", f"{USERS_BASE}/{fid}", base, token=admin_token,
             json={"remark": "字段级语义测试"})
    assert r.status_code == 200
    assert r.json()["role"] == "viewer" and r.json()["dept_scope"] == 1001, \
        "缺省字段不应被修改"
    # 显式 role=null → 不改（None 被跳过）
    r = call("PUT", f"{USERS_BASE}/{fid}", base, token=admin_token,
             json={"role": None, "remark": "null 角色不改"})
    assert r.status_code == 200 and r.json()["role"] == "viewer", \
        f"显式 role=null 应不改: {r.text[:150]}"
    # 显式 dept_scope=null → 清空（两次 GET 验差异）
    r = call("PUT", f"{USERS_BASE}/{fid}", base, token=admin_token, json={"dept_scope": None})
    assert r.status_code == 200 and r.json()["dept_scope"] is None, "null 应清空 dept_scope"
    r = call("GET", f"{USERS_BASE}?keyword=u_field", base, token=admin_token)
    after = r.json()["items"][0]
    assert before["dept_scope"] == 1001 and after["dept_scope"] is None, \
        f"两次 GET 差异验证失败: {before['dept_scope']} → {after['dept_scope']}"
    # 脏 dept_scope → 400
    r = call("PUT", f"{USERS_BASE}/{fid}", base, token=admin_token, json={"dept_scope": 99999})
    assert r.status_code == 400 and "部门不存在" in r.json()["detail"]

    # U3 reset-password：会话吊销 + 锁定计数清零
    # 先锁 u_lock（5 次失败）
    r = call("POST", f"{USERS_BASE}", base, token=admin_token,
             json={"username": "u_lock", "password": PWD_LOCK, "role": "viewer"})
    assert r.status_code == 200
    lock_id = r.json()["id"]
    r = login(base, "u_lock", PWD_LOCK)
    lock_tok = r.json()["token"]
    tokens_seen.append(lock_tok)
    for _ in range(5):
        login(base, "u_lock", "WrongPass_01")
    r = login(base, "u_lock", PWD_LOCK)
    assert r.status_code == 423, f"锁定后应 423: {r.status_code}"
    # 管理员重置（锁定期内）→ 锁定清零 + 旧会话吊销
    r = call("POST", f"{USERS_BASE}/{lock_id}/reset-password", base, token=admin_token,
             json={"new_password": PWD_RESET})
    assert r.status_code == 200, f"重置失败: {r.text[:150]}"
    r = call("GET", f"{AUTH_BASE}/me", base, token=lock_tok)
    assert r.status_code == 401, "重置后旧会话应吊销"
    r = login(base, "u_lock", PWD_RESET)
    assert r.status_code == 200, f"锁定期重置密码后应立即可登录（锁定未清零？）: {r.status_code} {r.text[:120]}"
    tokens_seen.append(r.json()["token"])
    cnt = _query_sql(TEST_DB, "SELECT failed_login_count, locked_until "
                              "FROM system_user WHERE username='u_lock'")[0]
    assert cnt == (0, None), f"重置后锁定计数未清零: {cnt}"
    # 旧密码失效
    r = login(base, "u_lock", PWD_LOCK)
    assert r.status_code == 400

    # U4 末位管理员保护补集：存在第二个 admin（u_admin）时允许降权
    admin2_id = created["admin"]["id"]
    # 唯一 admin 场景（原 admin）由工程师覆盖；这里验证「有两个 admin 时降权被允许」
    # 用 u_admin 的会话降权原 admin → 应允许
    r = login(base, "u_admin", PWD_FIELD)
    assert r.status_code == 200
    admin2_tok = r.json()["token"]
    tokens_seen.append(admin2_tok)
    r = call("GET", f"{USERS_BASE}?keyword=admin&role=admin&page_size=100", base,
             token=admin_token)
    orig_admin_id = [it for it in r.json()["items"] if it["username"] == "admin"][0]["id"]
    r = call("PUT", f"{USERS_BASE}/{orig_admin_id}", base, token=admin2_tok,
             json={"role": "viewer"})
    assert r.status_code == 200, f"存在第二 admin 时降权应允许: {r.status_code} {r.text[:150]}"
    # 恢复
    r = call("PUT", f"{USERS_BASE}/{orig_admin_id}", base, token=admin2_tok,
             json={"role": "admin"})
    assert r.status_code == 200
    # 降权第二个 admin（此时仅剩原 admin 启用）→ 也应允许
    r = call("PUT", f"{USERS_BASE}/{admin2_id}", base, token=admin_token,
             json={"role": "viewer"})
    assert r.status_code == 200, "两个 admin 降其一应允许"
    # 现在只剩原 admin：再试停用自己 → 拒绝（唯一启用 admin）
    r = call("PUT", f"{USERS_BASE}/{orig_admin_id}", base, token=admin_token,
             json={"status": 0})
    assert r.status_code == 400 and "管理员" in r.json()["detail"], \
        f"末位管理员停用应拒绝: {r.status_code} {r.text[:150]}"

    # U6 审计落库（无密码明文）
    rows = _query_sql(TEST_DB, "SELECT username, action, status, remark FROM system_auth_log")
    actions = {(u, a, s) for u, a, s, _ in rows}
    assert ("admin", "user_create", 1) in actions, "缺少创建审计"
    assert ("admin", "user_update", 1) in actions, "缺少更新审计"
    assert ("admin", "user_reset_password", 1) in actions, "缺少重置审计"
    joined = "\n".join(f"{u}|{a}|{s}|{rm}" for u, a, s, rm in rows)
    for sec in ALL_SECRETS:
        assert sec not in joined, f"用户管理审计泄露密码: {sec[:8]}***"


def run_frontend(base: str):
    r = call("GET", "/static/index.html", base)
    assert r.status_code == 200
    html = r.text
    for key in ('id="page-users"', 'id="tb-user"', 'id="m-user"', 'id="m-userpwd"',
                'id="btn-user-create"', 'id="u-role"', 'id="u-dept"', 'id="np-password"'):
        assert key in html, f"管理壳缺少用户管理元素: {key}"
    js = call("GET", "/static/js/admin.js", base).text
    for key in ('USERS_API = "/api/v1/auth/users"', "system:user:read",
                "system:user:write", "reset-password", "loadUsers"):
        assert key in js, f"admin.js 缺少用户管理逻辑: {key}"
    for sec in ALL_SECRETS:
        assert sec not in html and sec not in js, "前端泄露密码"


def run_sec(log_path: Path):
    for body, is_login_ok in resp_bodies:
        if is_login_ok:
            continue
        for sec in ALL_SECRETS:
            assert sec not in body, f"响应泄露敏感值: {sec[:8]}***"
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    for sec in ALL_SECRETS:
        assert sec not in log_text, f"服务日志泄露敏感值: {sec[:8]}***"
    for t in tokens_seen:
        assert t not in log_text, "服务日志泄露 token"
    # DB 无密码明文
    for (ph,) in _query_sql(TEST_DB, "SELECT password_hash FROM system_user"):
        assert ph.startswith("pbkdf2$"), f"密码哈希格式异常: {ph[:16]}"
        for sec in ALL_SECRETS:
            assert sec not in ph


# ===========================================================================
# X：W2 旧库升级兼容（system_user 无 dept_scope 列）
# ===========================================================================
def run_legacy_upgrade():
    if TEST_DB_LEGACY.exists():
        TEST_DB_LEGACY.unlink()
    # 手工构造 W2 形态的 system_user 表（无 dept_scope 列）
    from app.security import hash_password

    os.environ["SCRM_KEK"] = KEK_FILE.read_text(encoding="utf-8").strip()
    os.environ.setdefault("DATABASE_URL", "sqlite:///" + TEST_DB_LEGACY.as_posix())
    con = sqlite3.connect(TEST_DB_LEGACY.as_posix())
    con.execute("""
        CREATE TABLE system_user (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username VARCHAR(64) NOT NULL,
            password_hash VARCHAR(255) NOT NULL,
            role VARCHAR(32) NOT NULL,
            wecom_userid VARCHAR(64),
            status INTEGER NOT NULL,
            failed_login_count INTEGER NOT NULL DEFAULT 0,
            locked_until DATETIME,
            remark VARCHAR(255),
            creator VARCHAR(64) NOT NULL DEFAULT 'system',
            create_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updater VARCHAR(64) NOT NULL DEFAULT 'system',
            update_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            deleted INTEGER NOT NULL DEFAULT 0,
            CONSTRAINT uk_username UNIQUE (username)
        )
    """)
    con.execute("INSERT INTO system_user (username,password_hash,role,status,"
                "failed_login_count,creator,updater) VALUES ('oldadmin',?, 'ops_manager',1,0,"
                "'system','system')", (hash_password(PWD_FIELD),))
    con.commit()
    con.close()

    server = Server(TEST_DB_LEGACY, "w3_legacy_server.log", {})
    try:
        assert server.wait_ready(), "旧库服务启动失败"
        base = server.url
        # ALTER 补列
        cols = {r[1] for r in _query_sql(TEST_DB_LEGACY, "PRAGMA table_info(system_user)")}
        assert "dept_scope" in cols, f"ALTER 未补 dept_scope 列: {cols}"
        # 旧数据原样（密码哈希未被改动）
        row = _query_sql(TEST_DB_LEGACY, "SELECT password_hash, role, status FROM system_user "
                                         "WHERE username='oldadmin'")[0]
        assert row[1] == "ops_manager" and row[2] == 1, "旧数据被改动"
        # 旧密码可登录（哈希兼容）
        r = login(base, "oldadmin", PWD_FIELD)
        assert r.status_code == 200, f"旧库账号登录失败: {r.status_code} {r.text[:150]}"
        tokens_seen.append(r.json()["token"])
        # 其余新表也已建
        tabs = {t[0] for t in _query_sql(TEST_DB_LEGACY, "SELECT name FROM sqlite_master "
                                                          "WHERE type='table'")}
        assert {"wecom_department", "wecom_sync_task", "system_session"} <= tabs
        # 日志含增量补列提示
        log_text = server.log_path.read_text(encoding="utf-8", errors="replace")
        assert "dept_scope" in log_text, "启动日志未提示增量补列"
    finally:
        server.stop()


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    for p in (TEST_DB, TEST_DB_LEGACY):
        if p.exists():
            p.unlink()
    print("独立 QA（W3 行级数据权限）开始")
    print(f"独立测试库: {TEST_DB}（缓存 TTL=5s 实测）")

    os.environ["SCRM_KEK"] = KEK_FILE.read_text(encoding="utf-8").strip()
    os.environ.setdefault("DATABASE_URL", "sqlite:///" + TEST_DB.as_posix())

    server = Server(TEST_DB, "w3_qa_server.log", {"SCRM_SCOPE_CACHE_TTL_SECONDS": "5"})
    toks = {}
    admin_token = None
    try:
        print(f"\n== 主服务 {server.url}（独立库，可见域缓存 TTL=5s）==")
        if not server.wait_ready():
            record("FAIL", "服务启动 + GET /healthz（空闲端口，非 8300）", "20s 内未就绪")
            return 1
        record("PASS", "服务启动 + GET /healthz（空闲端口，非 8300）")

        try:
            toks, admin_token = run_scope_matrix(server.url)
            record("PASS", "S/H/T 越权矩阵（三层SUB闭包/DEPT边界/SELF提升根/NONE/参数篡改空集/404防探测/任务日志）")
        except AssertionError as exc:
            record("FAIL", "S/H/T 越权矩阵（三层SUB闭包/DEPT边界/SELF提升根/NONE/参数篡改空集/404防探测/任务日志）", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "S/H/T 越权矩阵（三层SUB闭包/DEPT边界/SELF提升根/NONE/参数篡改空集/404防探测/任务日志）",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        if admin_token:
            try:
                run_cache_lifecycle(server.url, toks, admin_token)
                record("PASS", "C 缓存生命周期（TTL 命中/过期直查/同步失效钩子/缓存键含绑定）")
            except AssertionError as exc:
                record("FAIL", "C 缓存生命周期（TTL 命中/过期直查/同步失效钩子/缓存键含绑定）", str(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", "C 缓存生命周期（TTL 命中/过期直查/同步失效钩子/缓存键含绑定）",
                       f"非预期异常 {type(exc).__name__}: {exc}")

            try:
                run_user_mgmt(server.url, admin_token, toks)
                record("PASS", "U 用户管理（六角色/字段级语义/重置清锁/末位保护补集/非admin 403/审计）")
            except AssertionError as exc:
                record("FAIL", "U 用户管理（六角色/字段级语义/重置清锁/末位保护补集/非admin 403/审计）", str(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", "U 用户管理（六角色/字段级语义/重置清锁/末位保护补集/非admin 403/审计）",
                       f"非预期异常 {type(exc).__name__}: {exc}")

        try:
            run_frontend(server.url)
            record("PASS", "F 前端用户管理页（关键元素/权限点控显隐）")
        except AssertionError as exc:
            record("FAIL", "F 前端用户管理页（关键元素/权限点控显隐）", str(exc))

        print("\n== SEC 安全验证 ==")
        try:
            run_sec(server.log_path)
            record("PASS", "E 响应/日志/DB 无密码/token/secret 明文")
        except AssertionError as exc:
            record("FAIL", "E 响应/日志/DB 无密码/token/secret 明文", str(exc))
    finally:
        server.stop()

    print("\n== X W2 旧库升级兼容 ==")
    # sqlite legacy 文件专项（手工构造旧 schema + AUTOINCREMENT），MySQL 模式不适用
    if os.environ.get("DATABASE_URL", "").startswith("mysql"):
        record("SKIP", "X 旧库升级兼容（sqlite 文件专项，MySQL 模式不适用）")
    else:
        try:
            run_legacy_upgrade()
            record("PASS", "X 旧库 ALTER 补列 / 旧账号密码原样可登录 / 新表齐建")
        except AssertionError as exc:
            record("FAIL", "X 旧库 ALTER 补列 / 旧账号密码原样可登录 / 新表齐建", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "X 旧库 ALTER 补列 / 旧账号密码原样可登录 / 新表齐建",
                   f"非预期异常 {type(exc).__name__}: {exc}")

    # ---- 报告 ----
    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    n_skip = sum(1 for s, _, _ in results if s == "SKIP")
    lines = ["", "=" * 72,
             f"独立 QA（W3）测试报告 | 通过 {n_pass} | 失败 {n_fail} | 跳过 {n_skip}",
             "=" * 72]
    for s, name, msg in results:
        lines.append(f"[{s:4}] {name}" + (f"  —— {msg}" if msg else ""))
    report = "\n".join(lines)
    print(report)
    REPORT_FILE.write_text(report + "\n", encoding="utf-8")
    print(f"\n服务日志: {LOG_DIR} | 报告: {REPORT_FILE}")

    for p in (TEST_DB, TEST_DB_LEGACY):
        if p.exists() and n_fail == 0:
            p.unlink()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
