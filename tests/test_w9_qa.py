# -*- coding: utf-8 -*-
"""W9 独立 QA 终验：客户分配/转移 + 获客自动化（QA: Edward，M5 收官）。

与工程师套件（tests/test_w9_transfers.py）互补的独立验证角度：

  N1  权限矩阵：wecom_member 五端点+活码 403 / viewer 执行 403 /
      ops_specialist 群转移 403 / store_leader 执行+活码 403
  N2  待分配池：本地口径核算（3 客户+2 群）+ SUB/SELF 行级为空
  N3  获客活码 CRUD：mock 企微参数断言（type=2 全量/type=1 截取/
      auto_add_tag/state/remark）+ 未入库成员提示不拦截 + 软删回显 + 重复删 400
  N4  混合逐项 errcode（0/81051/本地拦截）→ 200 部分成功；
      本地三态转接**直接查库**：released / released+reactivated（81051 幂等按成功
      且接替人已解除行恢复）/ rewritten；失败项原关系不变；拦截项不出站不落记录
  N5  在职转接：错用端点 400 / 81054 本地前置拦截不出站 / 成功 released /
      批级整批 errcode（81013）→ 502 + 记录 failed
  N6  客户群转移：failed_chat_list 语义（不在列表=成功）+ 本地非群主/不存在拦截
      不出站 + owner 即时改写查库 + 全失败 502
  N7  执行分配行级双覆盖：只覆盖移交方 403 / 只覆盖接替方 403（不出站）
  N8  转移记录行级对角线：or_(from,to) ∈ 可见成员 —— from∉scope 但 to∈scope
      可见 / 双∈不可见记录 / SELF 与 DEPT 收敛
  N9  W4/W6 交叉抽测：转接后客户详情跟进人即时变化（释放行不再回显）+
      改写后客户对不可见方 404；群主改写后行级可见性即时翻转
  FE  前端页面/弹窗/JS 钩子关键元素
  SEC 服务日志无 secret/token 明文

运行：python tests/test_w9_qa.py（独立库 qa_w9qa.db + 空闲端口 + 本地 mock 企微，
不动 8300 与 data/scrm.db）
"""
import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w9qa.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w9qa_indep_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ["SCRM_SYNC_RETRY_BASE"] = "0.05"
os.environ["SCRM_SYNC_RETRY_MAX"] = "2"

import httpx  # noqa: E402

results = []

ADMIN_PASSWORD = "W9QAAdminPass_11"
SECRET_CONTACT = "QAW9QA_Contact_9mK2x"
SECRET_APP = "QAW9QA_App_4pR7v"
MOCK_TOKEN = "mock-w9qa-token"

PWD_SELF1 = "W9QASelf_456"
PWD_SUB1 = "W9QASub_012"
PWD_LEADER1 = "W9QALeader_678"
PWD_VIEWER1 = "W9QAViewer_789"
PWD_WMEM1 = "W9QAWmem_345"

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
TRANSFER_BASE = "/api/v1/wecom/transfers"
CW_BASE = "/api/v1/wecom/contact-ways"
CONFIG_BASE = "/api/v1/wecom/config"
CUSTOMERS_BASE = "/api/v1/wecom/customers"
GROUPS_BASE = "/api/v1/wecom/groups"

CORP_ID = "wwW9QACorp00001"

E1, E2, E3, E4, E5, E6 = ("wmW9QA1", "wmW9QA2", "wmW9QA3", "wmW9QA4", "wmW9QA5", "wmW9QA6")
G1, G2, G3 = "wrW9QA1", "wrW9QA2", "wrW9QA3"

# 部门：local id 与企微 id 同值；parent_id 须传**本地**父 id（101→2、111→4）
SEED_DEPTS = [
    (1, "总部", None, 1, 0),
    (10, "成都宝悦", 1, 2, 1),
    (101, "宝悦销售组", 2, 10, 0),
    (11, "成都宝创", 1, 4, 1),
    (111, "宝创销售组", 4, 11, 0),
]
# (userid, name, dept_local_ids, status)  member local id 按插入序 1..4
SEED_MEMBERS = [
    ("zhangsan", "张三", [2, 3], 1),
    ("lisi", "李四", [3], 1),
    ("wangwu", "王五", [5], 1),
    ("zhaoliu", "赵六离职", [1], 0),
]
SEED_CUSTOMERS = [
    (E1, "客户甲"), (E2, "客户乙"), (E3, "客户丙"),
    (E4, "客户丁"), (E5, "客户戊"), (E6, "客户己"),
]
# (wecom_userid, member_local_id, external_userid, status)
# zhaoliu 名下 E1/E2/E3（待分配池 3 客户）；lisi 已有 E1 有效行（released 态靶子）、
# E2 已解除行（reactivated 态靶子）；E4/E6 双联系人（在职转接 released/批失败靶子）
SEED_FOLLOWS = [
    ("zhaoliu", 4, E1, 1),
    ("zhaoliu", 4, E2, 1),
    ("zhaoliu", 4, E3, 1),
    ("lisi", 2, E1, 1),
    ("lisi", 2, E2, 0),
    ("wangwu", 3, E5, 1),
    ("zhangsan", 1, E4, 1),
    ("lisi", 2, E4, 1),
    ("lisi", 2, E6, 1),
    ("zhangsan", 1, E6, 1),
]
SEED_GROUPS = [
    (G1, "QA群一", "zhaoliu", 5, 1),   # 离职群主 → 待转移
    (G2, "QA群二", "lisi", 8, 1),
    (G3, "QA群三", "zhaoliu", 6, 1),   # failed_chat_list 靶子
]


def record(status, name, msg=""):
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def _loc(exc):
    """从 traceback 提取裸断言位置（except 块中 assert 帧仍在 __traceback__ 链上）。"""
    import traceback
    for fr in traceback.extract_tb(exc.__traceback__):
        if "test_w9_qa.py" in fr.filename and fr.line.startswith("assert"):
            return f"{Path(fr.filename).name}:{fr.lineno}"
    return "?"


def scenario(fn):
    def wrapper(*a, **kw):
        name = fn.__doc__.strip().split("\n")[0]
        try:
            fn(*a, **kw)
            record("PASS", name)
        except AssertionError as e:
            record("FAIL", name, f"{e}  [{_loc(e)}]")
        except Exception as e:  # noqa: BLE001
            record("FAIL", name, f"异常 {type(e).__name__}: {e}")
    return wrapper


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def call(method, path, base, token=None, **kw):
    headers = kw.pop("headers", {})
    if token:
        headers.setdefault("Authorization", f"Bearer {token}")
    return httpx.request(method, f"{base}{path}", timeout=kw.pop("timeout", 30),
                         headers=headers, **kw)


def login(base, username, password):
    return call("POST", f"{AUTH_BASE}/login", base,
                json={"username": username, "password": password})


# ===========================================================================
# mock 企微：gettoken + transfer（逐客户 errcode 可编程）+ groupchat/transfer
# （failed_chat_list 可编程）+ 活码四接口 + 调用计数
# ===========================================================================
class MockWeCom:
    def __init__(self):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.lock = threading.Lock()
        self.transfer_map = {}          # (handover, takeover) -> {ext: errcode}
        self.transfer_batch_err = None  # {"errcode": x, "errmsg": y} → 整批失败
        self.transfer_calls = []        # [(handover, takeover, [ext...], msg)]
        self.group_failed = set()
        self.group_calls = []           # [(chat_ids, new_owner)]
        self.cway_counter = 0
        self.cway_store = {}            # config_id -> config
        self.cway_updates = []
        self.cway_deleted = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send(self, payload):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if urlparse(self.path).path == "/cgi-bin/gettoken":
                    self._send({"errcode": 0, "errmsg": "ok", "access_token": MOCK_TOKEN})
                else:
                    self._send({"errcode": 404, "errmsg": "no such api"})

            def do_POST(self):
                parsed = urlparse(self.path)
                q = parse_qs(parsed.query)
                if q.get("access_token", [""])[0] != MOCK_TOKEN:
                    self._send({"errcode": 40014, "errmsg": "invalid access_token"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                p = parsed.path
                if p == "/cgi-bin/externalcontact/transfer":
                    with server.lock:
                        if server.transfer_batch_err is not None:
                            self._send(dict(server.transfer_batch_err))
                            return
                        server.transfer_calls.append((
                            body.get("handover_userid"), body.get("takeover_userid"),
                            list(body.get("external_userid") or []),
                            body.get("transfer_success_msg", "")))
                        per = server.transfer_map.get(
                            (body.get("handover_userid"), body.get("takeover_userid")), {})
                        items = [{"external_userid": e, "errcode": per.get(e, 81052)}
                                 for e in (body.get("external_userid") or [])]
                    self._send({"errcode": 0, "errmsg": "ok", "customer": items})
                elif p == "/cgi-bin/externalcontact/groupchat/transfer":
                    with server.lock:
                        chat_ids = list(body.get("chat_id_list") or [])
                        server.group_calls.append((chat_ids, body.get("new_owner")))
                        failed = [c for c in chat_ids if c in server.group_failed]
                    self._send({"errcode": 0, "errmsg": "ok", "failed_chat_list": failed})
                elif p == "/cgi-bin/externalcontact/add_contact_way":
                    with server.lock:
                        server.cway_counter += 1
                        config_id = f"cwqa_{server.cway_counter}"
                        config = dict(body.get("config") or {})
                        config["qr_code"] = f"https://qr.w9qa/{server.cway_counter}.png"
                        server.cway_store[config_id] = config
                    self._send({"errcode": 0, "errmsg": "ok",
                                "config_id": config_id, "qr_code": config["qr_code"]})
                elif p == "/cgi-bin/externalcontact/update_contact_way":
                    with server.lock:
                        cid = body.get("config_id")
                        if cid in server.cway_store:
                            server.cway_store[cid].update(body.get("config") or {})
                            server.cway_updates.append((cid, body.get("config") or {}))
                    self._send({"errcode": 0, "errmsg": "ok"})
                elif p == "/cgi-bin/externalcontact/del_contact_way":
                    with server.lock:
                        server.cway_deleted.append(body.get("config_id"))
                        server.cway_store.pop(body.get("config_id"), None)
                    self._send({"errcode": 0, "errmsg": "ok"})
                elif p == "/cgi-bin/externalcontact/get_contact_way":
                    with server.lock:
                        cfg = dict(server.cway_store.get(body.get("config_id"), {}))
                    self._send({"errcode": 0, "errmsg": "ok", "config": cfg})
                else:
                    self._send({"errcode": 404, "errmsg": "no such api"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def start_server(wecom_base):
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update({
        "SCRM_KEK": KEK_FILE.read_text(encoding="utf-8").strip(),
        "DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{TEST_DB.as_posix()}",
        "SCRM_ADMIN_PASSWORD": ADMIN_PASSWORD,
        "SCRM_SCOPE_CACHE_TTL_SECONDS": "0",
        "SCRM_SYNC_RETRY_BASE": "0.05",
        "SCRM_SYNC_RETRY_MAX": "2",
        "SCRM_WECOM_API_BASE": wecom_base,
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "w9qa_server.log"
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
                            stdout=log_file, stderr=subprocess.STDOUT)
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            if httpx.get(f"{base}/healthz", timeout=2).status_code == 200:
                return proc, base, log_path
        except httpx.HTTPError:
            time.sleep(0.3)
    proc.terminate()
    raise AssertionError(f"服务 {base} 20s 内未就绪")


def stop_server(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()


# ===========================================================================
# 直插种子（不触外网）+ 查库工具
# ===========================================================================
def seed_org():
    from tests._qa_db_hook import qa_execute
    db_url = _db_url()
    now = "2026-11-25 10:00:00"

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=db_url)

    for wecom_id, name, parent, order, is_store in SEED_DEPTS:
        _ex(
            "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,"
            "order_no,is_store,store_name,status,sync_time,creator,create_time,updater,"
            "update_time,deleted) VALUES (?,?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (wecom_id, name, parent, wecom_id, order, is_store, name, now, now, now))
    for userid, name, dept_list, status in SEED_MEMBERS:
        _ex(
            "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,"
            "is_leader,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,NULL,?,NULL,0,?,?,'admin',?,'admin',?,0)",
            (userid, name, dept_list[0], status, now, now, now))
        for dep in dept_list:
            _ex(
                "INSERT INTO wecom_member_dept (member_id,department_id) VALUES "
                "((SELECT id FROM wecom_member WHERE wecom_userid=?), ?)", (userid, dep))
    for euid, name in SEED_CUSTOMERS:
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,type,gender,unionid_enc,"
            "unionid_blind,corp_name,corp_full_name,add_way,status,sync_time,creator,"
            "create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,NULL,NULL,NULL,NULL,NULL,1,1,?,'admin',?,'admin',?,0)",
            (euid, name, now, now, now))
    for wecom_userid, member_local, euid, status in SEED_FOLLOWS:
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,"
            "wecom_userid,follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,"
            "status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,?,?,"
            "NULL,1,?,NULL,NULL,NULL,?,?,'admin',?,'admin',?,0)",
            (euid, euid, member_local, wecom_userid, now, status, now, now, now))
    for chat_id, name, owner, member_count, status in SEED_GROUPS:
        _ex(
            "INSERT INTO wecom_group_chat (chat_id,name,owner,owner_member_id,member_count,"
            "notice,create_time,status,sync_time,creator,create_time_audit,updater,"
            "update_time,deleted) VALUES (?,?,?,(SELECT id FROM wecom_member WHERE "
            "wecom_userid=?),?,NULL,?,1,?,'admin',?,'admin',?,0)",
            (chat_id, name, owner, owner, member_count, now, now, now, now))


def _db_url():
    """MySQL 模式走注入 DSN，sqlite 模式走 TEST_DB 文件。"""
    db_url = os.environ.get("DATABASE_URL", "")
    return db_url if db_url.startswith("mysql") else f"sqlite:///{TEST_DB.as_posix()}"


def _db_one(sql, params=()):
    from tests._qa_db_hook import qa_query
    rows = qa_query(sql, params, db_url=_db_url())
    return rows[0] if rows else None


def _db_all(sql, params=()):
    from tests._qa_db_hook import qa_query
    return qa_query(sql, params, db_url=_db_url())


def _follow(ext, userid):
    return _db_one("SELECT status,member_id,wecom_userid FROM wecom_customer_follow"
                   " WHERE external_userid=? AND wecom_userid=?", (ext, userid))


# ===========================================================================
# N1 权限矩阵
# ===========================================================================
@scenario
def n1_perm_matrix(base, toks):
    """N1 权限矩阵：transfer 五端点 + 活码的角色收敛"""
    # wecom_member：transfer:read/stat:read/msg:read 均不含 → 全端点 403
    for method, path in [
        ("GET", f"{TRANSFER_BASE}/pending"),
        ("POST", f"{TRANSFER_BASE}/customer"),
        ("POST", f"{TRANSFER_BASE}/customer-active"),
        ("POST", f"{TRANSFER_BASE}/group"),
        ("GET", f"{TRANSFER_BASE}/records"),
        ("POST", CW_BASE),
    ]:
        r = call(method, path, base, token=toks["wmem1"],
                 json={"from_userid": "zhaoliu", "to_userid": "lisi",
                       "external_userids": [E1], "chat_ids": [G1],
                       "way_name": "x", "user": ["zhangsan"]})
        assert r.status_code == 403, f"wmem1 {method} {path} → {r.status_code}"
    # viewer 无 transfer:exec；ops_specialist 无群转移 exec；store_leader 无 exec+无活码
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=toks["viewer1"],
             json={"from_userid": "zhaoliu", "to_userid": "lisi", "external_userids": [E1]})
    assert r.status_code == 403, f"viewer 执行分配应 403: {r.status_code}"
    r = call("POST", f"{TRANSFER_BASE}/group", base, token=toks["self1"],
             json={"from_userid": "zhaoliu", "new_owner": "zhangsan", "chat_ids": [G1]})
    assert r.status_code == 403, f"ops_specialist 群转移应 403: {r.status_code}"
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=toks["leader1"],
             json={"from_userid": "zhaoliu", "to_userid": "lisi", "external_userids": [E1]})
    assert r.status_code == 403, f"store_leader 执行分配应 403: {r.status_code}"
    r = call("POST", CW_BASE, base, token=toks["leader1"],
             json={"way_name": "x", "user": ["zhangsan"]})
    assert r.status_code == 403, f"store_leader 活码应 403: {r.status_code}"


# ===========================================================================
# N2 待分配池（本地口径 + 行级）
# ===========================================================================
@scenario
def n2_pending_pool(base, toks, admin_token):
    """N2 待分配池：zhaoliu 3 客户+2 群 + SUB/SELF 行级为空"""
    r = call("GET", f"{TRANSFER_BASE}/pending", base, token=admin_token)
    assert r.status_code == 200, r.text[:200]
    pool = r.json()
    assert len(pool["resigned_members"]) == 1, pool["resigned_members"]
    zm = pool["resigned_members"][0]
    assert zm["from_userid"] == "zhaoliu", zm
    assert zm["customer_count"] == 3 and zm["group_count"] == 2, zm
    custs = {c["external_userid"] for c in pool["customers"]}
    assert custs == {E1, E2, E3}, custs
    assert all(c["from_userid"] == "zhaoliu" for c in pool["customers"])
    assert {g["chat_id"] for g in pool["groups"]} == {G1, G3}, pool["groups"]
    assert pool["total"] == 5, pool["total"]
    # 行级：sub1(SUB 部门10)/self1(SELF zhangsan) 均不可见离职成员 zhaoliu（挂部门1）
    for who in ("sub1", "self1"):
        r = call("GET", f"{TRANSFER_BASE}/pending", base, token=toks[who])
        assert r.status_code == 200 and r.json()["total"] == 0, \
            f"{who} 待分配池应为空: {r.json()}"


# ===========================================================================
# N3 获客活码 CRUD（mock 参数断言 + 软删 + 权限）
# ===========================================================================
@scenario
def n3_contactway_crud(base, toks, admin_token, mock):
    """N3 活码 CRUD：mock 参数/type=1 截取/未入库提示/软删回显/重复删 400"""
    body = {"way_name": "QA获客码", "way_type": 2, "scene": 1,
            "user": ["zhangsan", "lisi", "zhangsan"], "skip_verify": True,
            "state": "w9qa01", "auto_tag_ids": ["etQA1", "etQA2"]}
    r = call("POST", CW_BASE, base, token=admin_token, json=body)
    assert r.status_code == 200, r.text[:200]
    way = r.json()
    assert way["config_id"].startswith("cwqa_") and way["id"], way
    assert way["qr_code_url"].startswith("https://qr.w9qa/"), way
    # 企微实收 config：成员去重 + auto_add_tag/state/remark 透传
    sent = mock.cway_store[way["config_id"]]
    assert sent["user"] == ["zhangsan", "lisi"], sent
    assert sent["type"] == 2 and sent["scene"] == 1, sent
    assert sent["remark"] == "QA获客码" and sent["state"] == "w9qa01", sent
    assert sent["auto_add_tag"] == ["etQA1", "etQA2"] and sent["skip_verify"] is True, sent
    # 本地落库：config_id 唯一 + JSON 列 + 二维码回显
    row = _db_one("SELECT config_id,way_name,member_userids,auto_tag_ids,state,"
                  "skip_verify,qr_code_url,status FROM wecom_contact_way WHERE id=?",
                  (way["id"],))
    assert row[0] == way["config_id"] and row[1] == "QA获客码", row
    assert json.loads(row[2]) == ["zhangsan", "lisi"], row
    assert json.loads(row[3]) == ["etQA1", "etQA2"], row
    assert row[4] == "w9qa01" and row[5] == 1 and row[6] == way["qr_code_url"] and row[7] == 1, row

    # type=1 单人：企微实收仅第一个成员
    r = call("POST", CW_BASE, base, token=admin_token,
             json={"way_name": "单人码", "way_type": 1, "scene": 1,
                   "user": ["wangwu", "lisi"]})
    assert r.status_code == 200, r.text[:200]
    way_single = r.json()
    sent1 = mock.cway_store[way_single["config_id"]]
    assert sent1["user"] == ["wangwu"] and sent1["type"] == 1, sent1

    # user 空 → 422；未入库成员 → 仅提示不拦截
    r = call("POST", CW_BASE, base, token=admin_token,
             json={"way_name": "空成员", "user": []})
    assert r.status_code == 422, f"user 空应 422: {r.status_code}"
    r = call("POST", CW_BASE, base, token=admin_token,
             json={"way_name": "含未入库", "way_type": 2, "scene": 1,
                   "user": ["nobodyQA9"]})
    assert r.status_code == 200, r.text[:200]
    assert "未入库" in r.json()["message"], r.json()

    # 修改：写回企微全量 config + 本地同步
    upd = dict(body)
    upd["way_name"] = "QA获客码V2"
    upd["user"] = ["lisi"]
    r = call("PUT", f"{CW_BASE}/{way['id']}", base, token=admin_token, json=upd)
    assert r.status_code == 200, r.text[:200]
    assert len(mock.cway_updates) == 1, mock.cway_updates
    upd_cid, upd_cfg = mock.cway_updates[0]
    assert upd_cid == way["config_id"], upd_cfg
    assert upd_cfg["remark"] == "QA获客码V2" and upd_cfg["user"] == ["lisi"], upd_cfg
    row = _db_one("SELECT way_name,member_userids,updater FROM wecom_contact_way WHERE id=?",
                  (way["id"],))
    assert row[0] == "QA获客码V2" and json.loads(row[1]) == ["lisi"], row

    # 详情：企微最新 config 合并回显
    r = call("GET", f"{CW_BASE}/{way['id']}", base, token=admin_token)
    assert r.status_code == 200 and r.json()["user"] == ["lisi"], r.text[:200]
    assert r.json()["way_name"] == "QA获客码V2", r.json()

    # 列表（未删 3 个）+ 删除（软删 + 写回企微）+ 已删再删 400
    r = call("GET", CW_BASE, base, token=admin_token)
    assert r.status_code == 200 and r.json()["total"] == 3, r.json()["total"]
    target = r.json()["items"][0]["id"]  # 含未入库的码（id 倒序首个）
    target_cfg = _db_one("SELECT config_id FROM wecom_contact_way WHERE id=?", (target,))[0]
    r = call("DELETE", f"{CW_BASE}/{target}", base, token=admin_token)
    assert r.status_code == 200 and r.json()["status"] == 0, r.text[:200]
    row = _db_one("SELECT status,deleted FROM wecom_contact_way WHERE id=?", (target,))
    assert row[0] == 0 and row[1] == 0, "软删 status=0 且 deleted 仍 0（保历史回显）"
    r = call("DELETE", f"{CW_BASE}/{target}", base, token=admin_token)
    assert r.status_code == 400, f"已删再删应 400: {r.status_code}"
    assert target_cfg in mock.cway_deleted, mock.cway_deleted


# ===========================================================================
# N4 混合逐项 errcode + 本地三态转接（直接查库）
# ===========================================================================
@scenario
def n4_mixed_errcode_three_states(base, toks, admin_token, mock):
    """N4 混合 0/81051/本地拦截 → 200；三态 released/reactivated/rewritten 查库"""
    mock.transfer_map[("zhaoliu", "lisi")] = {E1: 0, E2: 81051}
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=admin_token,
             json={"from_userid": "zhaoliu", "to_userid": "lisi",
                   "external_userids": [E1, E2, E4],
                   "transfer_success_msg": "QA 由李四接替"})
    assert r.status_code == 200, f"部分成功应 200: {r.text[:250]}"
    data = r.json()
    assert data["success_count"] == 2 and data["failed_count"] == 1, data
    by_ext = {x["external_userid"]: x for x in data["results"]}

    # E1：接替人 lisi 已有**有效**行 → released（原行解除保历史，接替人行不动）
    it = by_ext[E1]
    assert it["status"] == "success" and it["errcode"] == 0, it
    assert it["local_action"] == "released", it
    row = _follow(E1, "zhaoliu")
    assert row is not None and row[0] == 0, "E1 原跟进行解除（status=0 保历史）"
    row = _follow(E1, "lisi")
    assert row is not None and row[0] == 1, "E1 lisi 有效行保持不变（不重复建行）"

    # E2：errcode 81051 幂等按成功 + 接替人仅有**已解除**行 → released+reactivated
    it = by_ext[E2]
    assert it["status"] == "success" and it["errcode"] == 81051, it
    assert it["local_action"] == "released+reactivated", it
    row = _follow(E2, "zhaoliu")
    assert row is not None and row[0] == 0, "E2 原跟进行解除"
    row = _follow(E2, "lisi")
    assert row is not None and row[0] == 1, "E2 lisi 已解除行恢复 status=1（reactivated）"

    # E4：zhaoliu 无有效跟进 → 本地拦截（未出站、原关系不变、不落记录）
    it = by_ext[E4]
    assert it["status"] == "failed" and "本地校验" in (it["errmsg"] or ""), it
    row = _follow(E4, "zhangsan")
    assert row[0] == 1, "被拦截项他人关系不受影响"
    assert mock.transfer_calls[-1][2] == [E1, E2], \
        f"拦截项不出站: {mock.transfer_calls[-1]}"
    assert mock.transfer_calls[-1][3] == "QA 由李四接替", "开场白透传"

    # 记录：成功 2 条 done（err_code 如实 0/81051）；拦截项不落记录
    rec = dict((r_[0], (r_[1], r_[2])) for r_ in _db_all(
        "SELECT external_userid,status,err_code FROM wecom_transfer_record"
        " WHERE transfer_type='customer'"))
    assert rec.get(E1) == ("done", 0), rec.get(E1)
    assert rec.get(E2) == ("done", 81051), "81051 幂等按成功且 err_code=81051 如实落库"
    assert E4 not in rec, "本地拦截项不落转移记录"
    audit = _db_one("SELECT COUNT(*) FROM system_auth_log WHERE action='customer_transfer'")
    assert audit[0] >= 1, "分配操作落审计"

    # 第二态 rewritten：zhaoliu→wangwu E3（wangwu 无行 → 原行改写归属）
    mock.transfer_map[("zhaoliu", "wangwu")] = {E3: 0}
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=admin_token,
             json={"from_userid": "zhaoliu", "to_userid": "wangwu",
                   "external_userids": [E3]})
    assert r.status_code == 200, r.text[:250]
    it = r.json()["results"][0]
    assert it["status"] == "success" and it["local_action"] == "rewritten", it
    row = _follow(E3, "zhaoliu")
    assert row is None, "rewritten 后 zhaoliu 原行不存在（已改写归属）"
    row = _follow(E3, "wangwu")
    assert row is not None and row[0] == 1, "E3 行有效"
    zmem = _db_one("SELECT id FROM wecom_member WHERE wecom_userid='wangwu'")
    assert row[1] == zmem[0], "member_id 同步指向 wangwu"

    # 待分配池动态收缩：zhaoliu 客户清零、群剩 2
    r = call("GET", f"{TRANSFER_BASE}/pending", base, token=admin_token)
    pool = r.json()
    assert pool["resigned_members"][0]["customer_count"] == 0, pool
    assert pool["total"] == 2, pool


# ===========================================================================
# N5 在职转接（错用端点 400 / 81054 拦截不出站 / released / 批级 81013）
# ===========================================================================
@scenario
def n5_active_transfer(base, toks, admin_token, mock):
    """N5 在职转接：400 错用/81054 前置拦截/成功 released/批级失败 502"""
    # 离职/在职错用端点
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=admin_token,
             json={"from_userid": "zhangsan", "to_userid": "lisi", "external_userids": [E4]})
    assert r.status_code == 400 and "离职" in r.text, f"{r.status_code} {r.text[:150]}"
    r = call("POST", f"{TRANSFER_BASE}/customer-active", base, token=admin_token,
             json={"from_userid": "zhaoliu", "to_userid": "lisi", "external_userids": [E1]})
    assert r.status_code == 400 and "在职" in r.text, f"{r.status_code} {r.text[:150]}"

    # 81054 前置拦截：接替人 zhangsan 非客户戊联系人 → 本地失败不出站
    calls_before = len(mock.transfer_calls)
    r = call("POST", f"{TRANSFER_BASE}/customer-active", base, token=admin_token,
             json={"from_userid": "wangwu", "to_userid": "zhangsan",
                   "external_userids": [E5]})
    assert r.status_code == 502, r.text[:250]
    it = r.json()["results"][0]
    assert it["status"] == "failed" and "81054" in (it["errmsg"] or ""), it
    assert len(mock.transfer_calls) == calls_before, "81054 本地拦截不出站"
    row = _follow(E5, "wangwu")
    assert row[0] == 1, "被拦截项原关系不变"
    rec = _db_one("SELECT COUNT(*) FROM wecom_transfer_record WHERE external_userid=?", (E5,))
    assert rec[0] == 0, "81054 本地拦截不落记录"

    # 成功：zhangsan→lisi 客户丁（lisi 已有有效行 → released）
    mock.transfer_map[("zhangsan", "lisi")] = {E4: 0}
    r = call("POST", f"{TRANSFER_BASE}/customer-active", base, token=admin_token,
             json={"from_userid": "zhangsan", "to_userid": "lisi", "external_userids": [E4]})
    assert r.status_code == 200, r.text[:250]
    it = r.json()["results"][0]
    assert it["status"] == "success" and it["local_action"] == "released", it
    assert _follow(E4, "zhangsan")[0] == 0, "在职转接成功原行解除"
    assert _follow(E4, "lisi")[0] == 1, "接替人行保持有效"

    # 批级整批失败：transfer 整批 errcode=81013 → 502 逐项如实 + 记录 failed
    mock.transfer_batch_err = {"errcode": 81013, "errmsg": "invalid userid, hint: QA"}
    try:
        r = call("POST", f"{TRANSFER_BASE}/customer-active", base, token=admin_token,
                 json={"from_userid": "lisi", "to_userid": "zhangsan",
                       "external_userids": [E6]})
        assert r.status_code == 502, r.text[:250]
        it = r.json()["results"][0]
        assert it["status"] == "failed" and it["errcode"] == 81013, it
        assert _follow(E6, "lisi")[0] == 1, "批级失败原关系不变"
        rec = _db_one("SELECT status,err_code FROM wecom_transfer_record WHERE external_userid=?",
                      (E6,))
        assert rec == ("failed", 81013), rec
    finally:
        mock.transfer_batch_err = None


# ===========================================================================
# N6 客户群转移（failed_chat_list 语义 + 本地拦截 + owner 改写）
# ===========================================================================
@scenario
def n6_group_transfer(base, toks, admin_token, mock):
    """N6 群转移：failed_chat_list 语义/本地拦截不出站/owner 改写/W6 行级翻转"""
    # W6 行级前置：sub1（可见 zhangsan/lisi）看不到 zhaoliu 的 G1，看得到 lisi 的 G2
    r = call("GET", f"{GROUPS_BASE}", base, token=toks["sub1"])
    assert r.status_code == 200, r.text[:200]
    ids = {g["chat_id"] for g in r.json()["items"]}
    assert G1 not in ids and G2 in ids, ids

    mock.group_failed = {G3}
    r = call("POST", f"{TRANSFER_BASE}/group", base, token=admin_token,
             json={"from_userid": "zhaoliu", "new_owner": "lisi",
                   "chat_ids": [G1, G3, "wrW9QAnotexist"]})
    assert r.status_code == 200, f"混合群转移应 200: {r.text[:250]}"
    data = r.json()
    assert data["success_count"] == 1 and data["failed_count"] == 2, data
    by_chat = {x["chat_id"]: x for x in data["results"]}
    assert by_chat[G1]["status"] == "success", by_chat[G1]
    assert by_chat[G3]["status"] == "failed", by_chat[G3]
    assert by_chat["wrW9QAnotexist"]["status"] == "failed", by_chat
    assert mock.group_calls[-1] == ([G1, G3], "lisi"), \
        f"本地拦截项不出站: {mock.group_calls[-1]}"
    # 本地即时改写：G1 owner → lisi；G3 failed_chat_list 命中 → 群主不变
    row = _db_one("SELECT owner,owner_member_id FROM wecom_group_chat WHERE chat_id=?", (G1,))
    lmem = _db_one("SELECT id FROM wecom_member WHERE wecom_userid='lisi'")
    assert row[0] == "lisi" and row[1] == lmem[0], row
    row = _db_one("SELECT owner FROM wecom_group_chat WHERE chat_id=?", (G3,))
    assert row[0] == "zhaoliu", "failed_chat_list 命中群主不变"
    # 记录：G1 done / G3 failed
    rec = dict((r_[0], r_[1]) for r_ in _db_all(
        "SELECT chat_id,status FROM wecom_transfer_record WHERE transfer_type='group'"))
    assert rec.get(G1) == "done" and rec.get(G3) == "failed", rec
    # W6 行级翻转：G1 owner 变 lisi → sub1 即时可见
    r = call("GET", f"{GROUPS_BASE}", base, token=toks["sub1"])
    ids = {g["chat_id"] for g in r.json()["items"]}
    assert G1 in ids, "群主改写后 sub1 行级即时可见 G1"

    # 全失败 → 502
    r = call("POST", f"{TRANSFER_BASE}/group", base, token=admin_token,
             json={"from_userid": "zhaoliu", "new_owner": "zhangsan", "chat_ids": [G3]})
    assert r.status_code == 502, r.text[:250]
    assert r.json()["results"][0]["status"] == "failed", r.json()
    assert _db_one("SELECT owner FROM wecom_group_chat WHERE chat_id=?", (G3,))[0] == "zhaoliu"


# ===========================================================================
# N7 执行分配行级双覆盖（须同时覆盖移交方与接替方）
# ===========================================================================
@scenario
def n7_exec_scope_double_cover(base, toks, admin_token, mock):
    """N7 执行双覆盖：只覆盖移交方/只覆盖接替方均 403 且不出站"""
    calls_before = len(mock.transfer_calls)
    # ① 移交方 zhaoliu 不在 sub1 可见域 → 403
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=toks["sub1"],
             json={"from_userid": "zhaoliu", "to_userid": "lisi", "external_userids": [E1]})
    assert r.status_code == 403, f"移交方不可见应 403: {r.status_code}"
    assert "无权操作成员" in r.text, r.text[:200]
    # ② 接替方 wangwu 不在 sub1 可见域 → 403（即便移交方 lisi 可见）
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=toks["sub1"],
             json={"from_userid": "lisi", "to_userid": "wangwu", "external_userids": [E6]})
    assert r.status_code == 403, f"接替方不可见应 403: {r.status_code}"
    assert len(mock.transfer_calls) == calls_before, "403 场景不出站"
    assert _follow(E6, "lisi")[0] == 1, "403 场景原关系不变"


# ===========================================================================
# N8 转移记录行级对角线（or_(from,to) ∈ 可见成员）
# ===========================================================================
@scenario
def n8_records_diagonal(base, toks, admin_token):
    """N8 记录行级对角线：admin 8 条（G3 两次尝试两行）/ SUB 7 / SELF 2 / DEPT 2"""
    r = call("GET", f"{TRANSFER_BASE}/records", base, token=admin_token)
    assert r.status_code == 200
    total_admin = r.json()["total"]
    # 记录按尝试追加：E1/E2/E3/E4/E6 + G1 + G3×2（混合失败 + 全失败重试各一行）
    assert total_admin == 8, f"应 8 条: {total_admin}"
    # 类型/状态分解守恒
    r = call("GET", f"{TRANSFER_BASE}/records?transfer_type=customer", base, token=admin_token)
    cust = r.json()["total"]
    r = call("GET", f"{TRANSFER_BASE}/records?transfer_type=group", base, token=admin_token)
    grp = r.json()["total"]
    assert cust == 5 and grp == 3 and cust + grp == total_admin, (cust, grp)
    r = call("GET", f"{TRANSFER_BASE}/records?status=done", base, token=admin_token)
    done = r.json()["total"]
    r = call("GET", f"{TRANSFER_BASE}/records?status=failed", base, token=admin_token)
    failed = r.json()["total"]
    assert done == 5 and failed == 3 and done + failed == total_admin, (done, failed)

    def visible(token):
        r = call("GET", f"{TRANSFER_BASE}/records?page_size=50", base, token=token)
        assert r.status_code == 200
        return {x["external_userid"] or x["chat_id"] for x in r.json()["items"]}, \
            r.json()["total"]

    sub_ids, sub_total = visible(toks["sub1"])
    # 对角线①：E3(zhaoliu→wangwu) 双方均不在 sub1 域 → 不可见
    assert E3 not in sub_ids, f"E3 双不在域应不可见: {sub_ids}"
    # 对角线②：E1(zhaoliu→lisi) from 不在域但 to 在域 → or_ 命中可见
    assert E1 in sub_ids and E2 in sub_ids, "or_(from,to) 单侧命中即可见"
    assert sub_total == 7, f"SUB 档 7 条（G3 两行均含 lisi）: {sub_total}"
    self_ids, self_total = visible(toks["self1"])
    # E4(from=zhangsan)/E6(to=zhangsan)/G3 全失败重试(to=zhangsan) —— or_ 双侧命中
    assert self_ids == {E4, E6, G3}, f"SELF(zhangsan) 应恰见 3 条: {self_ids}"
    assert self_total == 3
    leader_ids, leader_total = visible(toks["leader1"])
    assert leader_ids == {E4, E6, G3} and leader_total == 3, \
        "DEPT(部门10 直挂=zhangsan) 与 SELF 收敛"
    admin_ids, _ = visible(admin_token)
    assert admin_ids == {E1, E2, E3, E4, E6, G1, G3}, admin_ids


# ===========================================================================
# N9 W4/W6 交叉抽测：转接结果即时反映到客户详情/群行级
# ===========================================================================
@scenario
def n9_cross_customers_groups(base, toks, admin_token):
    """N9 交叉抽测：E1 跟进人变化 + E3 改写后对 SUB 404 + 行级收敛"""
    # W4：E1 详情（sub1 可见 lisi）→ 有效跟进仅 lisi（zhaoliu released 不回显）
    r = call("GET", f"{CUSTOMERS_BASE}/{E1}", base, token=toks["sub1"])
    assert r.status_code == 200, r.text[:200]
    fusers = [f["wecom_userid"] for f in r.json()["follows"]]
    assert "lisi" in fusers, fusers
    assert "zhaoliu" not in fusers, "released 原跟进人不应再回显"
    # W4：E3 已改写归属 wangwu → sub1（不可见 wangwu）404 防探测
    r = call("GET", f"{CUSTOMERS_BASE}/{E3}", base, token=toks["sub1"])
    assert r.status_code == 404, f"E3 改写后对 sub1 应 404: {r.status_code}"
    # admin 视角 E3 跟进人 = wangwu
    r = call("GET", f"{CUSTOMERS_BASE}/{E3}", base, token=admin_token)
    assert r.status_code == 200
    fusers = [f["wecom_userid"] for f in r.json()["follows"]]
    assert fusers == ["wangwu"], fusers


# ===========================================================================
# FE：前端关键元素（独立子集）
# ===========================================================================
@scenario
def n10_frontend():
    """N10 FE：分配/活码页面与 JS 钩子关键元素"""
    html = (PROJECT_DIR / "static" / "index.html").read_text(encoding="utf-8")
    js = (PROJECT_DIR / "static" / "js" / "admin.js").read_text(encoding="utf-8")
    for needle in ('data-mod="transfer"', 'id="page-transfers"', 'id="page-contactway"',
                   'id="btn-transfer-new"', 'id="btn-cway-new"',
                   'id="tb-pool-cust"', 'id="tb-trrec"'):
        assert needle in html, f"index.html 缺 {needle}"
    for needle in ('var TRANSFER_API', 'var CONTACT_WAY_API',
                   'function loadTransferPool', 'function openTransferWizard',
                   'function loadTransferRecords', 'function loadContactWays',
                   'function deleteContactWay', '"/customer" : "/customer-active"',
                   'wecom:transfer:read', 'wecom:contactway:config'):
        assert needle in js, f"admin.js 缺 {needle}"


# ===========================================================================
# SEC：服务日志无敏感明文
# ===========================================================================
@scenario
def n11_sec(log_path):
    """N11 SEC：日志无 contact/app secret 与 access_token 明文"""
    text = log_path.read_text(encoding="utf-8", errors="ignore")
    assert SECRET_CONTACT not in text, "日志泄漏客户联系 secret"
    assert SECRET_APP not in text, "日志泄漏通讯录 secret"
    assert MOCK_TOKEN not in text, "日志泄漏 access_token"


# ===========================================================================
# 主流程
# ===========================================================================
def main():
    print("=" * 62)
    print("W9 独立 QA 终验（N1~N11：分配全链路/行级/活码/交叉 + FE + SEC）")
    print("=" * 62)

    if os.environ.get("DATABASE_URL", "").startswith("mysql"):
        from tests._qa_db_hook import reset_mysql_qa_if_needed
        reset_mysql_qa_if_needed()  # MySQL 回归模式：清空 scrm_qa 全表
        print("[mode] MySQL 回归（scrm_qa）")
    else:
        if TEST_DB.exists():
            TEST_DB.unlink()

    mock = MockWeCom().start()
    try:
        proc, base, log_path = start_server(mock.base)
        try:
            admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]
            assert admin_token, "admin 登录失败"

            # 接入配置（出站依赖 contact secret）
            r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token,
                     json={"corp_id": CORP_ID, "contact_secret": SECRET_CONTACT,
                           "app_secret": SECRET_APP, "agent_id": "1000002"})
            assert r.status_code == 200, f"配置保存失败: {r.text[:200]}"

            seed_org()
            accounts = [
                ("sub1", PWD_SUB1, {"role": "ops_manager", "dept_scope": 10}),
                ("leader1", PWD_LEADER1, {"role": "store_leader", "dept_scope": 10}),
                ("self1", PWD_SELF1, {"role": "ops_specialist", "wecom_userid": "zhangsan"}),
                ("viewer1", PWD_VIEWER1, {"role": "viewer", "wecom_userid": "lisi"}),
                ("wmem1", PWD_WMEM1, {"role": "wecom_member", "wecom_userid": "wangwu"}),
            ]
            for username, password, extra in accounts:
                r = call("POST", USERS_BASE, base, token=admin_token,
                         json={"username": username, "password": password, **extra})
                assert r.status_code == 200, f"创建 {username} 失败: {r.text[:200]}"
            toks = {}
            for username, password, _ in accounts:
                toks[username] = login(base, username, password).json()["token"]

            n1_perm_matrix(base, toks)
            n2_pending_pool(base, toks, admin_token)
            n3_contactway_crud(base, toks, admin_token, mock)
            n4_mixed_errcode_three_states(base, toks, admin_token, mock)
            n5_active_transfer(base, toks, admin_token, mock)
            n6_group_transfer(base, toks, admin_token, mock)
            n7_exec_scope_double_cover(base, toks, admin_token, mock)
            n8_records_diagonal(base, toks, admin_token)
            n9_cross_customers_groups(base, toks, admin_token)
        finally:
            stop_server(proc)

        n10_frontend()
        n11_sec(log_path)
    finally:
        mock.stop()

    total = len(results)
    failed = [r for r in results if r[0] == "FAIL"]
    print("\n" + "=" * 62)
    print(f"总计 {total} 项：PASS {total - len(failed)} / FAIL {len(failed)}")
    for _, name, msg in failed:
        print(f"  ✗ {name}: {msg}")
    print("=" * 62)
    REPORT_FILE.write_text(
        "\n".join(f"[{s}] {n}" + (f" —— {m}" if m else "") for s, n, m in results)
        + f"\n\n总计 {total}：PASS {total - len(failed)} / FAIL {len(failed)}\n",
        encoding="utf-8")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
