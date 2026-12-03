# -*- coding: utf-8 -*-
"""W8 独立 QA 验证（数据统计 + 预警）——严过关（QA）。

与工程师用例(test_w8_stats.py)完全独立：
- 自造数据集（多门店/子部门/跨店成员/0 值/缺指标字段/域外成员），期望值全部手工核算
- 自建 mock 企微 HTTP 服务（gettoken + get_follow_user_list + get_user_behavior_data）
- 独立 SQLite 测试库 + 空闲端口服务子进程；不触外网

组织结构（本地部门 id）：
  1 根(非店) ─┬─ 3 门店甲(is_store) ─── 7 甲子部门(非店)
              ├─ 5 门店乙(is_store)
              └─ 9 非门店部门
  成员: qa8_a[3] qa8_b[7→甲] qa8_c[5] qa8_d[9→NULL] qa8_e[3,5→甲,升序] qa8_f[5] qa8_g[9]

手算数据集（D0=今日；D-1..D-4 直插历史；D-5 mock 补拉）：
  D0(同步): a(5,1) b(3,0) c(2,4) d(0,0) e(1,2)            → new=11 loss=7
  D-1(直插): a(10,2) b(4,1) c(0,6) e(1,1)                 → new=15 loss=10
  D-2(直插): c(0,3) e(1,1)                                 → new=1  loss=4
  D-3(直插): a(2,0) c(0,2)                                 → new=2  loss=2
  D-4(直插): c(1,1)                                        → new=1  loss=1
  D-5(补拉): f(2,1)                                        → new=2  loss=1
  （每行指标全量: chat/msg/reply/avg 均定值，member-rank 全列复算）

admin(ALL) 手算期望（补拉 D-5 完成后）：
  overview(7天): total_customer=6 today_new=11 today_loss=7 total_loss=25
                 mom_new=(11-15)/15=-26.7 mom_loss=(7-10)/10=-30.0
                 trend_new=[0,0,1,2,1,15,11] trend_loss=[0,0,1,2,4,10,7]
  store-loss: 甲(9,3,8,-25.0) 乙(2,4,17,-33.3)
  member-rank(30天): new序 [a17,b7,c3,e3,f2,d0] neg序 [c16,e4,a3,b1,f1,d0]
                     reply序 [a87.67,b77.5,e65,f50,d0.0,cNULL] avg_rt NULL 不被 0 污染
"""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w8_indep.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w8_indep_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())

import httpx  # noqa: E402

results = []
resp_bodies = []
SOURCE_ISSUES = []  # 软失败收集：疑似源码问题（供 team-lead 裁决），不中断用例

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
CONFIG_BASE = "/api/v1/wecom/config"
SYNC_BASE = "/api/v1/wecom/sync"
STATS_BASE = "/api/v1/wecom/stats"
RULES_BASE = "/api/v1/wecom/alert-rules"
ALERTS_BASE = "/api/v1/wecom/alerts"

ADMIN_PASSWORD = "QaW8IndepAdmin_Pw"
SECRET_CONTACT = "W8QA_Indep_Contact_Secret_POISONW8"
SECRET_APP = "W8QA_Indep_App_Secret"
MOCK_TOKEN = "w8_indep_mock_token_POISONW8"

PWD_SELF, PWD_DEPT, PWD_SUB, PWD_VIEWER, PWD_WMEM, PWD_OPSM = (
    "QaW8Self_Pw", "QaW8Dept_Pw", "QaW8Sub_Pw", "QaW8Viewer_Pw", "QaW8Wmem_Pw", "QaW8Opsm_Pw")

D0 = date.today()
D1 = D0 - timedelta(days=1)   # 昨日
D2 = D0 - timedelta(days=2)
D3 = D0 - timedelta(days=3)
D4 = D0 - timedelta(days=4)
D5 = D0 - timedelta(days=5)   # 补拉日

TODAY = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def record(status, name, msg=""):
    results.append((status, name, msg))
    print(f"  [{'✓' if status == 'PASS' else '✗'}] {name}" + (f"  —— {msg}" if msg else ""))


def call(method, path, base, token=None, json_body=None, params=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    r = httpx.request(method, f"{base}{path}", headers=headers, json=json_body,
                      params=params, timeout=30)
    if r.status_code < 500 and len(r.text) < 20000:
        resp_bodies.append(r.text)
    return r


def login(base, username, password):
    return call("POST", f"{AUTH_BASE}/login", base, json_body={"username": username, "password": password})


def _db_url():
    db_url = os.environ.get("DATABASE_URL", "")
    return db_url if db_url.startswith("mysql") else f"sqlite:///{TEST_DB.as_posix()}"


def _q(sql, params=()):
    """只读 helper：MySQL 模式走注入 DSN，sqlite 模式走 TEST_DB 文件。

    双库差异归一化：
    - sqlite fetchall 返回 list，pymysql 返回 tuple → 统一转 list
    - DATE 列（stat_date/hit_date）sqlite=字符串，MySQL=datetime.date → _ds() 归一化
    """
    from tests._qa_db_hook import qa_query
    return list(qa_query(sql, params, db_url=_db_url()))


def _ds(d):
    """DATE 值归一化为 ISO 字符串（兼容 sqlite 字符串 / MySQL datetime.date）。"""
    return d.isoformat() if hasattr(d, "isoformat") else str(d)


def _wait(fn, timeout=20.0, interval=0.2, desc=""):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(interval)
    raise AssertionError(f"等待超时: {desc}")


def _assert_loc(exc: BaseException):
    """裸 assert 失败定位：从异常 traceback 取最近一帧本文件行号。"""
    import traceback

    for frame in reversed(traceback.extract_tb(exc.__traceback__)):
        if "test_w8_qa.py" in (frame.filename or ""):
            return f"（{frame.filename}:{frame.lineno} 裸断言失败: {frame.line}）"
    return "（裸断言失败，位置未知）"


def _free_port():
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def run_async(coro):
    import asyncio

    return asyncio.run(coro)


# ===========================================================================
# UNIT-A：防腐层前置强制（进程内 stub，零出网）
# ===========================================================================
class StubResponse:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


class StubHttpClient:
    def __init__(self, payload=None):
        self.requests = []
        self._payload = payload or {"errcode": 0, "behavior_data": []}

    async def post(self, url, params=None, json=None, timeout=None):
        self.requests.append(("POST", url, params, json))
        return StubResponse(self._payload)

    async def get(self, url, params=None, timeout=None):
        self.requests.append(("GET", url, params, None))
        return StubResponse(self._payload)


class StubTokenStore:
    def __init__(self):
        self.invalidated = []

    async def get_valid_token(self, config_id, scope, corp_id, secret):
        from wecom_client.token import TokenResult

        return TokenResult(True, None, None, "success", 0, access_token="stub_token_w8")

    def invalidate(self, config_id, scope):
        self.invalidated.append((config_id, scope))


def _stat_client(payload=None):
    from wecom_client.statistics import StatisticsClient

    stub = StubHttpClient(payload)
    client = StatisticsClient(1, "qa_corp_w8", SECRET_CONTACT,
                              http_client=stub, store=StubTokenStore())
    return client, stub


def unit_stat_precheck():
    from wecom_client.contacts import WeComApiError
    from wecom_client.statistics import STAT_USERID_LIMIT

    client, stub = _stat_client()

    def expect_raise(desc, *args, **kw):
        try:
            run_async(client.get_user_behavior_data(*args, **kw))
            raise AssertionError(f"{desc} 未被前置拦截")
        except WeComApiError:
            pass

    # 101 成员 → 抛错不出站
    expect_raise("101 userids 超限", [f"u{i}" for i in range(STAT_USERID_LIMIT + 1)],
                 1700000000, 1700000000 + 86400)
    # 跨度 31 天 → 抛错
    expect_raise("跨度 31 天", ["u1"], 1700000000, 1700000000 + 31 * 86400)
    # end <= start → 抛错
    expect_raise("end<=start", ["u1"], 1700086400, 1700000000)
    # 空 userids → 抛错
    expect_raise("空 userids", [], 1700000000, 1700086400)
    # 非数字时间戳 → 抛错
    expect_raise("非秒级时间戳", ["u1"], "abc", 1700086400)
    # 全部前置拦截：stub 零出站
    assert not stub.requests, f"前置校验失败不应出站: {len(stub.requests)} 次"

    # 正常请求出站：请求体结构（userid/start_time/end_time + partyid）
    stub2 = StubHttpClient({"errcode": 0, "behavior_data": [{"userid": "u1", "new_contact_cnt": 3}]})
    from wecom_client.statistics import StatisticsClient as _SC

    client2 = _SC(1, "qa_corp_w8", SECRET_CONTACT,
                  http_client=stub2, store=StubTokenStore())
    resp = run_async(client2.get_user_behavior_data(["u1"], 1700000000, 1700086400,
                                                    partyids=[3, 5]))
    assert resp["behavior_data"][0]["new_contact_cnt"] == 3
    assert len(stub2.requests) == 1, "合法请求应恰好出站一次"
    _, url, params, body = stub2.requests[0]
    assert "get_user_behavior_data" in url
    assert body["userid"] == ["u1"] and body["start_time"] == 1700000000 \
        and body["end_time"] == 1700086400 and body["partyid"] == [3, 5], \
        f"请求体异常: {body}"
    # behavior_data 脏数据归一：非列表 → 空列表
    client3, stub3 = _stat_client({"errcode": 0, "behavior_data": "bad"})
    resp3 = run_async(client3.get_user_behavior_data(["u1"], 1700000000, 1700086400))
    assert resp3["behavior_data"] == [], resp3
    # token 注入（contact scope 出站参数）
    assert params.get("access_token") == "stub_token_w8", "contact scope token 未注入"


# ===========================================================================
# 自建 mock 企微 HTTP 服务
# ===========================================================================
class MockWeCom8:
    """本地 mock 企微：可编程白名单/行为数据/失败注入/延迟/调用记录。

    - follow_users: [{"userid": ...}]
    - fail_follow: get_follow_user_list 持续 500（任务失败路径）
    - behavior: {"YYYY-MM-DD": [item, ...]} 按窗口起点日期返回
    - fail_behavior_calls: 行为接口按调用序号（1-based）500 注入（批失败 partial）
    - behavior_delay: 行为接口响应延迟秒数（409 防重用）
    - behavior_calls: [(seq, n_userids, start_ts, end_ts)]
    """

    def __init__(self):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.lock = threading.Lock()
        self.follow_users = []
        self.fail_follow = False
        self.behavior = {}
        self.fail_behavior_calls = set()
        self.behavior_delay = 0.0
        self.behavior_calls = []
        self._seq = 0
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send(self, payload, status=200):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _token_ok(self):
                q = parse_qs(urlparse(self.path).query)
                return q.get("access_token", [""])[0] == MOCK_TOKEN

            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path == "/cgi-bin/gettoken":
                    self._send({"errcode": 0, "errmsg": "ok", "access_token": MOCK_TOKEN})
                    return
                if not self._token_ok():
                    self._send({"errcode": 40014, "errmsg": "invalid access_token"})
                    return
                if parsed.path == "/cgi-bin/externalcontact/get_follow_user_list":
                    with server.lock:
                        if server.fail_follow:
                            self._send({"errcode": -1, "errmsg": "mock internal error"}, status=500)
                            return
                        users = list(server.follow_users)
                    self._send({"errcode": 0, "errmsg": "ok", "follow_user": users})
                else:
                    self._send({"errcode": 404, "errmsg": "no such api"})

            def do_POST(self):
                parsed = urlparse(self.path)
                if not self._token_ok():
                    self._send({"errcode": 40014, "errmsg": "invalid access_token"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if parsed.path == "/cgi-bin/externalcontact/get_user_behavior_data":
                    with server.lock:
                        server._seq += 1
                        seq = server._seq
                        server.behavior_calls.append(
                            (seq, len(body.get("userid") or []),
                             int(body.get("start_time") or 0), int(body.get("end_time") or 0)))
                        fail = seq in server.fail_behavior_calls
                        delay = server.behavior_delay
                        if delay:
                            time.sleep(delay)
                        if fail:
                            self._send({"errcode": -1, "errmsg": "mock batch fail"}, status=500)
                            return
                        start_ts = int(body.get("start_time") or 0)
                        d = datetime.fromtimestamp(start_ts).date().isoformat()
                        uids = set(body.get("userid") or [])
                        items = [x for x in server.behavior.get(d, [])
                                 if x.get("userid") in uids]
                    self._send({"errcode": 0, "errmsg": "ok", "behavior_data": items})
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

    def set_behavior(self, day: date, items):
        with self.lock:
            self.behavior[day.isoformat()] = list(items)


# ===========================================================================
# E2E：服务子进程（独立库 + 空闲端口 + mock 企微）
# ===========================================================================
def start_server(wecom_base: str):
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
        "SCRM_SYNC_RETRY_BASE": "0.05",
        "SCRM_SYNC_RETRY_MAX": "1",
        "SCRM_WECOM_API_BASE": wecom_base,
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "w8_indep_server.log"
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
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    if not ready:
        proc.terminate()
        raise RuntimeError("服务启动超时")
    return proc, base, log_path


def stop_server(proc):
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        proc.kill()


# ===========================================================================
# seed：组织 + 成员 + 客户/跟进（含快照解除行）+ 历史统计直插
# ===========================================================================
SEED_DEPTS = [
    # (local_id, wecom_id, parent_local, is_store, name)
    (1, 1, None, 0, "总部"),
    (3, 301, 1, 1, "门店甲"),
    (5, 311, 1, 1, "门店乙"),
    (7, 317, 3, 0, "甲子部门"),
    (9, 309, 1, 0, "职能部门"),
]
SEED_MEMBERS = [
    ("qa8_a", "成员甲A", [3]),
    ("qa8_b", "成员甲B", [7]),       # 子部门 → 上溯门店甲
    ("qa8_c", "成员乙C", [5]),
    ("qa8_d", "成员D", [9]),         # 非门店 → NULL
    ("qa8_e", "成员E", [3, 5]),      # 跨店 → 升序首个解析成功=门店甲
    ("qa8_f", "成员乙F", [5]),
    ("qa8_g", "成员G", [9]),
]
# (ext_id, name, follower, status, sync_time)
SEED_FOLLOWS = [
    ("wm8_1", "客户一", "qa8_a", 1, None),
    ("wm8_2", "客户二", "qa8_a", 1, None),
    ("wm8_3", "客户三", "qa8_a", 1, None),
    ("wm8_4", "客户四", "qa8_b", 1, None),
    ("wm8_5", "客户五", "qa8_c", 1, None),
    ("wm8_6", "客户六", "qa8_c", 1, None),
    ("wm8_7", "流失客户甲", "qa8_c", 0, f"{D1.isoformat()} 10:00:00"),
    ("wm8_8", "流失客户乙", "qa8_a", 0, f"{D0.isoformat()} 09:00:00"),
    ("wm8_9", "流失客户丙", "qa8_f", 0, f"{D0.isoformat()} 11:00:00"),
]
# 历史统计直插：(stat_date, userid, store, new, neg, chat, msg, reply, avg_rt)
SEED_STATS = [
    (D1, "qa8_a", 3, 10, 2, 8, 40, 85.0, 70),
    (D1, "qa8_b", 3, 4, 1, 3, 15, 75.0, 55),
    (D1, "qa8_c", 5, 0, 6, 5, 25, None, 130),
    (D1, "qa8_e", 3, 1, 1, 1, 1, 65.0, 100),
    (D2, "qa8_c", 5, 0, 3, 2, 12, None, 110),
    (D2, "qa8_e", 3, 1, 1, 0, 0, 60.0, None),
    (D3, "qa8_a", 3, 2, 0, 1, 5, 88.0, 50),
    (D3, "qa8_c", 5, 0, 2, 1, 8, None, 140),
    (D4, "qa8_c", 5, 1, 1, 0, 3, None, 125),
]
# D0（今日）mock 行为数据：六指标（含 0 值/缺字段）
BEHAVIOR_D0 = [
    {"userid": "qa8_a", "new_contact_cnt": 5, "negative_feedback_cnt": 1,
     "chat_cnt": 10, "message_cnt": 50, "reply_percentage": 90.0, "avg_reply_time": 60},
    {"userid": "qa8_b", "new_contact_cnt": 3, "negative_feedback_cnt": 0,
     "chat_cnt": 4, "message_cnt": 20, "reply_percentage": 80.0},  # 缺 avg_reply_time
    {"userid": "qa8_c", "new_contact_cnt": 2, "negative_feedback_cnt": 4,
     "chat_cnt": 6, "message_cnt": 30, "avg_reply_time": 120},     # 缺 reply_percentage
    {"userid": "qa8_d", "new_contact_cnt": 0, "negative_feedback_cnt": 0,
     "chat_cnt": 0, "message_cnt": 0, "reply_percentage": 0.0},    # 全 0 + 无 avg
    {"userid": "qa8_e", "new_contact_cnt": 1, "negative_feedback_cnt": 2,
     "chat_cnt": 2, "message_cnt": 2, "reply_percentage": 70.0, "avg_reply_time": 90},
]
BEHAVIOR_D5 = [  # 补拉历史日
    {"userid": "qa8_f", "new_contact_cnt": 2, "negative_feedback_cnt": 1,
     "chat_cnt": 0, "message_cnt": 0, "reply_percentage": 50.0, "avg_reply_time": 80},
]


def seed_all():
    """直插组织/成员/客户/跟进（含解除行）/历史统计；不触外网。"""
    from tests._qa_db_hook import qa_execute
    db_url = _db_url()

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=db_url)

    for lid, wid, parent, is_store, name in SEED_DEPTS:
        _ex(
            "INSERT INTO wecom_department (id,wecom_dept_id,name,parent_id,wecom_parent_id,"
            "order_no,is_store,store_name,status,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,?,0,?,?,1,'qa',?,'qa',?,0)",
            (lid, wid, name, parent, wid, is_store, name, TODAY, TODAY))
    for userid, name, depts in SEED_MEMBERS:
        _ex(
            "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,"
            "is_leader,status,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,NULL,?,NULL,0,1,'qa',?,'qa',?,0)",
            (userid, name, depts[0], TODAY, TODAY))
        for dep in depts:
            _ex(
                "INSERT INTO wecom_member_dept (member_id,department_id) VALUES "
                "((SELECT id FROM wecom_member WHERE wecom_userid=?), ?)", (userid, dep))
    for ext_id, name, follower, status, sync_ts in SEED_FOLLOWS:
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,type,corp_name,add_way,status,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,NULL,1,1,'qa',?,'qa',?,0)",
            (ext_id, name, TODAY, TODAY))
        st = 1 if status == 1 else 0
        # 列 17：customer_id, external_userid, member_id, wecom_userid, follow_state,
        # add_way, add_time, wecom_remark, oper_userid, tag_ids, status, sync_time,
        # creator, create_time, updater, update_time, deleted
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,"
            "wecom_userid,follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,"
            "status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,"
            "(SELECT id FROM wecom_member WHERE wecom_userid=?),?,'0',1,?,NULL,'qa_op',"
            "'[]',?,?,?,?,?,?,0)",
            (ext_id, ext_id, follower, follower, TODAY,
             st, sync_ts or TODAY, "qa", TODAY, "qa", TODAY))
    for stat_date, userid, store, new, neg, chat, msg, reply, avg_rt in SEED_STATS:
        _ex(
            "INSERT INTO wecom_stat_daily (stat_date,member_userid,store_dept_id,"
            "new_contact_cnt,negative_feedback_cnt,chat_cnt,message_cnt,reply_percentage,"
            "avg_reply_time,creator,updater,deleted)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
            (stat_date.isoformat(), userid, store, new, neg, chat, msg, reply, avg_rt,
             "qa", "qa"))


def seed_invalid_metric_rule():
    """直插 metric 非白名单的启用规则（R5）：评估异常不反噬其余规则。"""
    from tests._qa_db_hook import qa_execute
    qa_execute(
        "INSERT INTO wecom_alert_rule (rule_name,metric,dimension,threshold,compare,"
        "stat_period,status,creator,updater,deleted)"
        " VALUES ('R5毒规则','invalid_metric','store',1,'>=','day',1,'qa','qa',0)",
        db_url=_db_url())


# ===========================================================================
# 同步触发 + 等待终态
# ===========================================================================
def _trigger_stats(base, token, stat_date=None, expect_code=200):
    params = {"stat_date": stat_date.isoformat()} if stat_date else None
    r = call("POST", f"{SYNC_BASE}/stats", base, token=token, params=params)
    assert r.status_code == expect_code, \
        f"触发统计同步应 {expect_code}（实际 {r.status_code}）: {r.text[:200]}"
    return r


def _wait_task(base, token, task_id, statuses=("success",), timeout=30.0, desc=""):
    def check():
        r = call("GET", f"{SYNC_BASE}/tasks/{task_id}", base, token=token)
        return r.status_code == 200 and r.json()["status"] in statuses
    _wait(check, timeout=timeout, desc=f"任务 #{task_id} → {statuses} {desc}")
    return call("GET", f"{SYNC_BASE}/tasks/{task_id}", base, token=token).json()


def trigger_and_wait(base, token, stat_date=None, statuses=("success",)):
    r = _trigger_stats(base, token, stat_date=stat_date)
    task_id = r.json()["task_id"]
    return _wait_task(base, token, task_id, statuses)


# ===========================================================================
# E2E-1：统计同步链路
# ===========================================================================
def e2e_sync_chain(base, toks, mock):
    admin = toks["admin"]
    mock.set_behavior(D0, BEHAVIOR_D0)

    # ---- ① 今日同步：success + 六指标 + 门店上溯三态 ----
    task = trigger_and_wait(base, admin)
    assert task["status"] == "success", f"任务状态异常: {task['status']} {task['remark']}"
    assert task["total"] == 5 and task["success"] == 5, \
        f"落库计数异常: total={task['total']} success={task['success']}"
    # stat_date 双库返回类型不同：sqlite=字符串，MySQL(DATE)=datetime.date → 统一归一化为字符串
    rows = {(u, _ds(d)): (s, new, neg, chat, msg, reply, avg_rt) for u, d, s, new, neg, chat, msg, reply, avg_rt
            in _q("SELECT member_userid,stat_date,store_dept_id,new_contact_cnt,negative_feedback_cnt,"
                  "chat_cnt,message_cnt,reply_percentage,avg_reply_time FROM wecom_stat_daily "
                  "WHERE stat_date=?", (D0.isoformat(),))}
    assert len(rows) == 5, f"D0 应落库 5 行: {len(rows)}"
    exp = {
        "qa8_a": (3, 5, 1, 10, 50, 90.0, 60),
        "qa8_b": (3, 3, 0, 4, 20, 80.0, None),   # 子部门 → 上溯门店甲
        "qa8_c": (5, 2, 4, 6, 30, None, 120),
        "qa8_d": (None, 0, 0, 0, 0, 0.0, None),  # 非门店 → NULL
        "qa8_e": (3, 1, 2, 2, 2, 70.0, 90),      # 跨店 → 升序首店甲
    }
    for uid, want in exp.items():
        got = rows.get((uid, D0.isoformat()))
        assert got is not None, f"{uid} D0 行缺失"
        for label, w, g in zip(("store", "new", "neg", "chat", "msg", "reply", "avg"),
                               want, got):
            assert g == w, f"{uid}.{label}: 期望 {w}，实际 {g}（手算对照失败）"

    # ---- ② 幂等重跑：行数不翻倍（uk upsert） ----
    trigger_and_wait(base, admin)
    assert _q("SELECT COUNT(*) FROM wecom_stat_daily WHERE stat_date=?",
              (D0.isoformat(),))[0][0] == 5, "幂等重跑后 D0 行数翻倍"

    # ---- ③ 补拉历史 D-5：落库 + 幂等 + 窗口时间戳（当日起止） ----
    mock.set_behavior(D5, BEHAVIOR_D5)
    task = trigger_and_wait(base, admin, stat_date=D5)
    assert task["status"] == "success"
    assert _q("SELECT COUNT(*) FROM wecom_stat_daily WHERE stat_date=?",
              (D5.isoformat(),))[0][0] == 1, "D-5 补拉应落库 1 行"
    row = _q("SELECT store_dept_id,new_contact_cnt,negative_feedback_cnt,reply_percentage,"
             "avg_reply_time FROM wecom_stat_daily WHERE stat_date=? AND member_userid='qa8_f'",
             (D5.isoformat(),))[0]
    assert row == (5, 2, 1, 50.0, 80), f"D-5 行数据异常: {row}"
    # 窗口 = D-5 0点 → 次日0点（跨度 86400s）
    d5_calls = [c for c in mock.behavior_calls
                if datetime.fromtimestamp(c[2]).date() == D5]
    assert len(d5_calls) >= 1 and all(c[3] - c[2] == 86400 for c in d5_calls), \
        f"补拉窗口时间戳异常: {d5_calls}"
    trigger_and_wait(base, admin, stat_date=D5)  # 补拉幂等
    assert _q("SELECT COUNT(*) FROM wecom_stat_daily WHERE stat_date=?",
              (D5.isoformat(),))[0][0] == 1, "补拉幂等失败（行翻倍）"

    # ---- ④ 空白名单 → success（白名单为空） ----
    with mock.lock:
        mock.follow_users, backup = [], mock.follow_users
    task = trigger_and_wait(base, admin, statuses=("success",))
    assert "白名单为空" in (task["remark"] or ""), f"空白名单 remark 异常: {task['remark']}"
    with mock.lock:
        mock.follow_users = backup

    # ---- ⑤ 白名单拉取失败 → 任务 failed ----
    with mock.lock:
        mock.fail_follow = True
    task = trigger_and_wait(base, admin, statuses=("failed",))
    assert task["status"] == "failed", f"白名单失败应 failed: {task['status']}"
    with mock.lock:
        mock.fail_follow = False

    # 恢复白名单
    _set_whitelist(mock, ["qa8_a", "qa8_b", "qa8_c", "qa8_d", "qa8_e", "qa8_f"])


def _set_whitelist(mock, userids):
    with mock.lock:
        mock.follow_users = [{"userid": u} for u in userids]


# ===========================================================================
# E2E-2：数值复算（五端点 × 手算期望）
# =========================================================================>>
CALC_ROWS = []  # 数值复算对照表（打印进报告）


def _calc(item, expected, actual):
    ok = expected == actual
    CALC_ROWS.append(f"{'✓' if ok else '✗'} {item}: 期望 {expected} | 实测 {actual}")
    return ok


def e2e_value_recalc(base, toks, mock):
    admin = toks["admin"]
    ok_all = True

    # ---- overview（days=7：D-6..D0，不含 D-5）----
    ov = call("GET", f"{STATS_BASE}/overview?days=7", base, token=admin).json()
    ok_all &= _calc("overview.customer_total", 6, ov["customer_total"])
    ok_all &= _calc("overview.today_new", 11, ov["today_new"])
    ok_all &= _calc("overview.today_loss", 7, ov["today_loss"])
    ok_all &= _calc("overview.total_loss", 25, ov["total_loss"])
    ok_all &= _calc("overview.mom_new", -26.7, ov["mom_new"])
    ok_all &= _calc("overview.mom_loss", -30.0, ov["mom_loss"])
    ok_all &= _calc("overview.trend_new[7天(含D-5补拉)]", [0, 2, 1, 2, 1, 15, 11], ov["trend_new"])
    ok_all &= _calc("overview.trend_loss[7天(含D-5补拉)]", [0, 1, 1, 2, 4, 10, 7], ov["trend_loss"])
    assert ov["trend_dates"][0] == (D0 - timedelta(days=6)).isoformat()
    assert ov["trend_dates"][-1] == D0.isoformat()
    assert ok_all, "overview 数值复算失败（详见对照表）"

    # ---- trend（days=7 逐点 + 环比；days=10 含补拉 D-5）----
    tr = call("GET", f"{STATS_BASE}/trend?days=7", base, token=admin).json()
    pts = tr["points"]
    assert len(pts) == 7
    # 日期序列 + 值序列
    assert [p["stat_date"] for p in pts] == \
        [(D0 - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    assert [p["new_contact_cnt"] for p in pts] == [0, 2, 1, 2, 1, 15, 11], \
        f"trend new 序列异常: {[p['new_contact_cnt'] for p in pts]}"
    assert [p["negative_feedback_cnt"] for p in pts] == [0, 1, 1, 2, 4, 10, 7]
    # 环比：昨 0 今>0 → None；昨 0 今 0 → 0.0
    mom_new_exp = [0.0, None, -50.0, 100.0, -50.0, 1400.0, -26.7]
    mom_loss_exp = [0.0, None, 0.0, 100.0, 100.0, 150.0, -30.0]
    ok_mom = [p["mom_new"] for p in pts] == mom_new_exp and \
        [p["mom_loss"] for p in pts] == mom_loss_exp
    ok_all &= _calc("trend.mom_new 序列(含 None 口径)", mom_new_exp, [p["mom_new"] for p in pts])
    _calc("trend.mom_loss 序列", mom_loss_exp, [p["mom_loss"] for p in pts])
    assert ok_mom, "trend 环比口径复算失败"
    tr10 = call("GET", f"{STATS_BASE}/trend?days=10", base, token=admin).json()
    d5pt = [p for p in tr10["points"] if p["stat_date"] == D5.isoformat()]
    assert d5pt and d5pt[0]["new_contact_cnt"] == 2 and d5pt[0]["negative_feedback_cnt"] == 1, \
        f"补拉 D-5 未出现在趋势: {d5pt}"

    # ---- store-loss ----
    sl = call("GET", f"{STATS_BASE}/store-loss", base, token=admin).json()
    items = {it["store_dept_id"]: it for it in sl["items"]}
    ok_all &= _calc("store-loss 门店集合", [3, 5], sorted(items))
    a = items.get(3, {})
    ok_all &= _calc("甲.today_new", 9, a.get("today_new"))
    ok_all &= _calc("甲.today_loss", 3, a.get("today_loss"))
    ok_all &= _calc("甲.total_loss", 8, a.get("total_loss"))
    ok_all &= _calc("甲.mom_loss", -25.0, a.get("mom_loss"))
    b = items.get(5, {})
    ok_all &= _calc("乙.today_new", 2, b.get("today_new"))
    ok_all &= _calc("乙.today_loss", 4, b.get("today_loss"))
    ok_all &= _calc("乙.total_loss", 17, b.get("total_loss"))
    ok_all &= _calc("乙.mom_loss", -33.3, b.get("mom_loss"))
    assert ok_all, "store-loss 数值复算失败"

    # ---- member-rank（三种排序 + 全列 + NULL 不污染）----
    mr = call("GET", f"{STATS_BASE}/member-rank?page=1&page_size=10", base, token=admin).json()
    assert mr["total"] == 6, f"排行成员数异常: {mr['total']}"
    rows = {it["member_userid"]: it for it in mr["items"]}
    # new 排序（默认）：[a17, b7, c3, e3, f2, d0]（同分 userid 升序）
    assert [it["member_userid"] for it in mr["items"]] == \
        ["qa8_a", "qa8_b", "qa8_c", "qa8_e", "qa8_f", "qa8_d"], \
        f"new 排序异常: {[it['member_userid'] for it in mr['items']]}"
    ok_all &= _calc("rank qa8_a(new/neg/chat/msg/reply/avg_rt)",
                    (17, 3, 19, 95, 87.67, 60),
                    (rows["qa8_a"]["new_contact_cnt"], rows["qa8_a"]["negative_feedback_cnt"],
                     rows["qa8_a"]["chat_cnt"], rows["qa8_a"]["message_cnt"],
                     rows["qa8_a"]["reply_percentage"], rows["qa8_a"]["avg_reply_time"]))
    ok_all &= _calc("rank qa8_b avg_rt(NULL 不污染)", 55, rows["qa8_b"]["avg_reply_time"])
    ok_all &= _calc("rank qa8_c reply=None", None, rows["qa8_c"]["reply_percentage"])
    ok_all &= _calc("rank qa8_c(avg_rt=125)", 125, rows["qa8_c"]["avg_reply_time"])
    ok_all &= _calc("rank qa8_d avg_rt=None(自修点②)", None, rows["qa8_d"]["avg_reply_time"])
    ok_all &= _calc("rank qa8_d reply=0.0", 0.0, rows["qa8_d"]["reply_percentage"])
    ok_all &= _calc("rank qa8_e(new/neg)", (3, 4),
                    (rows["qa8_e"]["new_contact_cnt"], rows["qa8_e"]["negative_feedback_cnt"]))
    ok_all &= _calc("rank qa8_f(new/neg)", (2, 1),
                    (rows["qa8_f"]["new_contact_cnt"], rows["qa8_f"]["negative_feedback_cnt"]))
    # negative_feedback 排序
    mr2 = call("GET", f"{STATS_BASE}/member-rank?order_by=negative_feedback&page=1&page_size=10",
               base, token=admin).json()
    assert [it["member_userid"] for it in mr2["items"]] == \
        ["qa8_c", "qa8_e", "qa8_a", "qa8_b", "qa8_f", "qa8_d"], \
        f"neg 排序异常: {[it['member_userid'] for it in mr2['items']]}"
    # reply 排序（nullslast）
    mr3 = call("GET", f"{STATS_BASE}/member-rank?order_by=reply&page=1&page_size=10",
               base, token=admin).json()
    assert [it["member_userid"] for it in mr3["items"]] == \
        ["qa8_a", "qa8_b", "qa8_e", "qa8_f", "qa8_d", "qa8_c"], \
        f"reply 排序异常: {[it['member_userid'] for it in mr3['items']]}"
    # 分页
    mr4 = call("GET", f"{STATS_BASE}/member-rank?page=2&page_size=2", base, token=admin).json()
    assert mr4["total"] == 6 and len(mr4["items"]) == 2
    assert ok_all, "member-rank 数值复算失败"


# ===========================================================================
# E2E-3：预警引擎语义
# ===========================================================================
def _rule_body(name, metric, dimension, threshold, period="day", n=None,
               notify=None, status=1, compare=">=", scope=None):
    return {
        "rule_name": name, "metric": metric, "dimension": dimension,
        "threshold": threshold, "compare": compare, "stat_period": period,
        "stat_period_n": n, "notify_targets": notify or [], "status": status,
        "scope": scope,
    }


def _create_rule(base, token, body):
    r = call("POST", RULES_BASE, base, token=token, json_body=body)
    assert r.status_code == 200, f"创建规则失败: {r.status_code} {r.text[:200]}"
    return r.json()["id"]


def _evaluate(base, token, stat_date=None):
    params = {"stat_date": stat_date.isoformat()} if stat_date else None
    r = call("POST", f"{RULES_BASE}/evaluate", base, token=token, params=params)
    assert r.status_code == 200, f"评估失败: {r.status_code} {r.text[:200]}"
    return r.json()


def _rec_count(rule_id):
    return _q("SELECT COUNT(*) FROM wecom_alert_record WHERE alert_rule_id=?",
              (rule_id,))[0][0]


def e2e_alert_engine(base, toks, mock):
    admin = toks["admin"]
    seed_invalid_metric_rule()  # R5：invalid metric（评估异常不反噬）

    # ---- 规则创建 ----
    r1 = _create_rule(base, admin, _rule_body("R1日拉黑店", "negative_feedback", "store",
                                              4, notify=["admin", "self_a"]))
    r2 = _create_rule(base, admin, _rule_body("R2三日拉黑店", "negative_feedback", "store",
                                              11, period="n_days", n=3, notify=["admin"]))
    r3 = _create_rule(base, admin, _rule_body("R3停用日拉黑店", "negative_feedback", "store",
                                              4, notify=["admin"], status=0))  # 停用
    r4 = _create_rule(base, admin, _rule_body("R4日拉黑人", "negative_feedback", "member",
                                              2, notify=["admin", "viewer1"]))
    r6 = _create_rule(base, admin, _rule_body("R6日新增店", "new_contact", "store",
                                              9, notify=["*"]))
    toks["_rules"] = {"r2": r2, "r3": r3, "r4": r4, "r6": r6}
    # n_days 缺 n → 422
    r = call("POST", RULES_BASE, base, token=admin,
             json_body=_rule_body("坏规则", "new_contact", "store", 1, period="n_days"))
    assert r.status_code == 422, f"n_days 缺 n 应 422: {r.status_code}"
    # 规则创建/更新权限：ops_specialist 403
    r = call("POST", RULES_BASE, base, token=toks["self_a"],
             json_body=_rule_body("越权规则", "new_contact", "store", 1))
    assert r.status_code == 403, f"无 config 权限创建规则应 403: {r.status_code}"

    # ---- 首轮评估（D0）----
    # 手算：R1 门店乙 4≥4 ✓；R2 门店乙 13≥11 ✓；R4 qa8_c 4 / qa8_e 2 ✓✓；R6 门店甲 9≥9 ✓ → 5 条
    ev = _evaluate(base, admin)
    assert ev["created"] == 5, f"D0 首轮应新增 5 条（实际 {ev['created']}）"
    # 命中明细（hit_value/dimension_key/period_key/hit_date；hit_date 归一化字符串）
    rec1 = [(v, k, p, _ds(d)) for v, k, p, d in _q(
        "SELECT hit_value,dimension_key,period_key,hit_date FROM wecom_alert_record "
        "WHERE alert_rule_id=? AND dimension_key='5'", (r1,))]
    assert rec1 == [(4, "5", "day", D0.isoformat())], f"R1 命中明细异常: {rec1}"
    rec2 = [(v, k, p, _ds(d)) for v, k, p, d in _q(
        "SELECT hit_value,dimension_key,period_key,hit_date FROM wecom_alert_record "
        "WHERE alert_rule_id=?", (r2,))]
    assert rec2 == [(13, "5", "n_days:3", D0.isoformat())], \
        f"R2 命中明细（n_days 窗口终点=统计日）异常: {rec2}"
    rec4 = {row[1]: row[0] for row in _q(
        "SELECT hit_value,dimension_key FROM wecom_alert_record WHERE alert_rule_id=?", (r4,))}
    assert rec4 == {"qa8_c": 4, "qa8_e": 2}, f"R4 命中明细异常: {rec4}"
    rec6 = _q("SELECT hit_value,dimension_key FROM wecom_alert_record WHERE alert_rule_id=?",
              (r6,))
    assert rec6 == [(9, "3")], f"R6 命中明细异常: {rec6}"

    # ---- 同周期去重：再评估 → 0 新增，总数不变 ----
    total_before = _q("SELECT COUNT(*) FROM wecom_alert_record")[0][0]
    ev2 = _evaluate(base, admin)
    assert ev2["created"] == 0, f"同周期二次评估应 0 新增（实际 {ev2['created']}）"
    assert _q("SELECT COUNT(*) FROM wecom_alert_record")[0][0] == total_before, "去重失败（总数变化）"

    # ---- 停用规则不评估（R3 与 R1 同参，从未产生记录）----
    assert _rec_count(r3) == 0, "停用规则产生了记录"
    assert _rec_count(r1) == 1, "启用对照规则未产生记录（停用对照失效）"
    # invalid metric 规则（R5）异常不反噬：无记录且其余规则正常
    r5_id = _q("SELECT id FROM wecom_alert_rule WHERE rule_name='R5毒规则'")[0][0]
    assert _rec_count(r5_id) == 0

    # ---- 跨日/跨窗口滑动 → 新记录（evaluate stat_date=D-1）----
    # 手算 D-1：R1 门店乙 6≥4 ✓ + 门店甲 4≥4 ✓（D-1 甲=a2+b1+e1）；R2 窗口 D-3..D-1
    #           门店乙 2+6+3=11≥11 ✓（hit_date=D-1）；R4 qa8_c 6 / qa8_a 2 ✓✓；
    #           R6 门店甲 15≥9 ✓ → 6 条
    ev3 = _evaluate(base, admin, stat_date=D1)
    assert ev3["created"] == 6, f"D-1 评估应新增 6 条（实际 {ev3['created']}）"
    rec2_d1 = [(v, _ds(d)) for v, d in _q(
        "SELECT hit_value,hit_date FROM wecom_alert_record WHERE alert_rule_id=? "
        "AND hit_date=?", (r2, D1.isoformat()))]
    assert rec2_d1 == [(11, D1.isoformat())], \
        f"R2 D-1 窗口命中异常（窗口终点=统计日口径）: {rec2_d1}"
    assert _rec_count(r1) == 3 and _rec_count(r4) == 4, \
        f"跨日新记录异常: R1={_rec_count(r1)} R4={_rec_count(r4)}"
    rec1_d1 = {row[1]: row[0] for row in _q(
        "SELECT hit_value,dimension_key FROM wecom_alert_record "
        "WHERE alert_rule_id=? AND hit_date=?", (r1, D1.isoformat()))}
    assert rec1_d1 == {"5": 6, "3": 4}, f"R1 D-1 命中明细异常: {rec1_d1}"

    # ---- 快照可读：删除 R1 后记录仍在且快照字段完整 ----
    r = call("DELETE", f"{RULES_BASE}/{r1}", base, token=admin)
    assert r.status_code == 200
    recs = call("GET", f"{ALERTS_BASE}?rule_id={r1}&page=1&page_size=10",
                base, token=admin).json()
    assert recs["total"] == 3, f"删除规则后记录应保留: {recs['total']}"
    item = recs["items"][0]
    assert item["rule_name"] == "R1日拉黑店" and item["metric"] == "negative_feedback" \
        and item["threshold"] == 4, f"快照字段异常: {item}"
    # 删除后 404（更新/再删）
    r = call("PUT", f"{RULES_BASE}/{r1}", base, token=admin,
             json_body=_rule_body("改名", "negative_feedback", "store", 4))
    assert r.status_code == 404
    # 再评估无异常、无 R1 新记录（已删除）
    ev4 = _evaluate(base, admin)
    assert ev4["created"] == 0
    toks["_rules"]["r5"] = r5_id


# ===========================================================================
# E2E-4：finally 钩子（同步落库后自动评估；partial 路径也评估）
# ===========================================================================
def e2e_finally_hook(base, toks, mock):
    admin = toks["admin"]
    rules = toks["_rules"]
    r4 = rules["r4"]

    # ---- 正常路径：改 D0 数据（qa8_b neg 0→3）触发同步 → 无手动 evaluate → 记录自动出现 ----
    mock.set_behavior(D0, BEHAVIOR_D0 + [])
    beh = [dict(x) for x in BEHAVIOR_D0]
    for x in beh:
        if x["userid"] == "qa8_b":
            x["negative_feedback_cnt"] = 3  # R4(member≥2) 新命中
    mock.set_behavior(D0, beh)
    n_r4_before = _rec_count(r4)
    task = trigger_and_wait(base, admin)
    assert task["status"] == "success"
    _wait(lambda: _rec_count(r4) == n_r4_before + 1, timeout=12,
          desc="finally 钩子自动评估（qa8_b 命中 R4）")
    rec = _q("SELECT hit_value FROM wecom_alert_record WHERE alert_rule_id=? "
             "AND dimension_key='qa8_b'", (r4,))
    assert rec == [(3,)], f"qa8_b 命中值异常: {rec}"

    # ---- partial 路径：批 2 失败 → 任务 partial 且评估仍执行 ----
    # 白名单 101：批 1 = [qa8_g + p000..p098]（qa8_g 有数据），批 2 = [p099] 500 → partial
    beh2 = [dict(x) for x in beh]
    beh2.append({"userid": "qa8_g", "new_contact_cnt": 1, "negative_feedback_cnt": 5,
                 "chat_cnt": 0, "message_cnt": 0})  # R4(member≥2) 命中 qa8_g=5
    mock.set_behavior(D0, beh2)
    _set_whitelist(mock, ["qa8_g"] + [f"qa8_p{i:03d}" for i in range(100)])
    with mock.lock:
        mock.fail_behavior_calls = {2}  # 第 2 次行为接口调用 500（批 2 = p099）
        mock.behavior_calls = []
        mock._seq = 0
    r = _trigger_stats(base, admin)
    task_id = r.json()["task_id"]
    task = _wait_task(base, admin, task_id, statuses=("partial",))
    assert task["status"] == "partial", \
        f"批 2 失败 + 批 1 正常应 partial（自修点③批次级判定）: {task['status']} {task['remark']}"
    # 批 1 落库（qa8_g 行存在 = 其余批正常落库）
    assert _q("SELECT COUNT(*) FROM wecom_stat_daily WHERE stat_date=? AND member_userid='qa8_g'",
              (D0.isoformat(),))[0][0] == 1, "partial 时批 1 未落库"
    # 分批断言：2 次调用，批大小 100 + 1
    sizes = [c[1] for c in mock.behavior_calls]
    assert sizes == [100, 1], f"分批调用异常: {sizes}"
    with mock.lock:
        mock.fail_behavior_calls = set()
    # partial 后评估仍执行（qa8_g 命中 R4）
    _wait(lambda: _q("SELECT COUNT(*) FROM wecom_alert_record WHERE alert_rule_id=? "
                     "AND dimension_key='qa8_g'", (r4,))[0][0] == 1, timeout=12,
          desc="partial 路径 finally 评估（qa8_g 命中 R4）")

    # ---- 自修点③精确变体：单批失败 + 其余批成功但落库 0 行 → partial 而非 failed ----
    # （曾经按落库行数误判：0 行 + 1 批失败会被判 failed）
    _set_whitelist(mock, [f"qa8_p{i:03d}" for i in range(101)])  # 全部无行为数据成员
    with mock.lock:
        mock.fail_behavior_calls = {2}  # 批 2（p100）失败；批 1 = p000..p099 成功但 0 行
        mock.behavior_calls = []
        mock._seq = 0
    r = _trigger_stats(base, admin)
    task_id = r.json()["task_id"]
    task = _wait_task(base, admin, task_id, statuses=("partial",))
    assert task["status"] == "partial", \
        f"单批失败 + 其余批 0 行应 partial（自修点③精确变体）: {task['status']} {task['remark']}"
    with mock.lock:
        mock.fail_behavior_calls = set()
    # 恢复白名单
    _set_whitelist(mock, ["qa8_a", "qa8_b", "qa8_c", "qa8_d", "qa8_e", "qa8_f"])


# ===========================================================================
# E2E-5：预警记录行级 + 处理/重置/未读流转
# ===========================================================================
def e2e_alert_rowlevel(base, toks, mock):
    admin, self_a, viewer1, wmem_b, opsm = (toks["admin"], toks["self_a"],
                                            toks["viewer1"], toks["wmem_b"], toks["opsm"])
    # admin（配置权限）全量
    recs = call("GET", f"{ALERTS_BASE}?page=1&page_size=50", base, token=admin).json()
    assert recs["total"] >= 10, f"admin 应全量可见: {recs['total']}"
    assert recs["unread"] >= 1
    # self_a（alert:read 无 config）：仅通知对象含 self_a 的（R1 记录 notify=[admin, self_a]）
    recs_self = call("GET", f"{ALERTS_BASE}?page=1&page_size=50", base, token=self_a).json()
    r1_id = _q("SELECT id FROM wecom_alert_rule WHERE rule_name='R1日拉黑店'")[0][0]
    r1_recs = [it for it in recs_self["items"] if it["alert_rule_id"] == r1_id]
    r6_id = toks["_rules"]["r6"]
    r6_recs = [it for it in recs_self["items"] if it["alert_rule_id"] == r6_id]
    # R1（notify 含 self_a）3 条 + R6（'*' 全员）2 条
    assert recs_self["total"] == len(r1_recs) + len(r6_recs) == 5, \
        f"self_a 应仅见 R1(3)+R6*(2)=5 条: total={recs_self['total']}"
    # viewer1（'*' 全员 + 显式 viewer1）
    recs_v = call("GET", f"{ALERTS_BASE}?page=1&page_size=50", base, token=viewer1).json()
    assert recs_v["total"] >= 6, f"viewer1 应见 '*' 与显式通知记录: {recs_v['total']}"
    # wecom_member → 403
    r = call("GET", ALERTS_BASE, base, token=wmem_b)
    assert r.status_code == 403, f"wecom_member 应 403: {r.status_code}"

    # ---- 处理/重置/未读流转 ----
    first_unread = [it for it in recs["items"] if it["status"] == 0][0]
    rid = first_unread["id"]
    unread_before = recs["unread"]
    r = call("PUT", f"{ALERTS_BASE}/{rid}", base, token=opsm, json_body={"status": 1})
    assert r.status_code == 200, f"处理失败: {r.text[:150]}"
    body = r.json()
    assert body["status"] == 1 and body["handle_user"] == "opsm" and body["handle_time"]
    recs2 = call("GET", f"{ALERTS_BASE}?page=1&page_size=50", base, token=admin).json()
    assert recs2["unread"] == unread_before - 1, \
        f"处理后未读数应 -1: {unread_before} → {recs2['unread']}"
    # 重置 → 未读回来
    r = call("PUT", f"{ALERTS_BASE}/{rid}", base, token=opsm, json_body={"status": 0})
    assert r.status_code == 200
    assert r.json()["status"] == 0 and r.json()["handle_user"] is None
    recs3 = call("GET", f"{ALERTS_BASE}?page=1&page_size=50", base, token=admin).json()
    assert recs3["unread"] == unread_before, "重置后未读数未恢复"
    # 处理权限：viewer1（无 config）403
    r = call("PUT", f"{ALERTS_BASE}/{rid}", base, token=viewer1, json_body={"status": 1})
    assert r.status_code == 403
    # 不存在记录 → 404
    r = call("PUT", f"{ALERTS_BASE}/999999", base, token=admin, json_body={"status": 1})
    assert r.status_code == 404


# ===========================================================================
# E2E-6：统计五端点行级矩阵 + 下钻越权
# ===========================================================================
def e2e_stats_rowlevel(base, toks, mock):
    admin, self_a, dept_l, sub_m, viewer1, wmem_b = (toks["admin"], toks["self_a"],
                                                     toks["dept_l"], toks["sub_m"],
                                                     toks["viewer1"], toks["wmem_b"])
    ok_all = True

    # ---- SELF（self_a 绑 qa8_a）----
    ov = call("GET", f"{STATS_BASE}/overview?days=7", base, token=self_a).json()
    ok_all &= _calc("SELF.customer_total", 3, ov["customer_total"])
    ok_all &= _calc("SELF.today_new", 5, ov["today_new"])
    ok_all &= _calc("SELF.today_loss", 1, ov["today_loss"])
    ok_all &= _calc("SELF.total_loss", 3, ov["total_loss"])
    ok_all &= _calc("SELF.mom_new", -50.0, ov["mom_new"])
    sl = call("GET", f"{STATS_BASE}/store-loss", base, token=self_a).json()
    ok_all &= _calc("SELF.store-loss 门店集合", [3], [it["store_dept_id"] for it in sl["items"]])
    if sl["items"]:
        it = sl["items"][0]
        ok_all &= _calc("SELF 甲(new/loss/total/mom)", (5, 1, 3, -50.0),
                        (it["today_new"], it["today_loss"], it["total_loss"], it["mom_loss"]))
    mr = call("GET", f"{STATS_BASE}/member-rank?page=1&page_size=10", base, token=self_a).json()
    ok_all &= _calc("SELF rank 成员", ["qa8_a"], [it["member_userid"] for it in mr["items"]])
    assert ok_all, "SELF 档数值复算失败"

    # ---- DEPT（dept_l 绑部门 3：仅直挂成员 qa8_a/qa8_e；子部门 qa8_b 不可见=预期）----
    ov = call("GET", f"{STATS_BASE}/overview?days=7", base, token=dept_l).json()
    ok_all &= _calc("DEPT.today_new", 6, ov["today_new"])
    ok_all &= _calc("DEPT.today_loss", 3, ov["today_loss"])
    ok_all &= _calc("DEPT.total_loss", 7, ov["total_loss"])
    sl = call("GET", f"{STATS_BASE}/store-loss", base, token=dept_l).json()
    ok_all &= _calc("DEPT store-loss 门店", [3], [it["store_dept_id"] for it in sl["items"]])
    if sl["items"]:
        it = sl["items"][0]
        ok_all &= _calc("DEPT 甲(new/loss/total/mom)", (6, 3, 7, 0.0),
                        (it["today_new"], it["today_loss"], it["total_loss"], it["mom_loss"]))
    mr = call("GET", f"{STATS_BASE}/member-rank?page=1&page_size=10", base, token=dept_l).json()
    ok_all &= _calc("DEPT rank 成员（子部门 qa8_b 不可见）", ["qa8_a", "qa8_e"],
                    [it["member_userid"] for it in mr["items"]])
    assert ok_all, "DEPT 档数值复算失败（注意：子部门成员不可见是 W3 一致口径）"

    # ---- SUB（sub_m 根 1 全子树）= admin 值 ----
    ov = call("GET", f"{STATS_BASE}/overview?days=7", base, token=sub_m).json()
    ok_all &= _calc("SUB.today_new", 11, ov["today_new"])
    ok_all &= _calc("SUB.total_loss", 25, ov["total_loss"])
    sl = call("GET", f"{STATS_BASE}/store-loss", base, token=sub_m).json()
    ok_all &= _calc("SUB store-loss 门店", [3, 5], sorted(it["store_dept_id"] for it in sl["items"]))
    assert ok_all, "SUB 档数值复算失败"

    # ---- viewer（SELF 无绑定 → NONE 空集）+ wecom_member 403 ----
    ov = call("GET", f"{STATS_BASE}/overview?days=7", base, token=viewer1).json()
    ok_all &= _calc("viewer.customer_total", 0, ov["customer_total"])
    ok_all &= _calc("viewer.today_new", 0, ov["today_new"])
    sl = call("GET", f"{STATS_BASE}/store-loss", base, token=viewer1).json()
    ok_all &= _calc("viewer.store-loss items", [], sl["items"])
    mr = call("GET", f"{STATS_BASE}/member-rank", base, token=viewer1).json()
    ok_all &= _calc("viewer.rank items", [], mr["items"])
    assert ok_all, "viewer 空集口径失败"
    for path in ("overview", "trend", "store-loss", "member-rank", "loss-detail"):
        r = call("GET", f"{STATS_BASE}/{path}", base, token=wmem_b)
        assert r.status_code == 403, f"wecom_member /{path} 应 403: {r.status_code}"

    # ---- 趋势下钻越权（域外门店/成员 → 哨兵空）----
    tr = call("GET", f"{STATS_BASE}/trend?days=7&store_dept_id=5", base, token=self_a).json()
    assert all(p["new_contact_cnt"] == 0 and p["negative_feedback_cnt"] == 0
               for p in tr["points"]), "域外门店下钻应全 0（哨兵口径）"
    assert tr["store_dept_id"] == 5, "下钻参数应回显"
    tr = call("GET", f"{STATS_BASE}/trend?days=7&member_userid=qa8_c", base, token=self_a).json()
    assert all(p["new_contact_cnt"] == 0 for p in tr["points"]), "域外成员下钻应全 0"
    # 域内下钻正常（self_a 查门店 3 → qa8_a 行）
    tr = call("GET", f"{STATS_BASE}/trend?days=7&store_dept_id=3&member_userid=qa8_a",
              base, token=self_a).json()
    assert tr["points"][-1]["new_contact_cnt"] == 5, "域内下钻数值异常"
    # DEPT 档查门店 5（可见门店={3}）→ 空
    tr = call("GET", f"{STATS_BASE}/trend?days=7&store_dept_id=5", base, token=dept_l).json()
    assert all(p["new_contact_cnt"] == 0 for p in tr["points"]), "DEPT 域外门店应全 0"


# ===========================================================================
# E2E-7：loss-detail（快照解除口径 + 行级 + 筛选）
# ===========================================================================
def e2e_loss_detail(base, toks, mock):
    admin, self_a = toks["admin"], toks["self_a"]
    # admin：3 行解除，sync_time desc → [wm8_9(D0 11:00), wm8_8(D0 09:00), wm8_7(D-1 10:00)]
    ld = call("GET", f"{STATS_BASE}/loss-detail?page=1&page_size=10", base, token=admin).json()
    assert ld["total"] == 3, f"流失明细应 3 行: {ld['total']}"
    order = [it["external_userid"] for it in ld["items"]]
    assert order == ["wm8_9", "wm8_8", "wm8_7"], f"排序异常: {order}"
    it = [x for x in ld["items"] if x["external_userid"] == "wm8_7"][0]
    assert it["customer_name"] == "流失客户甲" and it["member_userid"] == "qa8_c" \
        and it["store_name"], f"明细字段异常: {it}"
    assert it["loss_type"] == "删除/拉黑"
    # keyword 命中
    ld = call("GET", f"{STATS_BASE}/loss-detail?keyword=甲", base, token=admin).json()
    assert ld["total"] == 1 and ld["items"][0]["customer_name"] == "流失客户甲", \
        f"keyword 应命中 1 行: {ld['total']}"
    # member 筛选
    ld = call("GET", f"{STATS_BASE}/loss-detail?member_userid=qa8_c", base, token=admin).json()
    assert ld["total"] == 1, f"member 筛选异常: {ld['total']}"
    # 日期范围（D-1 当天）
    ld = call("GET", f"{STATS_BASE}/loss-detail?loss_date_start={D1.isoformat()}"
              f"&loss_date_end={D1.isoformat()}", base, token=admin).json()
    assert ld["total"] == 1 and ld["items"][0]["external_userid"] == "wm8_7", \
        f"日期范围筛选异常: {ld['total']}"
    # 行级：self_a 仅见 qa8_a 解除的 wm8_8
    ld = call("GET", f"{STATS_BASE}/loss-detail?page=1&page_size=10", base, token=self_a).json()
    assert ld["total"] == 1 and ld["items"][0]["external_userid"] == "wm8_8", \
        f"SELF 档流失明细分页异常: {ld['total']}"
    # viewer1 空集
    ld = call("GET", f"{STATS_BASE}/loss-detail", base, token=toks["viewer1"]).json()
    assert ld["total"] == 0, "viewer（NONE）流失明细应空"
    # 域外 member 筛选（self_a 查 qa8_c）→ 空集
    ld = call("GET", f"{STATS_BASE}/loss-detail?member_userid=qa8_c", base, token=self_a).json()
    assert ld["total"] == 0, "域外成员筛选应空集"


# ===========================================================================
# E2E-8：触发端点（409 防重 + 权限 + 422）
# ===========================================================================
def e2e_trigger_endpoint(base, toks, mock):
    admin, wmem_b = toks["admin"], toks["wmem_b"]
    # wecom_member 无 trigger 权限 → 403
    r = call("POST", f"{SYNC_BASE}/stats", base, token=wmem_b)
    assert r.status_code == 403, f"wecom_member 触发应 403: {r.status_code}"
    # 非法 stat_date → 422
    r = call("POST", f"{SYNC_BASE}/stats?stat_date=not-a-date", base, token=admin)
    assert r.status_code == 422, f"非法 stat_date 应 422: {r.status_code}"
    # 409 防重：行为接口延迟 2s，running 中再触发
    with mock.lock:
        mock.behavior_delay = 2.0
    try:
        r1 = call("POST", f"{SYNC_BASE}/stats", base, token=admin)
        assert r1.status_code == 200
        task_id = r1.json()["task_id"]
        r2 = call("POST", f"{SYNC_BASE}/stats", base, token=admin)
        assert r2.status_code == 409, f"running 中重复触发应 409: {r2.status_code} {r2.text[:150]}"
        _wait_task(base, admin, task_id, statuses=("success", "partial", "failed"),
                   timeout=40, desc="延迟任务完成")
    finally:
        with mock.lock:
            mock.behavior_delay = 0.0


# ===========================================================================
# 前端 + 安全
# ===========================================================================
def run_frontend_checks(base):
    html = call("GET", "/static/index.html", base).text
    for key in ('id="page-statboard"', 'id="stat-kpis"', 'id="kpi-cust"', 'id="kpi-new"',
                'id="kpi-loss"', 'id="kpi-total"', 'id="stat-days"', 'id="stat-trend-store"',
                'id="stat-trend-member"', 'id="btn-trend-apply"', 'id="stat-chart"',
                'id="stat-rank-order"', 'id="stat-loss-kw"', 'id="stat-loss-member"',
                'id="stat-loss-start"', 'id="stat-loss-end"',
                'id="page-alert"', 'id="tb-rules"', 'id="tb-alerts"', 'id="alert-unread"',
                'id="btn-alert-eval"', 'id="btn-rule-new"', 'id="m-rule"',
                'id="btn-stat-sync"', 'id="stat-sync-date"'):
        assert key in html, f"前端缺少统计/预警元素: {key}"
    js = call("GET", "/static/js/admin.js", base).text
    for fn in ("loadStatBoard", "loadStatOverview", "loadStatTrend", "loadStatFilterOptions",
               "loadAlertCenter", "loadAlertRules", "loadAlertRecords", "handleAlertRecord"):
        assert fn in js, f"admin.js 缺少逻辑: {fn}"
    # SVG 双序列趋势图（renderTrendChart：两条 path + 双色圆点）+ 未读徽标更新
    assert "renderTrendChart" in js and js.count("linePath(") >= 3, \
        "趋势图缺少 SVG 双序列渲染函数"
    assert 'stroke="#1677FF"' in js and 'stroke="#FF4D4F"' in js, "趋势图缺少双序列着色"
    assert 'alert-unread").textContent = data.unread' in js or \
        "$(\"alert-unread\").textContent = data.unread" in js, "未读徽标未绑定 unread"


def e2e_security(base, toks, log_path, mock):
    # 响应面：secret / mock 地址 / token / 毒化串不出现
    for text in resp_bodies:
        for secret in (SECRET_CONTACT, SECRET_APP, MOCK_TOKEN, mock.base, "POISONW8"):
            assert secret not in text, f"响应泄漏: {secret[:20]}"
    # 日志面
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    for secret in (SECRET_CONTACT, SECRET_APP, MOCK_TOKEN, mock.base, "POISONW8"):
        assert secret not in log_text, f"服务日志泄漏: {secret[:20]}"
    # 422 无 input/ctx 回显
    r = call("GET", f"{STATS_BASE}/trend?days=200", base, token=toks["admin"])
    assert r.status_code == 422
    if isinstance(r.json()["detail"], list):
        for err in r.json()["detail"]:
            assert set(err.keys()) <= {"type", "loc", "msg"}, f"422 回显泄漏: {err.keys()}"
    r = call("POST", RULES_BASE, base, token=toks["admin"],
             json_body={"rule_name": "x", "metric": "new_contact",
                        "dimension": "store", "threshold": 1,
                        "stat_period": "n_days"})
    assert r.status_code == 422
    for err in (r.json()["detail"] if isinstance(r.json()["detail"], list) else []):
        assert set(err.keys()) <= {"type", "loc", "msg"}, f"422 回显泄漏: {err.keys()}"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    if TEST_DB.exists():
        TEST_DB.unlink()

    # 确保父进程 DATABASE_URL 已设置（供抽象层直查断言；MySQL 模式下 hook 已注入）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    print("独立 QA（W8 统计落库 + 预警）开始 | 独立测试库:", TEST_DB)

    print("\n== UNIT 独立单测 ==")
    for name, fn in [
        ("U1 防腐层前置强制（101/31天/end≤start/空/非数字 + 零出站 + 请求体）",
         unit_stat_precheck),
    ]:
        try:
            fn()
            record("PASS", name)
        except AssertionError as exc:
            record("FAIL", name, str(exc) or _assert_loc(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

    mock = MockWeCom8().start()
    _set_whitelist(mock, ["qa8_a", "qa8_b", "qa8_c", "qa8_d", "qa8_e", "qa8_f"])
    proc, base, log_path = start_server(mock.base)
    try:
        print(f"\n== E2E 独立端到端（服务 {base}，mock 企微 {mock.base}）==")
        seed_all()
        admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]
        r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token, json_body={
            "corp_id": "qa_corp_w8", "contact_secret": SECRET_CONTACT,
            "app_secret": SECRET_APP, "agent_id": "1000002",
        })
        assert r.status_code == 200, f"配置保存失败: {r.text[:150]}"
        accounts = [
            ("self_a", PWD_SELF, {"role": "ops_specialist", "wecom_userid": "qa8_a"}),
            ("dept_l", PWD_DEPT, {"role": "store_leader", "dept_scope": 301}),  # 企微门店甲 id
            ("sub_m", PWD_SUB, {"role": "ops_manager", "dept_scope": 1}),      # 企微根 id
            ("viewer1", PWD_VIEWER, {"role": "viewer"}),
            ("wmem_b", PWD_WMEM, {"role": "wecom_member", "wecom_userid": "qa8_b"}),
            ("opsm", PWD_OPSM, {"role": "ops_manager", "dept_scope": 1}),
        ]
        toks = {"admin": admin_token}
        for username, password, extra in accounts:
            r = call("POST", f"{USERS_BASE}", base, token=admin_token,
                     json_body={"username": username, "password": password, **extra})
            assert r.status_code == 200, f"创建 {username} 失败: {r.status_code} {r.text[:150]}"
            r = login(base, username, password)
            assert r.status_code == 200, f"{username} 登录失败: {r.text[:120]}"
            toks[username] = r.json()["token"]

        for name, fn in [
            ("E1 统计同步链路（六指标/门店上溯/幂等/补拉/空白名单/白名单失败）",
             lambda: e2e_sync_chain(base, toks, mock)),
            ("E2 数值复算（overview/trend/store-loss/member-rank 手算对照）",
             lambda: e2e_value_recalc(base, toks, mock)),
            ("E6 统计五端点行级矩阵（SELF/DEPT/SUB/viewer/wmem + 下钻越权）",
             lambda: e2e_stats_rowlevel(base, toks, mock)),
            ("E7 loss-detail（快照解除/keyword/日期/行级）",
             lambda: e2e_loss_detail(base, toks, mock)),
            ("E3 预警引擎（命中/去重三态/跨窗口/停用/快照删除可读/毒规则不反噬）",
             lambda: e2e_alert_engine(base, toks, mock)),
            ("E4 finally 钩子（自动评估 + partial 路径评估 + 101 分批）",
             lambda: e2e_finally_hook(base, toks, mock)),
            ("E5 预警记录行级 + 处理/重置/未读流转",
             lambda: e2e_alert_rowlevel(base, toks, mock)),
            ("E8 触发端点（403/422/409 防重）",
             lambda: e2e_trigger_endpoint(base, toks, mock)),
        ]:
            try:
                fn()
                record("PASS", name)
            except AssertionError as exc:
                record("FAIL", name, str(exc) or _assert_loc(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== FE 前端（统计看板 + 预警中心）==")
        try:
            run_frontend_checks(base)
            record("PASS", "KPI 四卡片/SVG 双序列/下钻筛选/规则弹窗/未读徽标/补拉入口")
        except AssertionError as exc:
            record("FAIL", "KPI 四卡片/SVG 双序列/下钻筛选/规则弹窗/未读徽标/补拉入口",
                   str(exc) or _assert_loc(exc))

        print("\n== SEC 安全验证 ==")
        try:
            e2e_security(base, toks, log_path, mock)
            record("PASS", "响应/日志零明文 + 422 无回显")
        except AssertionError as exc:
            record("FAIL", "响应/日志零明文 + 422 无回显", str(exc) or _assert_loc(exc))
    finally:
        stop_server(proc)
        mock.stop()

    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    lines = ["", "=" * 72, f"独立 QA（W8）测试报告 | 通过 {n_pass} | 失败 {n_fail}", "=" * 72]
    for s, name, msg in results:
        lines.append(f"[{s:4}] {name}" + (f"  —— {msg}" if msg else ""))
    lines.append("")
    lines.append("数值复算对照表（期望 vs 实测）:")
    lines.extend(f"  {row}" for row in CALC_ROWS)
    if SOURCE_ISSUES:
        lines.append("")
        lines.append(f"疑似源码问题（软失败收集，供 team-lead 裁决）: {len(SOURCE_ISSUES)} 项")
        for issue in SOURCE_ISSUES:
            lines.append(f"  * {issue}")
    report = "\n".join(lines)
    print(report)
    REPORT_FILE.write_text(report + "\n", encoding="utf-8")
    print(f"\n报告: {REPORT_FILE}")

    if n_fail == 0 and TEST_DB.exists():
        TEST_DB.unlink()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
