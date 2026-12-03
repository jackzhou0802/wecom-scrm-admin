# -*- coding: utf-8 -*-
"""独立 QA 验证脚本：W4 客户同步 + 客户列表/详情（工程师用例之外的补充面）。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w4_qa.py

与工程师 test_w4_customers.py 的差异定位（不做橡皮图章，全部自建场景/自建数据）：

  UNIT-A 同步引擎 cursor 多页翻页：单成员 150 客户，list 与 batch 均
        按 cursor 链分页（工程师 mock 单页返回，引擎翻页循环是盲区）
  UNIT-B 同步引擎 150 白名单成员分批：batch_get_by_user 拆 2 批（100+50），
        并集=全集（工程师只在客户端层验证了 >100 抛错，引擎分批未覆盖）
  UNIT-C 重绑定三幕 + 客户跨成员转移：解除→软失效→重加回→复活；
        客户从成员 B 转移到 A 后软失效不应误伤（工程师未覆盖）
  UNIT-D mask_unionid 边界（None / <8 位 / 恰 8 位 / 常规）
  E2E-1 行级 NONE 档补集：无绑定账号客户列表空集 + 详情 404
        （工程师只测了 SUB/DEPT/SELF 三档）
  E2E-2 store_dept_id 水平越权（他门店 id → 空集）与不存在门店 id 空集
  E2E-3 404 防探测：不可见客户 vs 不存在客户，状态码一致 + 响应体
        除回显的路径参数外逐字节一致（W3 确立口径；工程师只断言了状态码）
  E2E-4 reveal-unionid 补集：无 unionid 客户 → 400 且审计仍落库、
        审计 remark 内容核验（含 external_userid、不含明文）、
        短 unionid 客户脱敏 "****"、不存在客户 reveal → 404
  E2E-5 同 unionid 双客户：盲索引相等、密文不同、库内零明文（文件字节级扫描）
  E2E-6 422 客户筛选参数无回显（page=0 / page_size=101 / add_way=abc /
        非法日期 / 超长 keyword）
  E2E-7 性能复测：独立 1 万客户 + 1 万跟进，admin 列表 / 组合筛选 /
        SUB 档行级过滤三路计时（PRD C-01 ≤2s）
  FE     客户页关键元素
  SEC    响应 / 日志 / DB 文件三面明文扫描
"""
import asyncio
import os
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

# 环境准备：导入 app 前注入（测试 KEK + 独立测试库）
KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w4_indep.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w4_indep_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())

import httpx  # noqa: E402

results = []
resp_bodies = []  # (text, is_reveal_success)

ADMIN_PASSWORD = "QaW4IndepAdmin_Pw"

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
SYNC_BASE = "/api/v1/wecom/sync"
CUST_BASE = "/api/v1/wecom/customers"

# 本脚本专用的明文 unionid 集合（SEC：响应/日志/DB 文件不得出现，reveal 响应除外）
U_SHARED = "oQA4ShareUnion01"   # q1/q2 共用（同 unionid 双客户场景）
U_SHORT = "oQ4Sh"               # <8 位（脱敏整体 ****）
U_UNIQUE = "oQA4Unique0005"     # q5
ALL_PLAINTEXT_UNIONIDS = [U_SHARED, U_SHORT, U_UNIQUE]

# ---------------------------------------------------------------------------
# 组织种子（与工程师 W4 用例完全独立的一套部门/成员/客户）
# 部门 local id 1..5：1 集团总部 / 2 蓉城旗舰店(is_store) / 3 旗舰店一组 /
# 4 蓉城二店(is_store) / 5 二店一组
SEED_DEPTS = [
    (1, "集团总部", None, 1, 0),
    (20, "蓉城旗舰店", 1, 2, 1),
    (201, "旗舰店一组", 2, 3, 0),
    (21, "蓉城二店", 1, 4, 1),
    (211, "二店一组", 4, 5, 0),
]
SEED_MEMBERS = [
    ("qa_ming", "明成员", [3]),     # 旗舰店一组（门店甲子树）
    ("qa_hua", "华成员", [5]),      # 二店一组（门店乙子树）
    ("qa_zong", "总成员", [1]),     # 集团总部
]
# (external_userid, name, gender, unionid_or_None, corp_name, add_way, tags_json)
SEED_CUSTOMERS = [
    ("wmQAq1", "客户甲", 1, U_SHARED, None, 1, '["qaT1"]'),
    ("wmQAq2", "客户乙", 2, U_SHARED, "共享企业", 2, "[]"),
    ("wmQAq3", "客户丙", 1, None, None, 3, "[]"),
    ("wmQAq4", "客户丁", 0, U_SHORT, None, 4, "[]"),
    ("wmQAq5", "客户戊", 2, U_UNIQUE, "戊企业", 5, '["qaT2"]'),
]
# (external_userid, wecom_userid, follow_state, add_way, days_ago)
SEED_FOLLOWS = [
    ("wmQAq1", "qa_ming", "0", 1, 12),
    ("wmQAq2", "qa_hua", "0", 2, 10),
    ("wmQAq3", "qa_ming", "1", 3, 8),
    ("wmQAq4", "qa_zong", "0", 4, 6),
    ("wmQAq5", "qa_ming", "0", 5, 4),
    ("wmQAq5", "qa_zong", "0", 5, 2),
]

PWD_SELF = "QaW4IndepSelf_1"
PWD_SUB = "QaW4IndepSub_2"
PWD_NONE = "QaW4IndepNone_3"

PERF_PLAINTEXT_SAMPLES = []  # perf 造数时填充若干明文 unionid 供 SEC 扫描


def record(status: str, name: str, msg: str = "") -> None:
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def run_async(coro):
    return asyncio.run(coro)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def call(method: str, path: str, base: str, token: str = None, **kw):
    headers = kw.pop("headers", {})
    if token:
        headers.setdefault("Authorization", f"Bearer {token}")
    r = httpx.request(method, f"{base}{path}", timeout=kw.pop("timeout", 60),
                      headers=headers, **kw)
    is_reveal = path.rstrip("/").endswith("/reveal-unionid") and r.status_code == 200
    resp_bodies.append((r.text, is_reveal))
    return r


def login(base: str, username: str, password: str):
    return call("POST", f"{AUTH_BASE}/login", base, json={"username": username, "password": password})


# ===========================================================================
# UNIT 公共设施（内存库 + 自建 PagedFakeClient）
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


def _new_task(db):
    from app.models import WeComSyncTask

    task = WeComSyncTask(task_type="customer", trigger_type="manual", status="running",
                         creator="qa", updater="qa")
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _entry(uid, euid, name="客户", unionid=None, add_way=1, createtime=1700000000, state="0"):
    """构造 batch/get_by_user 响应条目。"""
    return {
        "external_contact": {
            "external_userid": euid, "name": name, "unionid": unionid,
            "gender": 1, "type": 1, "corp_name": None, "corp_full_name": None,
        },
        "follow_info": {
            "userid": uid, "tags": [], "add_way": add_way,
            "createtime": createtime, "state": state,
            "remark": None, "oper_userid": "qa_op",
        },
    }


class PagedFakeClient:
    """真实 cursor 语义的假客户端：list/batch 均按页大小切片翻页，记录调用序列。

    cursor 编码为字符串化的偏移量；list 按成员客户列表切片，
    batch 按本批成员全部跟进条目扁平列表切片。
    """

    def __init__(self, whitelist, relations, contact_map,
                 list_page_size=100, batch_page_size=100):
        self.whitelist = list(whitelist)
        self.relations = relations
        self.contact_map = contact_map
        self.list_page_size = list_page_size
        self.batch_page_size = batch_page_size
        self.list_calls = []   # (userid, cursor)
        self.batch_calls = []  # (tuple(members), cursor)

    async def get_follow_user_list(self):
        return [{"userid": u} for u in self.whitelist]

    async def list_contacts(self, userid, cursor=""):
        self.list_calls.append((userid, cursor))
        all_euids = self.relations.get(userid, [])
        start = int(cursor) if cursor else 0
        page = all_euids[start:start + self.list_page_size]
        nxt = start + self.list_page_size
        return {"external_userid": page,
                "next_cursor": str(nxt) if nxt < len(all_euids) else ""}

    async def batch_get_by_user(self, userid_list, cursor=""):
        self.batch_calls.append((tuple(userid_list), cursor))
        entries = [self.contact_map[(u, e)]
                   for u in userid_list for e in self.relations.get(u, [])
                   if (u, e) in self.contact_map]
        start = int(cursor) if cursor else 0
        page = entries[start:start + self.batch_page_size]
        nxt = start + self.batch_page_size
        return {"external_contact_list": page,
                "next_cursor": str(nxt) if nxt < len(entries) else ""}


def _customers(db):
    from sqlalchemy import select

    from app.models import WeComCustomer

    return {c.external_userid: c for c in db.execute(select(WeComCustomer)).scalars()}


def _follows(db):
    from sqlalchemy import select

    from app.models import WeComCustomerFollow

    return db.execute(select(WeComCustomerFollow)).scalars().all()


# ===========================================================================
# UNIT-A：同步引擎 cursor 多页翻页（150 客户：list 100+50，batch 100+50）
# ===========================================================================
def unit_cursor_pagination():
    from app.sync.customers import run_customers_sync

    db = _unit_session()
    n = 150
    euids = [f"wxPg{i:03d}" for i in range(n)]
    relations = {"many": euids}
    contact_map = {}
    for i, e in enumerate(euids):
        contact_map[("many", e)] = _entry("many", e, name=f"翻页客户{i}",
                                          unionid=f"oPgUnion{i:03d}X",
                                          add_way=1 + i % 6, createtime=1700000000 + i)
    client = PagedFakeClient(["many"], relations, contact_map)
    task = _new_task(db)
    status = run_async(run_customers_sync(db, client, task.id))
    assert status == "success", f"任务状态异常: {status}"

    # ① 翻页拉全：150 客户全部入库
    cs = _customers(db)
    assert len(cs) == n, f"翻页丢数据：客户应 {n}，实 {len(cs)}"
    assert len(_follows(db)) == n, "翻页丢跟进关系"
    # ② cursor 链正确：list 首页空 cursor → 第二页 offset=100
    assert [c for _, c in client.list_calls] == ["", "100"], \
        f"list cursor 链异常: {[c for _, c in client.list_calls]}"
    # ③ batch 详情翻页：同样 100+50 两页
    assert [c for _, c in client.batch_calls] == ["", "100"], \
        f"batch cursor 链异常: {[c for _, c in client.batch_calls]}"
    # ④ unionid 全量加密落库（抽验首尾）
    from app.crypto import decrypt_sensitive

    for e in ("wxPg000", "wxPg149"):
        assert cs[e].unionid_enc and decrypt_sensitive(cs[e].unionid_enc) == \
            f"oPgUnion{int(e[4:]):03d}X", f"{e} unionid 解密失败"


# ===========================================================================
# UNIT-B：同步引擎 150 白名单成员分批（batch 拆 100+50，并集=全集）
# ===========================================================================
def unit_member_batching():
    from app.sync.customers import run_customers_sync

    db = _unit_session()
    n = 150
    members = [f"mb{i:03d}" for i in range(n)]
    relations, contact_map = {}, {}
    for i, m in enumerate(members):
        euid = f"wxBm{i:03d}"
        relations[m] = [euid]
        contact_map[(m, euid)] = _entry(m, euid, name=f"分批客户{i}",
                                        unionid=f"oBmUnion{i:03d}X", add_way=2)
    client = PagedFakeClient(members, relations, contact_map)
    task = _new_task(db)
    status = run_async(run_customers_sync(db, client, task.id))
    assert status == "success", f"任务状态异常: {status}"

    # ① batch 拆批：2 次调用，每批 ≤100 成员
    sizes = [len(m) for m, _ in client.batch_calls]
    assert sizes == [100, 50], f"分批异常: {sizes}"
    assert all(m for m, _ in client.batch_calls), "出现空批"
    # ② 两批并集 = 全部白名单，且无重复
    union = [m for m, _ in client.batch_calls for m in m]
    assert sorted(union) == sorted(members), "分批并集不等于白名单全集"
    assert len(union) == n, "分批出现成员重复"
    # ③ 150 客户全部入库（占位成员自动建，member_id 可解析）
    cs = _customers(db)
    assert len(cs) == n, f"客户应 {n}: {len(cs)}"
    fs = _follows(db)
    assert len(fs) == n and all(f.member_id is not None for f in fs), "占位成员解析失败"


# ===========================================================================
# UNIT-C：重绑定三幕 + 客户跨成员转移（快照解除/软失效/复活边界）
# ===========================================================================
def unit_rebind_and_transfer():
    from app.models import WeComCustomer
    from app.sync.customers import run_customers_sync

    db = _unit_session()
    a, b = "act_a", "act_b"
    ex, ey = "wx_act_x", "wx_act_y"
    entries = {
        (a, ex): _entry(a, ex, name="客户X", unionid="oActXUnion001", add_way=1),
        (b, ey): _entry(b, ey, name="客户Y", unionid=None, add_way=2),
        (b, ex): _entry(b, ex, name="客户X", unionid="oActXUnion001", add_way=1,
                        createtime=1700009999),
        (a, ey): _entry(a, ey, name="客户Y", unionid=None, add_way=2,
                        createtime=1700009999),
    }

    def run(relations):
        client = PagedFakeClient([a, b], relations, entries)
        t = _new_task(db)
        st = run_async(run_customers_sync(db, client, t.id))
        db.expire_all()
        return st

    # 幕一：a 跟进 X，b 跟进 Y —— 双双有效
    assert run({a: [ex], b: [ey]}) == "success"
    assert _customers(db)[ex].status == 1 and _customers(db)[ey].status == 1

    # 幕二：a 解除 X —— X 关系 status=0，单跟客户软失效 status=0；Y 不受影响
    assert run({a: [], b: [ey]}) == "success"
    db.expire_all()
    x = db.get(WeComCustomer, _customers(db)[ex].id)
    f_ax = [f for f in _follows(db) if f.wecom_userid == a and f.external_userid == ex]
    assert f_ax and f_ax[0].status == 0, "解除的跟进关系应 status=0（保留历史）"
    assert x.status == 0, "全部关系解除的客户应软失效 status=0"
    assert _customers(db)[ey].status == 1, "无关客户不应被误伤"

    # 幕三：b 重新加上 X —— 新关系行 status=1，客户复活 status=1（旧 a 行保留 0）
    assert run({a: [], b: [ex, ey]}) == "success"
    db.expire_all()
    x = db.get(WeComCustomer, _customers(db)[ex].id)
    f_bx = [f for f in _follows(db) if f.wecom_userid == b and f.external_userid == ex]
    f_ax = [f for f in _follows(db) if f.wecom_userid == a and f.external_userid == ex]
    assert f_bx and f_bx[0].status == 1, "重绑定应产生 status=1 的新关系"
    assert f_ax and f_ax[0].status == 0, "历史解除关系不应被抹除"
    assert x.status == 1, "重绑定后客户应复活 status=1"

    # 幕四：客户 Y 从 b 转移到 a —— Y 始终存在有效关系，软失效不应误伤
    assert run({a: [ey], b: [ex]}) == "success"
    db.expire_all()
    y = db.get(WeComCustomer, _customers(db)[ey].id)
    f_ay = [f for f in _follows(db) if f.wecom_userid == a and f.external_userid == ey]
    f_by = [f for f in _follows(db) if f.wecom_userid == b and f.external_userid == ey]
    assert f_ay and f_ay[0].status == 1 and f_by and f_by[0].status == 0, \
        "转移应表现为旧关系解除 + 新关系生效"
    assert y.status == 1, "转移中的客户（始终有有效关系）不应软失效"
    # 转移前后客户主表行数不变（external_userid 唯一）
    assert len(_customers(db)) == 2, "客户主表出现重复行"


# ===========================================================================
# UNIT-D：mask_unionid 边界
# ===========================================================================
def unit_mask_unionid():
    from app.schemas import mask_unionid

    assert mask_unionid(None) is None and mask_unionid("") is None
    assert mask_unionid("oQ4Sh") == "****", "<8 位应整体遮蔽"
    assert mask_unionid("oQ4Shor") == "****"
    assert mask_unionid("12345678") == "un****5678", "恰 8 位边界"
    assert mask_unionid(U_SHARED) == "un****on01"
    assert U_SHARED[:6] not in mask_unionid(U_SHARED), "脱敏不应保留前缀明文"


# ===========================================================================
# E2E：服务子进程（独立库 + 空闲端口 + 可见域缓存禁用）
# ===========================================================================
def start_server():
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
        "SCRM_SCOPE_CACHE_TTL_SECONDS": "0",
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "w4_indep_server.log"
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


def _q(sql, params=()):
    """只读 helper：MySQL 模式走注入 DSN，sqlite 模式走 TEST_DB 文件。"""
    from tests._qa_db_hook import qa_query
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("mysql"):
        db_url = f"sqlite:///{TEST_DB.as_posix()}"
    return qa_query(sql, params, db_url=db_url)


def seed_all():
    """直插组织 + 客户数据（模拟一次成功客户同步的落库结果，不触外网）。"""
    from app.crypto import blind_index, encrypt_sensitive

    now = "2026-11-21 10:00:00"
    from tests._qa_db_hook import qa_execute
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("mysql"):
        db_url = f"sqlite:///{TEST_DB.as_posix()}"

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=db_url)

    for wecom_id, name, parent, order, is_store in SEED_DEPTS:
        _ex(
            "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,order_no,"
            "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,?,?,?,1,?,'qa',?,'qa',?,0)",
            (wecom_id, name, parent, wecom_id, order, is_store, name, now, now, now))
    for userid, name, dept_list in SEED_MEMBERS:
        _ex(
            "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,is_leader,"
            "status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,NULL,?,NULL,0,1,?,'qa',?,'qa',?,0)",
            (userid, name, dept_list[0], now, now, now))
        for dep in dept_list:
            _ex(
                "INSERT INTO wecom_member_dept (member_id,department_id) VALUES "
                "((SELECT id FROM wecom_member WHERE wecom_userid=?), ?)", (userid, dep))
    # 客户主表（unionid 加密 + 盲索引落库；q1/q2 故意共用同一明文 unionid）
    for euid, name, gender, unionid, corp, add_way, tags_json in SEED_CUSTOMERS:
        enc = encrypt_sensitive(unionid) if unionid else None
        blind = blind_index(unionid) if unionid else None
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,type,gender,unionid_enc,unionid_blind,"
            "corp_name,corp_full_name,add_way,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,?,?,?,?,?,?,1,?,'qa',?,'qa',?,0)",
            (euid, name, gender, enc, blind, corp, corp, add_way, now, now, now))
    # 跟进关系
    for euid, wecom_userid, state, add_way, days_ago in SEED_FOLLOWS:
        add_time = datetime(2026, 11, 20 - days_ago, 10, 0, 0)
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,wecom_userid,"
            "follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,"
            "(SELECT id FROM wecom_member WHERE wecom_userid=?),?,?,?,?,NULL,'qa_op','[]',1,?,"
            "'qa',?,'qa',?,0)",
            (euid, euid, wecom_userid, wecom_userid, state, add_way,
             add_time.strftime("%Y-%m-%d %H:%M:%S"), now, now, now))
    # 客户级标签聚合
    import json as _json

    for euid, _, _, _, _, _, tags_json in SEED_CUSTOMERS:
        for tag_id in _json.loads(tags_json):
            _ex(
                "INSERT INTO wecom_customer_tag (customer_id,tag_id,sync_time) VALUES "
                "((SELECT id FROM wecom_customer WHERE external_userid=?), ?, ?)", (euid, tag_id, now))


def perf_seed():
    """独立压测数据：1 万客户 + 1 万跟进（明 4000 / 华 3000 / 总 3000 分布）。"""
    from app.crypto import blind_index, encrypt_sensitive

    now = "2026-11-21 11:00:00"
    from tests._qa_db_hook import qa_executemany
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("mysql"):
        db_url = f"sqlite:///{TEST_DB.as_posix()}"
    rows_cust = []
    rows_follow = []
    owners = (["qa_ming"] * 4000) + (["qa_hua"] * 3000) + (["qa_zong"] * 3000)
    for i in range(10000):
        euid = f"wmQAPerf{i:06d}"
        unionid = f"oQAPerfUnion{i:06d}X"
        if i % 997 == 0:
            PERF_PLAINTEXT_SAMPLES.append(unionid)
        rows_cust.append((
            euid, f"独立压测客户{i}", 1, encrypt_sensitive(unionid), blind_index(unionid),
            "压测企业", "压测企业股份有限公司", 1 + (i % 6), now, now, now))
        add_time = datetime(2026, 11, 1 + (i % 20), 8, 0, 0).strftime("%Y-%m-%d %H:%M:%S")
        rows_follow.append((euid, euid, owners[i], owners[i], add_time, now, now, now))
    qa_executemany(
        "INSERT INTO wecom_customer (external_userid,name,type,gender,unionid_enc,unionid_blind,"
        "corp_name,corp_full_name,add_way,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES (?,?,1,?,?,?,?,?,?,1,?,'qa',?,'qa',?,0)", rows_cust, db_url=db_url)
    qa_executemany(
        "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,wecom_userid,"
        "follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,status,sync_time,"
        "creator,create_time,updater,update_time,deleted)"
        " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,"
        "(SELECT id FROM wecom_member WHERE wecom_userid=?),?,'0',1,?,NULL,'qa_op','[]',1,?,"
        "'qa',?,'qa',?,0)", rows_follow, db_url=db_url)


# ---------------------------------------------------------------------------
# E2E-1：行级矩阵补集（NONE 档 + SELF 复验）
# ---------------------------------------------------------------------------
def e2e_scope_matrix(base, toks):
    # NONE 档：无绑定 ops_specialist → 列表空集（非报错）、详情 404
    r = call("GET", f"{CUST_BASE}?page=1&page_size=50", base, token=toks["none1"])
    assert r.status_code == 200 and r.json()["total"] == 0 and r.json()["items"] == [], \
        f"NONE 档应空集: {r.status_code} {r.text[:120]}"
    r = call("GET", f"{CUST_BASE}/wmQAq1", base, token=toks["none1"])
    assert r.status_code == 404, f"NONE 档详情应 404: {r.status_code}"

    # SELF 档（qa_ming）：q1/q3/q5
    r = call("GET", f"{CUST_BASE}?page=1&page_size=50", base, token=toks["self_ming"])
    assert r.status_code == 200
    assert {it["external_userid"] for it in r.json()["items"]} == {"wmQAq1", "wmQAq3", "wmQAq5"}, \
        f"SELF 档可见集异常: {r.json()['total']}"
    # q5 双跟进 → SELF 视角跟进明细裁剪为仅 qa_ming
    r = call("GET", f"{CUST_BASE}/wmQAq5", base, token=toks["self_ming"])
    assert {f["wecom_userid"] for f in r.json()["follows"]} == {"qa_ming"}, "SELF 跟进明细应裁剪"
    r = call("GET", f"{CUST_BASE}/wmQAq5/follows", base, token=toks["self_ming"])
    assert {f["wecom_userid"] for f in r.json()["items"]} == {"qa_ming"}, "follows 端点应同样裁剪"

    # SUB 档（dept_scope=2 门店甲子树）：同 qa_ming 可见集
    r = call("GET", f"{CUST_BASE}?page=1&page_size=50", base, token=toks["sub_store"])
    assert {it["external_userid"] for it in r.json()["items"]} == {"wmQAq1", "wmQAq3", "wmQAq5"}, \
        "SUB 档可见集异常"

    # admin 全量 + 门店上溯
    r = call("GET", f"{CUST_BASE}?page=1&page_size=50", base, token=toks["admin"])
    assert r.json()["total"] == 5, f"admin 应见 5: {r.json()['total']}"
    q1 = [it for it in r.json()["items"] if it["external_userid"] == "wmQAq1"][0]
    assert "蓉城旗舰店" in q1["store_names"], f"门店上溯错误: {q1['store_names']}"


# ---------------------------------------------------------------------------
# E2E-2：store_dept_id 水平越权 + 不存在门店
# ---------------------------------------------------------------------------
def e2e_store_scope(base, toks):
    # SELF（门店甲子树成员）拿门店乙 id 筛选 → 空集（不可越权看到乙店客户）
    r = call("GET", f"{CUST_BASE}?store_dept_id=4", base, token=toks["self_ming"])
    assert r.status_code == 200 and r.json()["total"] == 0, \
        f"水平越权应空集: {r.json()['total']}"
    # SUB 档同样（dept_scope 限门店甲）
    r = call("GET", f"{CUST_BASE}?store_dept_id=4", base, token=toks["sub_store"])
    assert r.status_code == 200 and r.json()["total"] == 0, "SUB 档跨门店应空集"
    # admin 用不存在的门店 id → 空集而非报错
    r = call("GET", f"{CUST_BASE}?store_dept_id=999", base, token=toks["admin"])
    assert r.status_code == 200 and r.json()["total"] == 0, "不存在门店应空集"
    # admin 用门店乙 id（local 4）→ 仅 q2（qa_hua 属二店一组）
    r = call("GET", f"{CUST_BASE}?store_dept_id=4", base, token=toks["admin"])
    assert {it["external_userid"] for it in r.json()["items"]} == {"wmQAq2"}, \
        "门店乙筛选应仅含 q2"


# ---------------------------------------------------------------------------
# E2E-3：404 防探测逐字节一致（不可见 vs 不存在）
# ---------------------------------------------------------------------------
def e2e_404_identical(base, toks):
    # self_ming（甲店）请求乙店客户 q2（存在但不可见）与不存在客户：
    # 防探测口径（W3 已确立）：状态码一致 + 响应体除回显的路径参数外逐字节一致
    # （回显的 external_userid 为客户端自传值，不构成存在性泄露）
    r_inv = call("GET", f"{CUST_BASE}/wmQAq2", base, token=toks["self_ming"])
    r_nil = call("GET", f"{CUST_BASE}/wmNoSuchZz", base, token=toks["self_ming"])
    assert r_inv.status_code == 404 and r_nil.status_code == 404
    assert r_inv.text == r_nil.text.replace("wmNoSuchZz", "wmQAq2"), \
        f"详情 404 响应可区分（泄露存在性）: {r_inv.text} vs {r_nil.text}"
    assert r_inv.headers.get("content-type") == r_nil.headers.get("content-type")
    # follows 端点同样
    f_inv = call("GET", f"{CUST_BASE}/wmQAq2/follows", base, token=toks["self_ming"])
    f_nil = call("GET", f"{CUST_BASE}/wmNoSuchZz/follows", base, token=toks["self_ming"])
    assert f_inv.status_code == f_nil.status_code == 404
    assert f_inv.text == f_nil.text.replace("wmNoSuchZz", "wmQAq2"), \
        f"follows 404 响应可区分: {f_inv.text} vs {f_nil.text}"
    # reveal 端点：无 viewSensitive 权限者（none1）对不可见/不存在客户
    # 统一 403（W2 确立「403 优先于业务校验」，不泄露资源存在性）
    g_inv = call("POST", f"{CUST_BASE}/wmQAq1/reveal-unionid", base, token=toks["none1"], json={})
    g_nil = call("POST", f"{CUST_BASE}/wmNoSuchZz/reveal-unionid", base, token=toks["none1"], json={})
    assert g_inv.status_code == g_nil.status_code == 403, \
        f"无权限者 reveal 应统一 403: {g_inv.status_code}/{g_nil.status_code}"
    assert g_inv.content == g_nil.content, "无权限者 reveal 403 响应可区分"
    # admin（有权限）对不存在客户 → 404（固定文案）
    g_nil2 = call("POST", f"{CUST_BASE}/wmNoSuchZz/reveal-unionid", base, token=toks["admin"], json={})
    assert g_nil2.status_code == 404


# ---------------------------------------------------------------------------
# E2E-4：reveal-unionid 补集（400 分支 + 审计明细 + 短 unionid + 404）
# ---------------------------------------------------------------------------
def e2e_reveal(base, toks):
    # 短 unionid 客户列表脱敏整体 ****
    r = call("GET", f"{CUST_BASE}?keyword=客户丁", base, token=toks["admin"])
    q4 = r.json()["items"][0]
    assert q4["unionid_masked"] == "****", f"短 unionid 脱敏异常: {q4['unionid_masked']}"

    # 无 unionid 客户（q3）reveal → 400；审计仍应落库（尝试动作可追溯）
    before = _q("SELECT COUNT(*) FROM system_auth_log WHERE action='sensitive_view'")[0][0]
    r = call("POST", f"{CUST_BASE}/wmQAq3/reveal-unionid", base, token=toks["admin"], json={})
    assert r.status_code == 400 and "无 unionid" in r.json()["detail"], \
        f"无 unionid 客户 reveal 应 400: {r.status_code} {r.text[:120]}"
    after = _q("SELECT COUNT(*) FROM system_auth_log WHERE action='sensitive_view'")[0][0]
    assert after == before + 1, f"400 分支审计未落库: {before} -> {after}"

    # admin 正常 reveal（q1 共享 unionid / q4 短 unionid）
    r = call("POST", f"{CUST_BASE}/wmQAq1/reveal-unionid", base, token=toks["admin"], json={})
    assert r.status_code == 200 and r.json()["unionid"] == U_SHARED, \
        f"admin reveal q1 失败: {r.text[:120]}"
    r = call("POST", f"{CUST_BASE}/wmQAq4/reveal-unionid", base, token=toks["admin"], json={})
    assert r.status_code == 200 and r.json()["unionid"] == U_SHORT

    # 审计明细核验：人/动作/remark 含 external_userid 且不含明文
    rows = _q("SELECT username, action, status, remark FROM system_auth_log "
              "WHERE action='sensitive_view' ORDER BY id")
    assert rows, "缺少 sensitive_view 审计"
    assert all(r_[0] == "admin" and r_[2] == 1 for r_ in rows), f"审计人/状态异常: {rows}"
    for r_ in rows:
        assert "external_userid=" in (r_[3] or ""), f"审计 remark 缺对象: {r_[3]}"
        for p in ALL_PLAINTEXT_UNIONIDS:
            assert p not in (r_[3] or ""), "审计 remark 泄露 unionid 明文"
    assert any("wmQAq3" in r_[3] for r_ in rows), "400 分支审计缺对象记录"

    # 不存在客户 reveal → 404
    r = call("POST", f"{CUST_BASE}/wmNoSuchZz/reveal-unionid", base, token=toks["admin"], json={})
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# E2E-5：同 unionid 双客户（盲索引相等 / 密文不同 / 文件级零明文）
# ---------------------------------------------------------------------------
def e2e_shared_unionid(base, toks):
    # 库内直查：q1/q2 同一明文 unionid → 盲索引相等、密文不同、密文不含明文
    rows = _q("SELECT external_userid, unionid_enc, unionid_blind FROM wecom_customer "
              "WHERE external_userid IN ('wmQAq1','wmQAq2') ORDER BY external_userid")
    assert len(rows) == 2
    q1, q2 = rows
    assert q1[2] is not None and q1[2] == q2[2], "同 unionid 盲索引应相等（等值查询基础）"
    assert q1[1] and q2[1] and q1[1] != q2[1], "同明文两次加密密文应不同（独立 DEK/nonce）"
    for enc in (q1[1], q2[1]):
        assert U_SHARED not in enc, "密文含明文"

    # 接口层：两行脱敏一致；reveal 其一返回明文
    r = call("GET", f"{CUST_BASE}?keyword=客户甲", base, token=toks["admin"])
    assert r.json()["items"][0]["unionid_masked"] == "un****on01"
    r = call("GET", f"{CUST_BASE}?keyword=客户乙", base, token=toks["admin"])
    assert r.json()["items"][0]["unionid_masked"] == "un****on01"
    r = call("POST", f"{CUST_BASE}/wmQAq2/reveal-unionid", base, token=toks["admin"], json={})
    assert r.status_code == 200 and r.json()["unionid"] == U_SHARED

    # DB 文件字节级零明文（最强证明：SQLite 页内无任何 unionid 明文残留）
    # MySQL 模式无文件，等价改用 SQL 密文/盲索引一致性检查
    if TEST_DB.exists():
        db_bytes = TEST_DB.read_bytes()
        for p in ALL_PLAINTEXT_UNIONIDS:
            assert p.encode() not in db_bytes, f"DB 文件含 unionid 明文: {p[:8]}***"
    else:
        # 密文与盲索引必须同空或同非空（有 unionid 的客户两者齐备）
        bad = _q("SELECT COUNT(*) FROM wecom_customer WHERE "
                 "(unionid_enc IS NULL) <> (unionid_blind IS NULL)")[0][0]
        assert bad == 0, f"存在密文/盲索引不一致的行: {bad}"


# ---------------------------------------------------------------------------
# E2E-6：422 客户筛选参数校验无回显
# ---------------------------------------------------------------------------
def e2e_422_sanitized(base, toks):
    long_kw = "K" * 65
    cases = [
        ("page=0", {"page": "0"}),
        ("page_size=101", {"page_size": "101"}),
        ("add_way=abc", {"add_way": "abc"}),
        ("status=5", {"status": "5"}),
        ("add_time_start=非法日期", {"add_time_start": "2026-02-30"}),
        ("keyword 超长", {"keyword": long_kw}),
    ]
    for name, params in cases:
        r = call("GET", CUST_BASE, base, token=toks["admin"], params=params)
        assert r.status_code == 422, f"{name} 应 422: {r.status_code} {r.text[:120]}"
        for err in r.json()["detail"]:
            assert set(err.keys()) <= {"type", "loc", "msg"}, f"{name} 错误项含回显键: {err.keys()}"
        assert long_kw not in r.text, "超长 keyword 被原样回显"


# ---------------------------------------------------------------------------
# E2E-7：性能复测（独立 1 万数据：admin 列表 / 组合筛选 / SUB 档行级过滤）
# ---------------------------------------------------------------------------
def e2e_perf(base, toks, perf):
    perf_seed()
    # 预热（建执行计划 / 文件系统缓存），正式计时取第二次
    call("GET", f"{CUST_BASE}?page=1&page_size=20", base, token=toks["admin"])

    t0 = time.perf_counter()
    r = call("GET", f"{CUST_BASE}?page=1&page_size=20", base, token=toks["admin"])
    perf["list"] = time.perf_counter() - t0
    assert r.status_code == 200 and r.json()["total"] == 10005, \
        f"admin 列表 total 异常: {r.json()['total']}"
    assert perf["list"] < 2.0, f"admin 列表超时: {perf['list']:.3f}s"

    t0 = time.perf_counter()
    r = call("GET", f"{CUST_BASE}?page=1&page_size=20&keyword=独立压测&add_way=1"
                    "&add_time_start=2026-11-01&add_time_end=2026-11-30",
             base, token=toks["admin"])
    perf["filter"] = time.perf_counter() - t0
    assert r.status_code == 200 and 0 < r.json()["total"] < 10005
    assert perf["filter"] < 2.0, f"组合筛选超时: {perf['filter']:.3f}s"

    # SUB 档行级过滤（门店甲子树 → qa_ming 名下 4000 压测 + 3 种子客户）
    call("GET", f"{CUST_BASE}?page=1&page_size=20", base, token=toks["sub_store"])
    t0 = time.perf_counter()
    r = call("GET", f"{CUST_BASE}?page=1&page_size=20", base, token=toks["sub_store"])
    perf["sub"] = time.perf_counter() - t0
    assert r.status_code == 200 and r.json()["total"] == 4003, \
        f"SUB 档行级可见数异常: {r.json()['total']}"
    assert perf["sub"] < 2.0, f"SUB 档行级过滤超时: {perf['sub']:.3f}s"
    return perf


# ---------------------------------------------------------------------------
# FE + SEC
# ---------------------------------------------------------------------------
def run_frontend_checks(base):
    html = call("GET", "/static/index.html", base).text
    for key in ('id="page-cust"', 'id="tb-cust"', 'id="m-custdetail"', 'id="cust-detail-body"',
                'id="cust-kw"', 'data-mod="cust"'):
        assert key in html, f"管理壳缺少客户页元素: {key}"
    js = call("GET", "/static/js/admin.js", base).text
    for key in ('wecom:customer:viewSensitive', 'loadCustomers', 'reveal-unionid'):
        assert key in js, f"admin.js 缺少客户页逻辑: {key}"


def run_sec_checks(log_path):
    # ① 响应面：unionid 明文只允许出现在 reveal 成功响应中
    for body, is_reveal in resp_bodies:
        if is_reveal:
            continue
        for p in ALL_PLAINTEXT_UNIONIDS + PERF_PLAINTEXT_SAMPLES:
            assert p not in body, f"响应泄露 unionid 明文: {p[:8]}***"
    # ② 日志面
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    for p in ALL_PLAINTEXT_UNIONIDS + PERF_PLAINTEXT_SAMPLES:
        assert p not in log_text, f"服务日志泄露 unionid 明文: {p[:8]}***"
    # ③ DB 文件面（压测数据全量加密复核 + 全表扫描；MySQL 模式无文件，改为 SQL 扫描）
    if TEST_DB.exists():
        db_bytes = TEST_DB.read_bytes()
        for p in ALL_PLAINTEXT_UNIONIDS + PERF_PLAINTEXT_SAMPLES:
            assert p.encode() not in db_bytes, f"DB 文件含 unionid 明文: {p[:8]}***"
    n_plain = _q("SELECT COUNT(*) FROM wecom_customer WHERE unionid_enc IS NULL "
                 "AND unionid_blind IS NOT NULL")[0][0]
    assert n_plain == 0, "存在盲索引非空但密文为空的脏数据"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    if TEST_DB.exists():
        TEST_DB.unlink()

    # 确保父进程 DATABASE_URL 已设置（供抽象层直查断言；MySQL 模式下 hook 已注入）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    print("独立 QA（W4 客户同步 + 列表/详情）开始 | 独立测试库:", TEST_DB)

    print("\n== UNIT 独立单测（内存库 + 自建 cursor 语义 Fake 客户端）==")
    for name, fn in [
        ("U1 引擎 cursor 多页翻页（list/batch 双通道 100+50 拉全 150 客户）", unit_cursor_pagination),
        ("U2 引擎 150 白名单成员分批（100+50 并集=全集）", unit_member_batching),
        ("U3 重绑定三幕 + 客户跨成员转移（解除/软失效/复活/不误伤）", unit_rebind_and_transfer),
        ("U4 mask_unionid 边界（None/短/恰8位/常规）", unit_mask_unionid),
    ]:
        try:
            fn()
            record("PASS", name)
        except AssertionError as exc:
            record("FAIL", name, str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

    proc, base, log_path = start_server()
    perf = {"list": 0.0, "filter": 0.0, "sub": 0.0}
    try:
        print(f"\n== E2E 独立端到端（服务 {base}，独立测试库）==")
        # ---- 数据与账号准备 ----
        seed_all()
        admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]
        accounts = [
            ("self_ming", PWD_SELF, {"role": "ops_specialist", "wecom_userid": "qa_ming"}),
            ("sub_store", PWD_SUB, {"role": "ops_manager", "dept_scope": 20}),
            ("none1", PWD_NONE, {"role": "ops_specialist"}),
        ]
        toks = {"admin": admin_token}
        for username, password, extra in accounts:
            r = call("POST", f"{USERS_BASE}", base, token=admin_token,
                     json={"username": username, "password": password, **extra})
            assert r.status_code == 200, f"创建 {username} 失败: {r.status_code} {r.text[:150]}"
            r = login(base, username, password)
            assert r.status_code == 200, f"{username} 登录失败: {r.text[:120]}"
            toks[username] = r.json()["token"]

        for name, fn in [
            ("E1 行级矩阵补集：NONE 档空集/404 + SELF 裁剪 + SUB 复验 + admin 全量", e2e_scope_matrix),
            ("E2 store_dept_id 水平越权（他门店/不存在门店 → 空集）", e2e_store_scope),
            ("E3 404 防探测：详情/follows/reveal 三端点不可见与不存在不可区分", e2e_404_identical),
            ("E4 reveal 补集：无 unionid 400+审计/审计 remark 核验/短 unionid/404", e2e_reveal),
            ("E5 同 unionid 双客户：盲索引相等/密文不同/DB 文件零明文", e2e_shared_unionid),
            ("E6 422 客户筛选参数无回显（6 类非法参数）", e2e_422_sanitized),
        ]:
            try:
                fn(base, toks)
                record("PASS", name)
            except AssertionError as exc:
                record("FAIL", name, str(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

        # ---- 性能（独立 1 万数据）----
        print("\n== PERF 性能复测 ==")
        perf = {"list": 0.0, "filter": 0.0, "sub": 0.0}
        try:
            e2e_perf(base, toks, perf)
            record("PASS", f"性能：1万客户 admin列表 {perf['list']:.3f}s / 组合筛选 "
                   f"{perf['filter']:.3f}s / SUB行级 {perf['sub']:.3f}s（均≤2s）")
        except AssertionError as exc:
            record("FAIL", f"性能：1万客户 admin列表 {perf['list']:.3f}s / 组合筛选 "
                   f"{perf['filter']:.3f}s / SUB行级 {perf['sub']:.3f}s（均≤2s）", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "性能复测", f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== FE 前端（客户列表/详情）==")
        try:
            run_frontend_checks(base)
            record("PASS", "客户页：筛选栏/表格/详情弹窗/viewSensitive 权限点")
        except AssertionError as exc:
            record("FAIL", "客户页：筛选栏/表格/详情弹窗/viewSensitive 权限点", str(exc))

        print("\n== SEC 安全验证（响应/日志/DB 文件三面明文扫描）==")
        try:
            run_sec_checks(log_path)
            record("PASS", "响应/日志/DB 文件均无 unionid 明文（reveal 响应除外）")
        except AssertionError as exc:
            record("FAIL", "响应/日志/DB 文件均无 unionid 明文（reveal 响应除外）", str(exc))
    finally:
        stop_server(proc)

    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    lines = ["", "=" * 72, f"独立 QA（W4）测试报告 | 通过 {n_pass} | 失败 {n_fail}", "=" * 72]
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
