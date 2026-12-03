# -*- coding: utf-8 -*-
"""QA 验证脚本：W3 行级数据权限（SQL 层强制注入）+ 用户管理。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w3_scope.py

覆盖（评估报告 §2.2.2 越权测试点清单为基线）：
  UNIT  可见域计算：ALL 哨兵 / SELF 绑定与未绑定 / DEPT（成员归属 + dept_scope）
        / SUB 递归子孙 / 退化 NONE / TTL 缓存与失效
  E2E-1 SELF 用户成员列表仅本人；部门树裁剪到本人部门
  E2E-2 DEPT 用户仅本部门成员；不可见子树不返回（父不可见时可见子节点提升为根）
  E2E-3 SUB 用户含递归子部门；根=全公司时与 ALL 等价；admin 全量
  E2E-4 无绑定无 dept_scope 账号 → 空集（明确 NONE 语义）
  E2E-5 水平越权（参数篡改）：构造他部门 department_id 筛选 → 空集
  E2E-6 任务/日志按 creator ∈ 可见成员过滤；不可见任务详情 404（防探测）
  E2E-7 用户管理接口非 admin → 403（垂直越权）
  E2E-8 用户管理：创建/字段级更新/null 清空/重置密码吊销会话/重名 409/
        非法角色 422/脏 dept_scope 400/末位管理员保护
  E2E-9 更新 dept_scope 后可见域即时生效（缓存禁用）
  FE    管理壳用户管理页关键元素与权限点菜单显隐
  SEC   响应/日志无任何密码明文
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
TEST_DB = PROJECT_DIR / "data" / "qa_w3_scope.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w3_report.txt"

ADMIN_PASSWORD = "W3AdminPass_Qa123"
PWD_SELF1 = "W3SelfOne_456"
PWD_DEPT1 = "W3DeptOne_789"
PWD_SUB1 = "W3SubOne_012"
PWD_NONE1 = "W3NoneOne_345"
PWD_SELFPWD = "W3ResetPwd_678"
ALL_SECRETS = [ADMIN_PASSWORD, PWD_SELF1, PWD_DEPT1, PWD_SUB1, PWD_NONE1, PWD_SELFPWD]

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
SYNC_BASE = "/api/v1/wecom/sync"

# 组织测试数据（local id 按插入顺序自增）：
# 部门：1 总部(root)  2 成都宝悦(parent 1, is_store)  3 宝悦销售组(parent 2)
#       4 成都宝创(parent 1)  5 宝创销售组(parent 4)
# 成员：1 zhangsan(部门 2、3)  2 lisi(部门 3)  3 wangwu(部门 5)  4 zhaoliu(部门 1)
SEED_DEPTS = [
    # (wecom_dept_id, name, parent_local_id, order_no, is_store)
    (1, "总部", None, 1, 0),
    (10, "成都宝悦", 1, 2, 1),
    (101, "宝悦销售组", 2, 3, 0),
    (11, "成都宝创", 1, 4, 1),
    (111, "宝创销售组", 4, 5, 0),
]
SEED_MEMBERS = [
    # (wecom_userid, name, department_ids...)
    ("zhangsan", "张三", [2, 3]),
    ("lisi", "李四", [3]),
    ("wangwu", "王五", [5]),
    ("zhaoliu", "赵六", [1]),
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
    is_login_resp = path.rstrip("/").endswith("/auth/login") and r.status_code == 200
    resp_bodies.append((r.text, is_login_resp))
    return r


def login(base: str, username: str, password: str):
    return call("POST", f"{AUTH_BASE}/login", base, json={"username": username, "password": password})


# ===========================================================================
# UNIT：可见域计算（内存库 + ORM 直插）
# ===========================================================================
def _unit_session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    import app.models  # noqa: F401

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)()


def _seed_unit(db):
    from app.models import WeComDepartment, WeComMember, WeComMemberDept

    local_ids = {}
    for wecom_id, name, parent, order, is_store in SEED_DEPTS:
        d = WeComDepartment(wecom_dept_id=wecom_id, name=name, parent_id=parent,
                            order_no=order, is_store=is_store, status=1, creator="t", updater="t")
        db.add(d)
        db.flush()
        local_ids[wecom_id] = d.id
    for userid, name, dept_list in SEED_MEMBERS:
        m = WeComMember(wecom_userid=userid, name=name, status=1, creator="t", updater="t")
        db.add(m)
        db.flush()
        for dep in dept_list:
            db.add(WeComMemberDept(member_id=m.id, department_id=dep))
    db.commit()
    return local_ids


def _login_user(user_id, username, role, wecom_userid=None, dept_scope=None):
    from app.rbac import LoginUser

    from app.rbac import DATA_SCOPES
    return LoginUser(
        user_id=user_id, username=username, role=role, role_name=role,
        data_scope=DATA_SCOPES.get(role, "SELF"), perms=frozenset(),
        wecom_userid=wecom_userid, dept_scope=dept_scope,
    )


def unit_scope():
    from app import data_scope
    from app.rbac import DATA_SCOPES

    db = _unit_session()
    _seed_unit(db)
    # E2E 服务禁用缓存，UNIT 单独验证缓存逻辑
    old_ttl = data_scope.SCOPE_CACHE_TTL_SECONDS
    data_scope.SCOPE_CACHE_TTL_SECONDS = 0

    try:
        # 1. ALL：哨兵（集合字段 None = 不限制）
        scope = data_scope.get_visible_scope(_login_user(9, "root", "admin"), db)
        assert scope.level == "ALL" and scope.member_ids is None and scope.dept_ids is None
        assert scope.unrestricted is True

        # 2. SELF 绑定成员：仅本人成员 + 本部门（部门树裁剪到本人部门）
        scope = data_scope.get_visible_scope(
            _login_user(10, "self1", "ops_specialist", wecom_userid="zhangsan"), db)
        assert scope.level == "SELF", f"SELF 档位错误: {scope.level}"
        assert len(scope.member_ids) == 1, f"SELF 成员应为 1: {scope.member_ids}"
        assert scope.dept_ids == frozenset({2, 3}), f"SELF 部门应为本人部门: {scope.dept_ids}"
        assert scope.wecom_userids == frozenset({"zhangsan"})

        # 3. SELF 未绑定 → NONE（空成员集合）
        scope = data_scope.get_visible_scope(_login_user(11, "self2", "viewer"), db)
        assert scope.level == "NONE" and scope.member_ids == frozenset()

        # 4. DEPT（成员归属）：lisi 在 101 → 101 的全部成员（zhangsan + lisi）
        scope = data_scope.get_visible_scope(
            _login_user(12, "dept1", "store_leader", wecom_userid="lisi"), db)
        assert scope.level == "DEPT"
        assert scope.dept_ids == frozenset({3}), f"DEPT 部门应仅本部门: {scope.dept_ids}"
        assert scope.member_ids == frozenset({1, 2}), f"DEPT 成员错误: {scope.member_ids}"

        # 5. DEPT（纯后台账号 dept_scope）：企微部门 111（宝创销售组）→ 王五
        scope = data_scope.get_visible_scope(
            _login_user(13, "dept2", "store_leader", dept_scope=111), db)
        assert scope.dept_ids == frozenset({5})
        assert scope.member_ids == frozenset({3})

        # 6. SUB：dept_scope=10 → 子树 {10, 101} 成员 {zhangsan, lisi}
        scope = data_scope.get_visible_scope(
            _login_user(14, "sub1", "ops_manager", dept_scope=10), db)
        assert scope.level == "SUB"
        assert scope.dept_ids == frozenset({2, 3}), f"SUB 子树错误: {scope.dept_ids}"
        assert scope.member_ids == frozenset({1, 2})

        # 7. SUB 根=全公司 → 与 ALL 的集合等价（但 level 仍为 SUB，查询被限制）
        scope = data_scope.get_visible_scope(
            _login_user(15, "subroot", "ops_manager", dept_scope=1), db)
        assert scope.dept_ids == frozenset({1, 2, 3, 4, 5})
        assert scope.member_ids == frozenset({1, 2, 3, 4})

        # 8. 绑定成员 + dept_scope 并集（根部门取并集）
        scope = data_scope.get_visible_scope(
            _login_user(16, "mix1", "ops_manager", wecom_userid="wangwu", dept_scope=10), db)
        assert scope.dept_ids == frozenset({2, 3, 5}), f"并集根错误: {scope.dept_ids}"

        # 9. DEPT 未绑定未设 dept_scope → NONE（明确无数据语义）
        scope = data_scope.get_visible_scope(_login_user(17, "deptnone", "store_leader"), db)
        assert scope.level == "NONE" and scope.member_ids == frozenset()

        # 10. 可见创建人（任务过滤）：admin 不限；SUB 用户= 本人+可见成员绑定的账号
        from app.models import SystemUser
        from app.security import hash_password

        db.add(SystemUser(username="self1", password_hash=hash_password("x1234567"),
                          role="ops_specialist", wecom_userid="zhangsan", creator="t", updater="t"))
        db.add(SystemUser(username="dept1", password_hash=hash_password("x1234567"),
                          role="store_leader", wecom_userid="lisi", creator="t", updater="t"))
        db.commit()
        sub_scope = data_scope.get_visible_scope(
            _login_user(14, "sub1", "ops_manager", dept_scope=10), db)
        creators = data_scope.visible_task_creators(db, sub_scope, "sub1")
        assert creators == {"sub1", "self1", "dept1"}, f"可见创建人错误: {creators}"
        assert data_scope.visible_task_creators(db, data_scope.get_visible_scope(
            _login_user(9, "root", "admin"), db), "root") is None

        # 11. TTL 缓存：命中同一对象；invalidate 后重建
        data_scope.SCOPE_CACHE_TTL_SECONDS = 60
        data_scope.invalidate_scope_cache()
        login_u = _login_user(20, "cache1", "ops_manager", dept_scope=10)
        s1 = data_scope.get_visible_scope(login_u, db)
        s2 = data_scope.get_visible_scope(login_u, db)
        assert s1 is s2, "TTL 内应命中缓存（同一对象）"
        data_scope.invalidate_scope_cache()
        s3 = data_scope.get_visible_scope(login_u, db)
        assert s3 is not s1, "invalidate 后应重建"
        assert s3 == s1, "重建结果应一致"
        # 键含 dept_scope：换 dept_scope 不串缓存
        s4 = data_scope.get_visible_scope(
            _login_user(20, "cache1", "ops_manager", dept_scope=111), db)
        assert s4.dept_ids == frozenset({5}), "缓存键未区分 dept_scope"
    finally:
        data_scope.SCOPE_CACHE_TTL_SECONDS = old_ttl
        db.close()


# ===========================================================================
# E2E：服务子进程（独立库 + 空闲端口 + 可见域缓存禁用）
# ===========================================================================
def start_server():
    import httpx

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    # MySQL 模式：启动前清空 QA 库（保证每次跑都用全新 schema）
    from tests._qa_db_hook import reset_mysql_qa_if_needed
    reset_mysql_qa_if_needed()
    env = os.environ.copy()
    env.update({
        "SCRM_KEK": KEK_FILE.read_text(encoding="utf-8").strip(),
        "DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{TEST_DB.as_posix()}",
        "SCRM_ADMIN_PASSWORD": ADMIN_PASSWORD,
        "SCRM_SCOPE_CACHE_TTL_SECONDS": "0",  # 直插数据后即时生效
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "w3_scope_server.log"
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


def seed_org_data():
    """直插组织数据 + 同步任务/日志（模拟一次成功同步的结果，不触外网）。"""
    from tests._qa_db_hook import qa_execute
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("mysql"):
        db_url = f"sqlite:///{TEST_DB.as_posix()}"

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=db_url)

    now = "2026-11-21 10:00:00"
    for wecom_id, name, parent, order, is_store in SEED_DEPTS:
        _ex(
            "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,order_no,"
            "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (wecom_id, name, parent, wecom_id, order, is_store, name, now, now, now))
    for userid, name, dept_list in SEED_MEMBERS:
        _ex(
            "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,is_leader,"
            "status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,NULL,?,NULL,0,1,?,'admin',?,'admin',?,0)",
            (userid, name, dept_list[0], now, now, now))
        for dep in dept_list:
            _ex("INSERT INTO wecom_member_dept (member_id,department_id) "
                " VALUES ((SELECT id FROM wecom_member WHERE wecom_userid=?), ?)",
                (userid, dep))
    # 同步任务：admin 触发 / sub1 触发 / self1 触发（直插模拟，creator 即触发人）
    for creator, task_type in (("admin", "contact"), ("sub1", "contact"), ("self1", "contact")):
        _ex(
            "INSERT INTO wecom_sync_task (task_type,trigger_type,status,total,success,fail,"
            "start_time,end_time,remark,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,'manual','success',7,7,0,?,?,NULL,?,?,'admin',?,0)",
            (task_type, now, now, creator, now, now))
    # admin 任务的日志一条（验证日志可见域过滤）
    _ex(
        "INSERT INTO wecom_sync_log (sync_task_id,object_type,object_key,action,status,sync_time)"
        " VALUES (1,'member','zhangsan','skip',1,?)", (now,))


def _flat_depts(tree):
    out = []
    for n in tree or []:
        out.append(n)
        out.extend(_flat_depts(n.get("children") or []))
    return out


def run_e2e(base: str):
    admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]
    tokens_seen.append(admin_token)

    # ---------------- 数据准备：组织 + 任务 ----------------
    seed_org_data()

    # ---------------- 创建各档位测试账号（走用户管理 API）----------------
    accounts = [
        ("self1", PWD_SELF1, {"role": "ops_specialist", "wecom_userid": "zhangsan"}),
        ("dept1", PWD_DEPT1, {"role": "store_leader", "wecom_userid": "lisi"}),
        ("sub1", PWD_SUB1, {"role": "ops_manager", "dept_scope": 10}),
        ("none1", PWD_NONE1, {"role": "viewer"}),
    ]
    for username, password, extra in accounts:
        r = call("POST", f"{USERS_BASE}", base, token=admin_token,
                 json={"username": username, "password": password, **extra})
        assert r.status_code == 200, f"创建 {username} 失败: {r.status_code} {r.text[:150]}"
        assert "password" not in r.text.lower() or password not in r.text, "创建响应泄露密码"

    toks = {}
    for username, password, _ in accounts:
        r = login(base, username, password)
        assert r.status_code == 200, f"{username} 登录失败: {r.status_code} {r.text[:120]}"
        toks[username] = r.json()["token"]
        tokens_seen.append(toks[username])

    # ---------------- E2E-1: SELF ----------------
    r = call("GET", f"{SYNC_BASE}/members?page=1&page_size=50", base, token=toks["self1"])
    assert r.status_code == 200
    ml = r.json()
    assert ml["total"] == 1 and ml["items"][0]["wecom_userid"] == "zhangsan", \
        f"SELF 应仅本人: total={ml['total']}"
    r = call("GET", f"{SYNC_BASE}/departments", base, token=toks["self1"])
    flat = _flat_depts(r.json()["items"])
    assert {n["wecom_dept_id"] for n in flat} == {10, 101}, \
        f"SELF 部门树裁剪错误: {[n['wecom_dept_id'] for n in flat]}"
    # 不可见子树不返回：关键词命中其他部门成员 → 空
    r = call("GET", f"{SYNC_BASE}/members?keyword=王", base, token=toks["self1"])
    assert r.json()["total"] == 0, "SELF 不应看到他人成员（即使关键字命中）"

    # ---------------- E2E-2: DEPT ----------------
    r = call("GET", f"{SYNC_BASE}/members?page=1&page_size=50", base, token=toks["dept1"])
    ml = r.json()
    assert ml["total"] == 2, f"DEPT 应仅本部门成员: {ml['total']}"
    assert {m["wecom_userid"] for m in ml["items"]} == {"zhangsan", "lisi"}
    r = call("GET", f"{SYNC_BASE}/departments", base, token=toks["dept1"])
    flat = _flat_depts(r.json()["items"])
    assert {n["wecom_dept_id"] for n in flat} == {101}, \
        f"DEPT 部门树应仅本部门: {[n['wecom_dept_id'] for n in flat]}"
    # 父不可见 → 可见子节点提升为根（结构仍为树）
    roots = r.json()["items"]
    assert len(roots) == 1 and roots[0]["wecom_dept_id"] == 101, "DEPT 可见节点应提升为根"

    # ---------------- E2E-3: SUB 与 ALL ----------------
    r = call("GET", f"{SYNC_BASE}/departments", base, token=toks["sub1"])
    flat = _flat_depts(r.json()["items"])
    assert {n["wecom_dept_id"] for n in flat} == {10, 101}, \
        f"SUB 子树错误: {[n['wecom_dept_id'] for n in flat]}"
    r = call("GET", f"{SYNC_BASE}/members?page=1&page_size=50", base, token=toks["sub1"])
    assert r.json()["total"] == 2, "SUB 成员应为子树闭包成员"
    r = call("GET", f"{SYNC_BASE}/departments", base, token=admin_token)
    flat = _flat_depts(r.json()["items"])
    assert len(flat) == 5, f"admin 应全量部门: {len(flat)}"
    r = call("GET", f"{SYNC_BASE}/members?page=1&page_size=50", base, token=admin_token)
    assert r.json()["total"] == 4, "admin 应全量成员"

    # ---------------- E2E-4: 未绑定未设 dept_scope → 空集 ----------------
    r = call("GET", f"{SYNC_BASE}/members?page=1&page_size=50", base, token=toks["none1"])
    assert r.status_code == 200 and r.json()["total"] == 0, "NONE 应空集"
    r = call("GET", f"{SYNC_BASE}/departments", base, token=toks["none1"])
    assert r.status_code == 200 and r.json()["items"] == [], "NONE 部门应空集"

    # ---------------- E2E-5: 水平越权（参数篡改）→ 空集 ----------------
    # dept1 构造宝创销售组（local 5）的 department_id 筛选
    r = call("GET", f"{SYNC_BASE}/members?department_id=5", base, token=toks["dept1"])
    assert r.status_code == 200 and r.json()["total"] == 0, \
        f"越权部门参数应被强制交集为空: {r.json()['total']}"
    # self1 构造 root 部门（local 1）
    r = call("GET", f"{SYNC_BASE}/members?department_id=1", base, token=toks["self1"])
    assert r.json()["total"] == 0, "SELF 越权部门参数应空集"
    # admin 用同样参数正常返回（对照组）
    r = call("GET", f"{SYNC_BASE}/members?department_id=5", base, token=admin_token)
    assert r.json()["total"] == 1, "admin 部门筛选应正常"

    # ---------------- E2E-6: 任务/日志按 creator 过滤 ----------------
    # 任务：#1 admin、#2 sub1、#3 self1（sub1 的可见创建人 = sub1/self1/dept1）
    r = call("GET", f"{SYNC_BASE}/tasks?page=1&page_size=50", base, token=admin_token)
    assert r.json()["total"] == 3, f"admin 应见全部任务: {r.json()['total']}"
    r = call("GET", f"{SYNC_BASE}/tasks?page=1&page_size=50", base, token=toks["sub1"])
    tl = r.json()
    assert tl["total"] == 2, f"sub1 应见 2 条（自己+self1）: {tl['total']}"
    assert {it["id"] for it in tl["items"]} == {2, 3}, \
        f"sub1 任务集错误: {[it['id'] for it in tl['items']]}"
    # 不可见任务详情 → 404（防探测）
    r = call("GET", f"{SYNC_BASE}/tasks/1", base, token=toks["sub1"])
    assert r.status_code == 404, f"不可见任务详情应 404: {r.status_code}"
    r = call("GET", f"{SYNC_BASE}/tasks/2", base, token=toks["sub1"])
    assert r.status_code == 200, "可见任务详情应 200"
    # 日志：admin 任务 #1 的日志对 sub1 不可见
    r = call("GET", f"{SYNC_BASE}/logs?task_id=1", base, token=toks["sub1"])
    assert r.json()["total"] == 0, "不可见任务的日志应空集"
    r = call("GET", f"{SYNC_BASE}/logs?task_id=1", base, token=admin_token)
    assert r.json()["total"] >= 1, "admin 应见任务 #1 日志"
    # viewer 无 sync:read → 403（垂直越权）
    r = call("GET", f"{SYNC_BASE}/tasks", base, token=toks["none1"])
    assert r.status_code == 403, "viewer 访问任务列表应 403"

    # ---------------- E2E-7: 用户管理非 admin → 403 ----------------
    for username in ("self1", "sub1", "none1"):
        r = call("GET", f"{USERS_BASE}", base, token=toks[username])
        assert r.status_code == 403, f"{username} 访问用户列表应 403: {r.status_code}"
        r = call("POST", f"{USERS_BASE}", base, token=toks[username],
                 json={"username": "hack1", "password": "HackPass_999", "role": "admin"})
        assert r.status_code == 403, f"{username} 创建用户应 403: {r.status_code}"
    # 无 token → 401
    r = call("GET", f"{USERS_BASE}", base)
    assert r.status_code == 401

    # ---------------- E2E-8: 用户管理功能与校验 ----------------
    # 列表 + 角色筛选
    r = call("GET", f"{USERS_BASE}?role=store_leader", base, token=admin_token)
    assert r.status_code == 200 and r.json()["total"] == 1
    assert r.json()["items"][0]["username"] == "dept1"
    r = call("GET", f"{USERS_BASE}?keyword=self", base, token=admin_token)
    assert r.json()["total"] == 1, "关键字筛选错误"
    # 重名 → 409
    r = call("POST", f"{USERS_BASE}", base, token=admin_token,
             json={"username": "self1", "password": "DupPass_999", "role": "viewer"})
    assert r.status_code == 409, f"重名应 409: {r.status_code}"
    # 非法角色 → 422（Literal 校验，无 input 回显）
    r = call("POST", f"{USERS_BASE}", base, token=admin_token,
             json={"username": "badrole", "password": "BadRole_999", "role": "superuser"})
    assert r.status_code == 422 and "input" not in r.text and '"ctx"' not in r.text
    # 脏 dept_scope → 400
    r = call("POST", f"{USERS_BASE}", base, token=admin_token,
             json={"username": "badscope", "password": "BadScope_999", "role": "viewer", "dept_scope": 99999})
    assert r.status_code == 400 and "部门不存在" in r.json()["detail"]
    # 422 不回显密码
    r = call("POST", f"{USERS_BASE}", base, token=admin_token,
             json={"username": "shortpwd", "password": "Short1", "role": "viewer"})
    assert r.status_code == 422 and "Short1" not in r.text

    # 更新：dept1 改 dept_scope=111 并清空 wecom_userid（null 清空语义）
    r = call("GET", f"{USERS_BASE}?role=store_leader", base, token=admin_token)
    dept1_id = r.json()["items"][0]["id"]
    r = call("PUT", f"{USERS_BASE}/{dept1_id}", base, token=admin_token,
             json={"dept_scope": 111, "wecom_userid": None, "status": 1})
    assert r.status_code == 200, f"更新失败: {r.text[:150]}"
    upd = r.json()
    assert upd["dept_scope"] == 111 and upd["wecom_userid"] is None, "更新未生效"

    # ---------------- E2E-9: 更新后可见域即时生效（缓存禁用）----------------
    # dept1 现在 DEPT 根=企微 111（宝创销售组）→ 仅王五
    r = call("GET", f"{SYNC_BASE}/members?page=1&page_size=50", base, token=toks["dept1"])
    ml = r.json()
    assert ml["total"] == 1 and ml["items"][0]["wecom_userid"] == "wangwu", \
        f"更新后 DEPT 可见域未生效: total={ml['total']}"
    r = call("GET", f"{SYNC_BASE}/departments", base, token=toks["dept1"])
    flat = _flat_depts(r.json()["items"])
    assert {n["wecom_dept_id"] for n in flat} == {111}, "更新后部门树未生效"

    # 重置密码：吊销会话 + 新密码可登录
    r = call("GET", f"{USERS_BASE}?keyword=self1", base, token=admin_token)
    self1_id = r.json()["items"][0]["id"]
    r = call("POST", f"{USERS_BASE}/{self1_id}/reset-password", base, token=admin_token,
             json={"new_password": PWD_SELFPWD})
    assert r.status_code == 200 and "吊销" in r.json()["message"]
    r = call("GET", f"{AUTH_BASE}/me", base, token=toks["self1"])
    assert r.status_code == 401, "重置密码后旧会话应吊销"
    r = login(base, "self1", PWD_SELF1)
    assert r.status_code == 400, "旧密码应失效"
    r = login(base, "self1", PWD_SELFPWD)
    assert r.status_code == 200, "新密码应可登录"
    tokens_seen.append(r.json()["token"])

    # 末位管理员保护：admin 不能停用自己（唯一启用 admin）
    r = call("GET", f"{USERS_BASE}?keyword=admin", base, token=admin_token)
    admin_id = [it for it in r.json()["items"] if it["username"] == "admin"][0]["id"]
    r = call("PUT", f"{USERS_BASE}/{admin_id}", base, token=admin_token, json={"status": 0})
    assert r.status_code == 400 and "管理员" in r.json()["detail"], \
        f"末位管理员保护未生效: {r.status_code} {r.text[:120]}"
    r = call("PUT", f"{USERS_BASE}/{admin_id}", base, token=admin_token,
             json={"role": "viewer"})
    assert r.status_code == 400, "末位管理员降权应被拒绝"
    # 不存在的用户 → 404
    r = call("PUT", f"{USERS_BASE}/999999", base, token=admin_token, json={"status": 1})
    assert r.status_code == 404

    # ---------------- 审计落库 ----------------
    from tests._qa_db_hook import qa_query
    rows = qa_query(
        "SELECT username, action, status FROM system_auth_log ORDER BY id")
    actions = set((u, a, s) for u, a, s in rows)
    assert ("admin", "user_create", 1) in actions, "缺少用户创建审计"
    assert ("admin", "user_update", 1) in actions, "缺少用户更新审计"
    assert ("admin", "user_reset_password", 1) in actions, "缺少重置密码审计"


def run_frontend_checks(base: str):
    r = call("GET", "/static/index.html", base)
    assert r.status_code == 200
    html = r.text
    for key in ('id="page-users"', 'id="tb-user"', 'id="m-user"', 'id="m-userpwd"',
                'id="btn-user-create"', 'id="u-role"', 'id="u-dept"',
                'id="np-password"', 'id="user-role-filter"'):
        assert key in html, f"管理壳缺少用户管理元素: {key}"
    js = call("GET", "/static/js/admin.js", base).text
    for key in ('USERS_API = "/api/v1/auth/users"', 'system:user:read',
                'system:user:write', "loadUsers", "reset-password"):
        assert key in js, f"admin.js 缺少用户管理逻辑: {key}"
    for sec in ALL_SECRETS:
        assert sec not in html and sec not in js, "前端文件泄露密码"


def run_sec_checks():
    for body, is_login_resp in resp_bodies:
        if is_login_resp:
            continue
        for sec in ALL_SECRETS:
            assert sec not in body, f"响应泄露密码: {sec[:6]}***"
    log_text = (LOG_DIR / "w3_scope_server.log").read_text(encoding="utf-8", errors="replace")
    for sec in ALL_SECRETS:
        assert sec not in log_text, f"服务日志泄露密码: {sec[:6]}***"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    if TEST_DB.exists():
        TEST_DB.unlink()

    # 确保父进程 DATABASE_URL 已设置（供抽象层直查断言；MySQL 模式下 hook 已注入）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    print("QA（W3 行级数据权限）开始")

    print("\n== UNIT 可见域计算 ==")
    try:
        unit_scope()
        record("PASS", "可见域：ALL/SELF/DEPT/SUB/NONE/并集根/可见创建人/缓存与失效")
    except AssertionError as exc:
        record("FAIL", "可见域：ALL/SELF/DEPT/SUB/NONE/并集根/可见创建人/缓存与失效", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "可见域：ALL/SELF/DEPT/SUB/NONE/并集根/可见创建人/缓存与失效",
               f"非预期异常 {type(exc).__name__}: {exc}")

    proc, base, log_path = start_server()
    try:
        print(f"\n== E2E 行级过滤与用户管理（服务 {base}，独立测试库）==")
        try:
            run_e2e(base)
            record("PASS", "E2E 全组：SELF/DEPT/SUB/NONE/越权参数空集/任务日志过滤/用户管理/审计")
        except AssertionError as exc:
            record("FAIL", "E2E 全组：SELF/DEPT/SUB/NONE/越权参数空集/任务日志过滤/用户管理/审计", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "E2E 全组：SELF/DEPT/SUB/NONE/越权参数空集/任务日志过滤/用户管理/审计",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== FE 前端（用户管理页）==")
        try:
            run_frontend_checks(base)
            record("PASS", "用户管理页：关键元素、权限点菜单显隐、重置密码交互")
        except AssertionError as exc:
            record("FAIL", "用户管理页：关键元素、权限点菜单显隐、重置密码交互", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "用户管理页：关键元素、权限点菜单显隐、重置密码交互",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== SEC 安全验证 ==")
        try:
            run_sec_checks()
            record("PASS", "响应/日志无密码明文")
        except AssertionError as exc:
            record("FAIL", "响应/日志无密码明文", str(exc))
    finally:
        stop_server(proc)

    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    lines = ["", "=" * 72, f"QA（W3）测试报告 | 通过 {n_pass} | 失败 {n_fail}", "=" * 72]
    for s, name, msg in results:
        lines.append(f"[{s:4}] {name}" + (f"  —— {msg}" if msg else ""))
    report = "\n".join(lines)
    print(report)
    REPORT_FILE.write_text(report + "\n", encoding="utf-8")
    print(f"\n报告: {REPORT_FILE}")

    if n_fail == 0 and TEST_DB.exists():
        TEST_DB.unlink()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
