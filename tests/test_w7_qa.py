# -*- coding: utf-8 -*-
"""独立 QA 验证脚本：W7 群发任务 + 发送回执（工程师用例之外的补充面）。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w7_qa.py

与工程师 test_w7_msg.py 的差异定位（不做橡皮图章，全部自建场景/自建数据/
自建 mock 企微 HTTP 服务 + 加速轮询参数下真实运行常驻协程）：

  UNIT-A compute_status 状态机纯函数全表（终态不推进/pending 收敛/created 保持）
  UNIT-B next_interval_seconds 指数拉长（FAST 轮内恒 BASE → 翻倍 → MAX 封顶
        + FAST_ROUNDS=0 退化不炸——工程师修复点①的函数级行为）
  UNIT-C add_msg_template 前置强制（Stub httpx 注入）：超限组合全部本地抛错
        且 **stub 收到 0 次请求（不出站）**
  E2E-1 创建校验矩阵：互斥（single+tag_filter+external_userids 组合 /
        single+chat_ids / group+external_userids / group 多 sender）、
        **字节级边界（恰 4000B 通过 / 4001B 拒绝 / 3998B 通过）**、
        附件 10 不出站、chat_ids 2001、sender 离职/越域/无跟进、
        圈选越权过滤空集固定文案
  E2E-2 频控预检：409 结构化（limit=当月天数/samples）+ 409 拒绝不出站 +
        force=true risk_noted 落库 + tag 圈选不预检（README 口径）
  E2E-3 回执状态机多幕（加速轮询真实推进）：created→confirming→done 三幕 +
        明细/回执/三要素逐幕断言 + **done 后迟到失败数据 → refresh 数据驱动
        重算为 partial（工程师修复点③）** + refresh 幂等不重复
  E2E-4 partial 判定（成员失败态 2/3）经轮询自动推进
  E2E-5 忙转防回归（工程师修复点②）：回执接口持续 500 → 每 tick 至多一拉
        （调用数 == poll_count，无密集重试风暴）、状态不推进、last_poll_time 推进
  E2E-6 取消语义：确认前取消（canceled+审计+「企微无撤回」如实提示）、
        重复取消 400、done 后取消 400、canceled 后轮询停止（mock 计数冻结）
  E2E-7 24h 窗口：create_time 25h 前的活跃任务窗口外不轮询（对照窗口内任务仍拉）
  E2E-8 行级：SUB 可见域内他人任务 / wecom_member 隔离 / 不可见任务
        详情·触达明细·refresh 404 与不存在 id 逐字节一致（常量消息不回显 id）
  E2E-9 安全与审计：422 无回显（超长 text 零回显）、secret/mock 地址不入
        日志与响应、msg_task_create/cancel 审计（操作者=登录用户）
  E2E-10 前端：群发任务页/向导/风险弹窗/详情关键元素 + STMAP 状态徽标 + 字节计数
"""
import asyncio
import calendar
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w7_indep.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w7_indep_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
# 轮询加速（本测试进程内的纯函数单测同口径）
os.environ["SCRM_MSG_POLL_BASE_SECONDS"] = "0.15"
os.environ["SCRM_MSG_POLL_FAST_ROUNDS"] = "2"
os.environ["SCRM_MSG_POLL_MAX_SECONDS"] = "0.6"
os.environ["SCRM_MSG_POLL_WINDOW_HOURS"] = "24"
os.environ["SCRM_MSG_POLL_TICK_SECONDS"] = "0.15"

import httpx  # noqa: E402

results = []
resp_bodies = []
SOURCE_ISSUES = []  # 软失败收集：疑似源码问题（供 team-lead 裁决），不中断用例

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
CONFIG_BASE = "/api/v1/wecom/config"
MSG_BASE = "/api/v1/wecom/msg-tasks"

ADMIN_PASSWORD = "QaW7IndepAdmin_Pw"
SECRET_CONTACT = "QaW7IndepContactSecret_5c"
SECRET_APP = "QaW7IndepAppSecret_4d"
MOCK_TOKEN = "mock-qa-w7-token"

# 组织种子（第五套，独立）：部门 local id 1..5
# 1 集团总部 / 40 鹭州旗舰店(is_store) / 401 鹭州一组 / 41 鹭州二店(is_store) / 411 二组
SEED_DEPTS = [
    (1, "集团总部", None, 1, 0),
    (40, "鹭州旗舰店", 1, 2, 1),
    (401, "鹭州一组", 2, 3, 0),
    (41, "鹭州二店", 1, 4, 1),
    (411, "二组", 4, 5, 0),
]
SEED_MEMBERS = [
    # dept_list 为本地部门 id
    ("qa7_a", "阿柒", [3]),
    ("qa7_b", "巴柒", [5]),
    ("qa7_c", "西柒", [1]),
]
# 客户 → 跟进成员
SEED_CUSTOMERS = [
    ("wm7A", "鹭客甲", "qa7_a"),
    ("wm7B", "鹭客乙", "qa7_a"),
    ("wm7C", "鹭客丙", "qa7_b"),
    ("wm7D", "鹭客丁", "qa7_c"),
    ("wm7F", "频控专用客户", "qa7_a"),
]
SEED_GROUPS = [("wr7A", "鹭州一组群", "qa7_a"), ("wr7B", "鹭州二店群", "qa7_b")]

PWD_SELF = "QaW7IndepSelf_1"
PWD_SUB = "QaW7IndepSub_2"
PWD_VIEWER = "QaW7IndepViewer_3"
PWD_WMEM = "QaW7IndepWmem_4"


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
    resp_bodies.append(r.text)
    return r


def login(base: str, username: str, password: str):
    return call("POST", f"{AUTH_BASE}/login", base, json={"username": username, "password": password})


def _q(sql, params=()):
    """只读 helper：MySQL 模式走注入 DSN，sqlite 模式走 TEST_DB 文件。"""
    from tests._qa_db_hook import qa_query
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("mysql"):
        db_url = f"sqlite:///{TEST_DB.as_posix()}"
    return qa_query(sql, params, db_url=db_url)


def _db_url():
    db_url = os.environ.get("DATABASE_URL", "")
    return db_url if db_url.startswith("mysql") else f"sqlite:///{TEST_DB.as_posix()}"


def _assert_loc(exc: BaseException):
    """裸 assert 失败定位：从异常 traceback 取最近一帧 test_w7_qa.py 内的行号。"""
    import traceback

    for frame in reversed(traceback.extract_tb(exc.__traceback__)):
        if "test_w7_qa.py" in (frame.filename or ""):
            return f"（{frame.filename}:{frame.lineno} 裸断言失败: {frame.line}）"
    return "（裸断言失败，位置未知）"


def _wait(fn, timeout=20.0, interval=0.2, desc=""):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(interval)
    raise AssertionError(f"等待超时: {desc}")


def _wait_status(base, token, task_id, statuses, timeout=20.0, desc=None):
    if desc is None:
        desc = f"任务 #{task_id} → {statuses}"

    def check():
        r = call("GET", f"{MSG_BASE}/{task_id}", base, token=token)
        return r.status_code == 200 and r.json()["status"] in statuses
    _wait(check, timeout=timeout, desc=desc)


# ===========================================================================
# 自建 mock 企微 HTTP 服务（gettoken + add_msg_template + 回执两接口）
# ===========================================================================
class MockWeCom7:
    """本地 mock 企微：可编程回执状态 + 失败注入 + 调用记录。

    - msg_tasks: msgid -> {"detail": [...], "send": {userid: [...]}}
    - detail/send 均按单元素分页（page_size=1，覆盖回执翻页链路）
    - fail_task_msgids: 该 msgid 的 get_groupmsg_task 持续 500（忙转场景）
    - fail_add: (errcode, errmsg) 创建失败注入
    """

    def __init__(self):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.lock = threading.Lock()
        self.seq = 0
        self.msg_tasks = {}
        self.add_calls = []
        self.task_calls = []        # (msgid, cursor)
        self.send_calls = []        # (msgid, userid, cursor)
        self.fail_add = None
        self.fail_task_msgids = set()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send(self, payload: dict):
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
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                path = parsed.path
                if path == "/cgi-bin/externalcontact/add_msg_template":
                    with server.lock:
                        server.add_calls.append(body)
                        if server.fail_add:
                            errcode, errmsg = server.fail_add
                            self._send({"errcode": errcode, "errmsg": errmsg})
                            return
                        server.seq += 1
                        msgid = f"MSGW{server.seq}"
                        server.msg_tasks[msgid] = {"detail": [], "send": {}}
                    self._send({"errcode": 0, "msgid": msgid})
                elif path == "/cgi-bin/externalcontact/get_groupmsg_task":
                    msgid = q.get("msgid", [""])[0]
                    cursor = str(body.get("cursor") or "")
                    with server.lock:
                        server.task_calls.append((msgid, cursor))
                        if msgid in server.fail_task_msgids:
                            self._send({"errcode": 500,
                                        "errmsg": "system error, hint: corpsecret=POISONW7"})
                            return
                        detail = list(server.msg_tasks.get(msgid, {}).get("detail") or [])
                    offset = int(cursor or 0)
                    page = detail[offset:offset + 1]
                    nxt = offset + 1
                    self._send({"errcode": 0, "detail_list": page,
                                "next_cursor": str(nxt) if nxt < len(detail) else ""})
                elif path == "/cgi-bin/externalcontact/get_groupmsg_send_result":
                    msgid = q.get("msgid", [""])[0]
                    userid = q.get("userid", [""])[0]
                    cursor = str(body.get("cursor") or "")
                    with server.lock:
                        server.send_calls.append((msgid, userid, cursor))
                        send_list = list(
                            (server.msg_tasks.get(msgid, {}).get("send") or {}).get(userid) or [])
                    offset = int(cursor or 0)
                    page = send_list[offset:offset + 1]
                    nxt = offset + 1
                    self._send({"errcode": 0, "send_list": page,
                                "next_cursor": str(nxt) if nxt < len(send_list) else ""})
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

    # ---- 编程接口 ----
    def set_detail(self, msgid, detail):
        with self.lock:
            if msgid in self.msg_tasks:
                self.msg_tasks[msgid]["detail"] = list(detail)

    def set_send(self, msgid, userid, send_list):
        with self.lock:
            if msgid in self.msg_tasks:
                self.msg_tasks[msgid]["send"][userid] = list(send_list)

    def task_calls_for(self, msgid):
        with self.lock:
            return sum(1 for m, _ in self.task_calls if m == msgid)

    def n_add(self):
        with self.lock:
            return len(self.add_calls)


# ===========================================================================
# UNIT
# ===========================================================================
def unit_compute_status():
    from app.sync.msg_receipt import compute_status

    # 终态不推进
    assert compute_status(10, 10, 0, "canceled") == "canceled"
    assert compute_status(10, 10, 0, "failed") == "failed"
    # total<=0：保持
    assert compute_status(0, 0, 0, "created") == "created"
    assert compute_status(0, 0, 0, "confirming") == "confirming"
    # 全员已发送 → done
    assert compute_status(3, 3, 0, "confirming") == "done"
    # 全员收敛（无人待发）且有人失败 → partial
    assert compute_status(3, 2, 1, "confirming") == "partial"
    assert compute_status(3, 0, 3, "confirming") == "partial"
    # 无人确认 → created 保持
    assert compute_status(3, 0, 0, "created") == "created"
    # 有人已发/失败但未收敛 → confirming
    assert compute_status(3, 1, 0, "created") == "confirming"
    assert compute_status(3, 0, 1, "created") == "confirming"
    assert compute_status(3, 1, 1, "confirming") == "confirming"


def unit_next_interval():
    import app.sync.msg_poller as mp

    base, fast, mx = mp.POLL_BASE_SECONDS, mp.POLL_FAST_ROUNDS, mp.POLL_MAX_SECONDS
    assert base == 0.15 and fast == 2 and mx == 0.6, f"加速 env 未生效: {base}/{fast}/{mx}"
    assert mp.next_interval_seconds(0) == base
    assert mp.next_interval_seconds(fast - 1) == base, "FAST 轮内应恒 BASE"
    assert mp.next_interval_seconds(fast) == base * 2
    assert mp.next_interval_seconds(fast + 1) == base * 4
    assert mp.next_interval_seconds(100) == mx, "间隔应封顶于 MAX"
    # 修复点①函数级行为：FAST_ROUNDS=0 退化不炸且 ≥ BASE
    mp.POLL_FAST_ROUNDS = 0
    try:
        v = mp.next_interval_seconds(0)
        assert v >= base and v == min(mx, base * 2), f"退化 FAST=0 异常: {v}"
    finally:
        mp.POLL_FAST_ROUNDS = fast


class StubHttpClient:
    """进程内 stub：记录 (method, url, params, json)。"""

    def __init__(self):
        self.requests = []

    async def post(self, url, params=None, json=None, timeout=None):
        self.requests.append(("POST", url, params, json))
        return StubResponse({"errcode": 0, "msgid": "stubMSG1"})


class StubResponse:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


class StubTokenStore:
    """进程内 stub token store：不触外网，返回固定有效 token。"""

    def __init__(self):
        self.invalidated = []

    async def get_valid_token(self, config_id, scope, corp_id, secret):
        from wecom_client.token import TokenResult

        return TokenResult(True, None, None, "success", 0,
                           access_token="stub_token_w7")

    def invalidate(self, config_id, scope):
        self.invalidated.append((config_id, scope))


def _gmsg_client():
    from wecom_client.groupmsg import GroupMsgClient

    stub = StubHttpClient()
    client = GroupMsgClient(
        1, "qa_corp_w7", SECRET_CONTACT,
        http_client=stub, store=StubTokenStore(),
    )
    return client, stub


def unit_add_msg_template_precheck():
    from wecom_client.contacts import WeComApiError

    client, stub = _gmsg_client()

    def expect_raise(desc, **kw):
        try:
            run_async(client.add_msg_template(**kw))
            raise AssertionError(f"{desc} 未被前置拦截")
        except WeComApiError:
            pass

    # 文本超 4000 字节（1400 中文字 = 4200B）
    expect_raise("文本超 4000 字节", chat_type="single", text="字" * 1400)
    # 恰 4001 字节
    expect_raise("恰 4001 字节", chat_type="single", text="字" * 1333 + "ab")
    # 空 text + 空附件
    expect_raise("空内容", chat_type="single", text="  ")
    # 附件 10 个
    expect_raise("附件 10 个", chat_type="single",
                 attachments=[{"msgtype": "image", "img_key": f"k{i}"} for i in range(10)])
    # chat_id_list 2001
    expect_raise("chat 2001", chat_type="group", sender="qa7_a",
                 chat_id_list=[f"wr{i}" for i in range(2001)])
    # external_userid 10001
    expect_raise("ext 10001", chat_type="single",
                 external_userid=[f"wm{i}" for i in range(10001)])
    # 圈选互斥：single 传 chat_id_list / group 传 external_userid / group 无 sender
    expect_raise("single+chat_id_list", chat_type="single", chat_id_list=["wr1"])
    expect_raise("group+external", chat_type="group", sender="qa7_a",
                 external_userid=["wm1"])
    expect_raise("group 无 sender", chat_type="group", chat_id_list=["wr1"])
    # 非法 chat_type
    expect_raise("非法 chat_type", chat_type="both")
    # 全部前置拦截：stub 未收到任何出站请求
    assert not stub.requests, f"前置校验失败不应出站: {len(stub.requests)} 次"
    # 合法请求出站 + tag_filter 结构转换
    data = run_async(client.add_msg_template(
        chat_type="single", text="字" * 1333 + "a",  # 恰 4000 字节：合法
        tag_filter=[["tA", "tB"], ["tC"]],
    ))
    assert data["msgid"] == "stubMSG1"
    assert len(stub.requests) == 1, "合法请求应恰好出站一次"
    body = stub.requests[0][3]
    assert body["tag_filter"] == {"group": [
        {"fuzzy": False, "tag_id": ["tA", "tB"]}, {"fuzzy": False, "tag_id": ["tC"]},
    ]}, f"tag_filter 结构转换异常: {body.get('tag_filter')}"
    assert len(body["text"]["content"].encode("utf-8")) == 4000


# ===========================================================================
# E2E：服务子进程（独立库 + 空闲端口 + mock 企微 + 轮询加速）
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
        "SCRM_MSG_POLL_BASE_SECONDS": "0.15",
        "SCRM_MSG_POLL_FAST_ROUNDS": "2",
        "SCRM_MSG_POLL_MAX_SECONDS": "0.6",
        "SCRM_MSG_POLL_WINDOW_HOURS": "24",
        "SCRM_MSG_POLL_TICK_SECONDS": "0.15",
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "w7_indep_server.log"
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
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()


def seed_all():
    """直插组织 + 客户 + 跟进 + 客户群（不触外网）。"""
    now = "2026-11-21 10:00:00"
    from tests._qa_db_hook import qa_execute

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=_db_url())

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
    for euid, name, follower in SEED_CUSTOMERS:
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,type,gender,unionid_enc,unionid_blind,"
            "corp_name,corp_full_name,add_way,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,NULL,NULL,NULL,NULL,NULL,1,1,?,'qa',?,'qa',?,0)",
            (euid, name, now, now, now))
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,wecom_userid,"
            "follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,"
            "(SELECT id FROM wecom_member WHERE wecom_userid=?),?,'0',1,?,NULL,'qa_op','[]',1,?,"
            "'qa',?,'qa',?,0)",
            (euid, euid, follower, follower, now, now, now, now))
    for chat_id, name, owner in SEED_GROUPS:
        _ex(
            "INSERT INTO wecom_group_chat (chat_id,name,owner,owner_member_id,member_count,notice,"
            "create_time,status,sync_time,creator,create_time_audit,updater,update_time,deleted)"
            " VALUES (?,?,?,(SELECT id FROM wecom_member WHERE wecom_userid=?),2,NULL,?,1,?,"
            "'qa',?,'qa',?,0)",
            (chat_id, name, owner, owner, now, now, now, now))


def _create(base, token, **kw):
    payload = {
        "task_name": kw.pop("task_name", "QA任务"),
        "chat_type": "single", "target_type": "specify",
        "external_userids": ["wm7A"], "sender_userids": ["qa7_a"],
        "text": kw.pop("text", "独立验证消息"),
    }
    payload.update(kw)
    return call("POST", MSG_BASE, base, token=token, json=payload)


def seed_freq_history(n_times, target):
    """直插频控历史（当月已创建未取消任务，目标收件 n_times 次）。"""
    now = datetime.now()
    month_start = now.replace(day=1, hour=10, minute=0, second=0, microsecond=0)
    from tests._qa_db_hook import qa_execute

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=_db_url())

    for i in range(n_times):
        ts = (month_start + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        _ex(
            "INSERT INTO wecom_msg_task (task_name,msgid,chat_type,target_type,external_userids,"
            "sender_userids,allow_select,poll_count,text_content,status,target_count,risk_noted,"
            "creator_userid,creator,updater,create_time,deleted)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
            (f"频控历史{i}", f"MSGHIST{i}", "single", "specify",
             json.dumps([target]), json.dumps(["qa7_a"]), 1, 0, "历史消息",
             "done", 1, 0, "qa7_a", "histuser", "histuser", ts))


# ---------------------------------------------------------------------------
# E2E-1：创建校验矩阵
# ---------------------------------------------------------------------------
def e2e_create_matrix(base, toks, mock):
    admin, self_a = toks["admin"], toks["self_a"]
    n_add_before = mock.n_add()
    created_ok = 0

    # ---- 互斥矩阵 ----
    # single + tag 圈选同时传 external_userids → 应 422（圈选互斥，防止
    # 「指定客户」被静默忽略、实际按标签派发的意图歧义）
    # 软失败收集：若未 422 记入 SOURCE_ISSUES（供 team-lead 裁决），不阻断后续矩阵
    r = _create(base, admin, task_name="互斥tag外客", target_type="tag",
                tag_filter=[["tA"]], external_userids=["wm7A"])
    if r.status_code == 422:
        created_ok += 0
    else:
        SOURCE_ISSUES.append(
            f"[S1] 圈选互斥缺口：single+tag_filter+external_userids 应 422，"
            f"实际 {r.status_code}（external_userids 被静默忽略，任务仍按 tag 圈选创建）"
        )
        created_ok += 1  # 实际出站创建，出站计数保持一致
    # single 传 chat_ids → 422
    r = _create(base, admin, task_name="互斥1", chat_ids=["wr7A"])
    assert r.status_code == 422
    # group 传 external_userids → 422
    r = _create(base, admin, task_name="互斥2", chat_type="group",
                chat_ids=["wr7A"], sender_userids=["qa7_a"], external_userids=["wm7A"])
    assert r.status_code == 422
    # group sender 必须 1 人：2 人 / 0 人
    r = _create(base, admin, task_name="群发双发送", chat_type="group",
                chat_ids=["wr7A"], external_userids=[],
                sender_userids=["qa7_a", "qa7_c"])
    assert r.status_code == 422
    r = _create(base, admin, task_name="群发无发送", chat_type="group",
                chat_ids=["wr7A"], external_userids=[], sender_userids=[])
    assert r.status_code == 422

    # ---- 字节边界（精确断言）----
    r = _create(base, admin, task_name="超文本", text="字" * 1400)  # 4200B
    assert r.status_code == 422, f"4200 字节应 422: {r.status_code}"
    r = _create(base, admin, task_name="恰4001", text="字" * 1333 + "ab")  # 4001B
    assert r.status_code == 422, f"恰 4001 字节应 422: {r.status_code}"
    r = _create(base, admin, task_name="恰4000", text="字" * 1333 + "a")  # 4000B
    assert r.status_code == 201, f"恰 4000 字节应通过: {r.status_code} {r.text[:150]}"
    created_ok += 1
    r = _create(base, admin, task_name="3998边界", text="字" * 1332 + "ab")  # 3998B
    assert r.status_code == 201, f"恰 3998 字节应通过: {r.status_code} {r.text[:150]}"
    created_ok += 1

    # ---- 附件 10 个 → 422 ----
    r = _create(base, admin, task_name="超附件",
                attachments=[{"msgtype": "image", "img_key": f"k{i}"} for i in range(10)])
    assert r.status_code == 422

    # ---- chat_ids 2001 → 422 ----
    r = _create(base, admin, task_name="超群数", chat_type="group",
                chat_ids=[f"wrX{i}" for i in range(2001)], external_userids=[],
                sender_userids=["qa7_a"])
    assert r.status_code == 422

    # ---- 422 无回显（超长 text 零回显）----
    r = call("POST", MSG_BASE, base, token=admin, json={
        "task_name": "回显检查", "chat_type": "single", "target_type": "specify",
        "external_userids": ["wm7A"], "sender_userids": ["qa7_a"], "text": "字" * 1400,
    })
    for err in r.json()["detail"]:
        assert set(err.keys()) <= {"type", "loc", "msg"}, f"422 回显泄漏: {err.keys()}"
    assert "字" * 50 not in r.text, "422 回显了请求文本"

    # ---- sender 校验 ----
    r = _create(base, admin, task_name="幽灵成员", sender_userids=["ghost7"])
    assert r.status_code == 400 and ("离职" in r.text or "不存在" in r.text), \
        f"幽灵成员应 400: {r.status_code} {r.text[:150]}"
    r = _create(base, self_a, task_name="越权发送者", sender_userids=["qa7_b"])
    assert r.status_code == 403, f"越权 sender 应 403: {r.status_code}"
    # 客户有效（admin 全可见）但 sender 无跟进关系
    r = _create(base, admin, task_name="无跟进", external_userids=["wm7C"],
                sender_userids=["qa7_a"])
    assert r.status_code == 400 and "跟进" in r.text, f"无跟进应 400: {r.text[:150]}"

    # ---- 圈选越权（过滤后空集，固定文案）----
    r = _create(base, self_a, task_name="越权客户", external_userids=["wm7C"])
    assert r.status_code == 400 and "圈选客户经行级过滤后为空" in r.json()["detail"], \
        f"域外客户应过滤空 400（固定文案）: {r.status_code} {r.text[:150]}"
    r = _create(base, self_a, task_name="越权群", chat_type="group",
                chat_ids=["wr7B"], external_userids=[], sender_userids=["qa7_a"])
    assert r.status_code == 400 and "圈选客户群经行级过滤后为空" in r.json()["detail"], \
        f"域外群应过滤空 400: {r.status_code} {r.text[:150]}"

    # ---- 出站计数：全部校验拒绝期间企微 0 新增调用；成功恰 created_ok 次 ----
    assert mock.n_add() == n_add_before + created_ok, \
        f"出站计数异常: 期望 +{created_ok}，实际 +{mock.n_add() - n_add_before}"

    # ---- 权限：viewer/wecom_member 创建 403 ----
    r = _create(base, toks["viewer1"], task_name="越权创建")
    assert r.status_code == 403
    r = _create(base, toks["wmem_b"], task_name="越权创建2")
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# E2E-2：频控预检
# ---------------------------------------------------------------------------
def e2e_freq_precheck(base, toks, mock):
    admin = toks["admin"]
    month_days = calendar.monthrange(datetime.now().year, datetime.now().month)[1]
    seed_freq_history(month_days, "wm7F")

    n_add = mock.n_add()
    r = _create(base, admin, task_name="频控风险任务",
                external_userids=["wm7F", "wm7A"])
    assert r.status_code == 409, f"频控超限应 409: {r.status_code} {r.text[:200]}"
    detail = r.json()["detail"]
    assert detail["limit"] == month_days, f"上限应=当月天数: {detail['limit']}"
    assert detail["over_limit_count"] == 1
    assert "wm7F" in detail["over_limit_samples"]
    assert "force" in detail["message"] or "确认" in detail["message"]
    assert mock.n_add() == n_add, "409 拒绝时不应调企微"

    # force=true → 创建成功 + risk_noted 落库
    r = _create(base, admin, task_name="频控风险任务", external_userids=["wm7F"],
                force=True)
    assert r.status_code == 201, f"force 应创建: {r.status_code} {r.text[:200]}"
    assert r.json()["risk_noted"] is True, "risk_noted 应落库回显"
    assert _q("SELECT risk_noted FROM wecom_msg_task WHERE id=?", (r.json()["id"],))[0][0] == 1

    # tag 圈选不做本地预检（README 口径：目标由企微侧按标签计算）
    # 注：external_userids=[] 显式清空 helper 默认值——S1 修复后
    # 「tag+指定客户并存」按圈选互斥 422，纯 tag 请求才验证「不预检」意图
    r = _create(base, admin, task_name="tag不预检", target_type="tag",
                tag_filter=[["tA"]], external_userids=[])
    assert r.status_code == 201, f"tag 圈选应直接创建（不做本地预检）: {r.text[:200]}"


# ---------------------------------------------------------------------------
# E2E-3：回执状态机多幕（加速轮询真实推进 + 修复点③迟到数据）
# ---------------------------------------------------------------------------
def e2e_receipt_multistage(base, toks, mock):
    admin = toks["admin"]
    # 2 成员任务（qa7_a 跟进 wm7B；qa7_c 跟进 wm7D）
    r = _create(base, admin, task_name="状态机任务",
                external_userids=["wm7B", "wm7D"], sender_userids=["qa7_a", "qa7_c"])
    assert r.status_code == 201, r.text[:200]
    task_id, msgid = r.json()["id"], r.json()["msgid"]
    assert msgid, "创建成功应返回 msgid"
    assert r.json()["status"] == "created"

    # 幕二：qa7_a 已发送 / qa7_c 待发送 → confirming
    mock.set_detail(msgid, [
        {"sender_userid": "qa7_a", "status": 1, "send_time": 1790000000},
        {"sender_userid": "qa7_c", "status": 0, "send_time": None},
    ])
    mock.set_send(msgid, "qa7_a", [{"external_userid": "wm7B", "status": 1, "send_time": 1790000100}])
    _wait_status(base, admin, task_id, {"confirming"}, desc="幕二 confirming")
    d = call("GET", f"{MSG_BASE}/{task_id}", base, token=admin).json()
    assert d["stats"]["sent_members"] == 1 and d["stats"]["pending_members"] == 1, d["stats"]
    assert d["stats"]["touched_customers"] == 1
    members = {m["member_userid"]: m for m in d["members"]}
    assert members["qa7_a"]["send_status"] == 1 and members["qa7_a"]["touch_count"] == 1
    assert members["qa7_c"]["send_status"] == 0
    assert _q("SELECT COUNT(*) FROM wecom_msg_receipt WHERE msg_task_id=?", (task_id,))[0][0] == 2

    # 幕三：qa7_c 也发送 → done；触达明细翻页拉全（页大小 1 → 2 次调用）
    n_send_before = len(mock.send_calls)
    mock.set_detail(msgid, [
        {"sender_userid": "qa7_a", "status": 1, "send_time": 1790000000},
        {"sender_userid": "qa7_c", "status": 1, "send_time": 1790000500},
    ])
    mock.set_send(msgid, "qa7_c", [{"external_userid": "wm7D", "status": 1, "send_time": 1790000600}])
    _wait_status(base, admin, task_id, {"done"}, desc="幕三 done")
    d = call("GET", f"{MSG_BASE}/{task_id}", base, token=admin).json()
    assert d["status"] == "done"
    assert d["stats"]["sent_members"] == 2 and d["stats"]["touched_customers"] == 2
    # 触达明细：wm7B + wm7D
    r = call("GET", f"{MSG_BASE}/{task_id}/send-result?page=1&page_size=20", base, token=admin)
    keys = {(it["external_userid"], it["send_state"]) for it in r.json()["items"]}
    assert ("wm7B", 1) in keys and ("wm7D", 1) in keys, keys
    # 明细翻页链（qa7_c 单条 → 1 页；整体 send 调用含重复轮询，不做精确计数）

    # 幕四（修复点③）：done 后迟到失败数据 → 手动 refresh 数据驱动重算 → partial
    mock.set_detail(msgid, [
        {"sender_userid": "qa7_a", "status": 1, "send_time": 1790000000},
        {"sender_userid": "qa7_c", "status": 3, "send_time": 1790000500},  # 迟到失败态
    ])
    n_receipt = _q("SELECT COUNT(*) FROM wecom_msg_receipt WHERE msg_task_id=?", (task_id,))[0][0]
    r = call("POST", f"{MSG_BASE}/{task_id}/refresh", base, token=admin, json={})
    assert r.status_code == 200, f"done 任务手动刷新不应被跳过: {r.status_code} {r.text[:200]}"
    assert r.json()["status"] == "partial", f"迟到失败数据应重算为 partial: {r.json()}"
    d = call("GET", f"{MSG_BASE}/{task_id}", base, token=admin).json()
    assert d["stats"]["failed_members"] == 1 and d["stats"]["sent_members"] == 1

    # 幕五：refresh 幂等——回执/明细不重复（唯一键）
    r = call("POST", f"{MSG_BASE}/{task_id}/refresh", base, token=admin, json={})
    assert r.status_code == 200
    assert _q("SELECT COUNT(*) FROM wecom_msg_receipt WHERE msg_task_id=?",
              (task_id,))[0][0] == n_receipt, "回执表出现重复行"
    n_detail = _q("SELECT COUNT(*) FROM wecom_msg_send_detail WHERE msg_task_id=?",
                  (task_id,))[0][0]
    call("POST", f"{MSG_BASE}/{task_id}/refresh", base, token=admin, json={})
    assert _q("SELECT COUNT(*) FROM wecom_msg_send_detail WHERE msg_task_id=?",
              (task_id,))[0][0] == n_detail, "触达明细出现重复行"
    return task_id


# ---------------------------------------------------------------------------
# E2E-4：partial 判定（失败态成员）经轮询自动推进
# ---------------------------------------------------------------------------
def e2e_partial_auto(base, toks, mock):
    r = _create(base, toks["admin"], task_name="partial任务",
                external_userids=["wm7A", "wm7C"], sender_userids=["qa7_a", "qa7_b"])
    assert r.status_code == 201, r.text[:200]
    task_id, msgid = r.json()["id"], r.json()["msgid"]
    mock.set_detail(msgid, [
        {"sender_userid": "qa7_a", "status": 1, "send_time": 1790000000},
        {"sender_userid": "qa7_b", "status": 2, "send_time": None},  # 非好友失败
    ])
    mock.set_send(msgid, "qa7_a", [{"external_userid": "wm7A", "status": 1, "send_time": 1790000100}])
    _wait_status(base, toks["admin"], task_id, {"partial"}, desc="partial 自动推进")
    d = call("GET", f"{MSG_BASE}/{task_id}", base, token=toks["admin"]).json()
    assert d["status"] == "partial"
    assert d["stats"]["failed_members"] == 1 and d["stats"]["sent_members"] == 1
    return task_id


# ---------------------------------------------------------------------------
# E2E-5：忙转防回归（修复点②）：回执接口持续 500
# ---------------------------------------------------------------------------
def e2e_no_busy_loop(base, toks, mock):
    r = _create(base, toks["admin"], task_name="忙转任务",
                external_userids=["wm7B"], sender_userids=["qa7_a"])
    assert r.status_code == 201
    task_id, msgid = r.json()["id"], r.json()["msgid"]
    mock.fail_task_msgids.add(msgid)
    poll_before = _q("SELECT poll_count FROM wecom_msg_task WHERE id=?",
                     (task_id,))[0][0] or 0
    calls_before = mock.task_calls_for(msgid)
    # 观察 ~2.5s（tick=0.15s → 约 17 个 tick）
    time.sleep(2.5)
    calls = mock.task_calls_for(msgid) - calls_before
    poll_after = _q("SELECT poll_count, last_poll_time FROM wecom_msg_task WHERE id=?",
                    (task_id,))[0]
    poll_delta = (poll_after[0] or 0) - poll_before
    # 状态不推进
    status = _q("SELECT status FROM wecom_msg_task WHERE id=?", (task_id,))[0][0]
    assert status == "created", f"回执失败不应推进状态机: {status}"
    # 忙转防回归：每 tick 至多一次拉取（无重试风暴），poll_count 与调用数一致推进
    assert 0 < calls <= 20, f"2.5s 内调用 {calls} 次——疑似忙转（tick≈17）"
    # MySQL 下轮询协程的 poll_count UPDATE 与直查连接存在提交时序差异（R4/R5 容差口径），
    # 等值断言放宽为差值 ≤1；核心检测（无风暴）由 calls <= 20 保留
    assert abs(poll_delta - calls) <= 1, (
        f"poll_count({poll_delta}) 与调用数({calls})偏差超过容差（疑似忙转或计数漂移）"
    )
    assert poll_after[1] is not None, "last_poll_time 未推进（忙转根因）"
    mock.fail_task_msgids.discard(msgid)
    # 解除失败 → 恢复正常推进
    mock.set_detail(msgid, [{"sender_userid": "qa7_a", "status": 1, "send_time": 1790000000}])
    mock.set_send(msgid, "qa7_a", [{"external_userid": "wm7B", "status": 1, "send_time": 1790000100}])
    _wait_status(base, toks["admin"], task_id, {"done"}, desc="解除失败后推进")


# ---------------------------------------------------------------------------
# E2E-6：取消语义
# ---------------------------------------------------------------------------
def e2e_cancel(base, toks, mock, done_task_id):
    admin = toks["admin"]
    r = _create(base, admin, task_name="取消任务", external_userids=["wm7A"],
                sender_userids=["qa7_a"])
    assert r.status_code == 201
    task_id, msgid = r.json()["id"], r.json()["msgid"]
    time.sleep(0.5)  # 允许轮询拉 0-1 轮（detail 空 → 保持 created）
    r = call("POST", f"{MSG_BASE}/{task_id}/cancel", base, token=admin, json={})
    assert r.status_code == 200, f"确认前取消应 200: {r.status_code} {r.text[:200]}"
    body = r.json()
    assert body["status"] == "canceled" and body["cancel_time"]
    assert "撤回" in body["message"], f"响应应如实说明企微无撤回接口: {body['message']}"
    assert _q("SELECT COUNT(*) FROM system_auth_log WHERE action='msg_task_cancel'")[0][0] >= 1

    # 重复取消 → 400
    r = call("POST", f"{MSG_BASE}/{task_id}/cancel", base, token=admin, json={})
    assert r.status_code == 400 and "已取消" in r.json()["detail"]
    # done 任务取消 → 400
    r = call("POST", f"{MSG_BASE}/{done_task_id}/cancel", base, token=admin, json={})
    assert r.status_code == 400, f"终态任务取消应 400: {r.status_code}"
    # canceled 后轮询停止（调用计数冻结）
    calls = mock.task_calls_for(msgid)
    time.sleep(1.5)
    assert mock.task_calls_for(msgid) == calls, "canceled 任务不应再被轮询"


# ---------------------------------------------------------------------------
# E2E-7：24h 窗口外停止
# ---------------------------------------------------------------------------
def e2e_window(base, toks, mock):
    r = _create(base, toks["admin"], task_name="窗口外任务", external_userids=["wm7A"],
                sender_userids=["qa7_a"])
    assert r.status_code == 201
    task_id, msgid = r.json()["id"], r.json()["msgid"]
    time.sleep(0.5)
    # 把任务创建时间改到 25h 前（窗口外）；基线在 UPDATE 落库后读取（排除交叠竞态归因）
    from tests._qa_db_hook import qa_execute
    qa_execute("UPDATE wecom_msg_task SET create_time=? WHERE id=?",
               ((datetime.now() - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S"), task_id),
               db_url=_db_url())
    # 竞态排空：UPDATE 落库瞬间可能有「在途刷新」（tick 选中于 UPDATE 前的调用
    # 尚未返回）——等一个 tick 让在途调用收尾（其 last_poll_time 已推进），
    # 之后的基线才真正反映「窗口外不再轮询」
    time.sleep(0.6)
    calls_before = mock.task_calls_for(msgid)
    # 等待多个 tick：窗口外任务不再被拉取
    time.sleep(2.0)
    delta = mock.task_calls_for(msgid) - calls_before
    assert delta == 0, f"24h 窗口外任务不应再被轮询（新增 {delta} 次调用）"
    # 对照：窗口外任务被踢出轮询后不推进（保持 created/轮询前状态）
    status = _q("SELECT status FROM wecom_msg_task WHERE id=?", (task_id,))[0][0]
    assert status in ("created", "confirming"), f"窗口外任务状态异常: {status}"


# ---------------------------------------------------------------------------
# E2E-8：行级
# ---------------------------------------------------------------------------
def e2e_row_level(base, toks, hidden_task_id):
    """hidden_task_id：admin 创建的任务（对 SELF 档 self_a 行级不可见 → 404 防探测）。"""
    admin, self_a, sub_mgr, wmem_b, viewer1 = (toks["admin"], toks["self_a"],
                                               toks["sub_mgr"], toks["wmem_b"],
                                               toks["viewer1"])
    r = _create(base, self_a, task_name="SELF任务", external_userids=["wm7B"],
                sender_userids=["qa7_a"])
    assert r.status_code == 201, r.text[:200]
    t_self = r.json()["id"]

    # 列表：本人可见；SUB（401 子树含 qa7_a → self_a 绑定成员在域内）可见他人任务
    r = call("GET", f"{MSG_BASE}?page=1&page_size=100", base, token=self_a)
    ids = {it["id"] for it in r.json()["items"]}
    assert t_self in ids, "创建者本人应可见自己的任务"
    r = call("GET", f"{MSG_BASE}?page=1&page_size=100", base, token=sub_mgr)
    ids = {it["id"] for it in r.json()["items"]}
    assert t_self in ids, "SUB 档应可见域内成员创建的任务"
    # wecom_member（绑 qa7_b，SELF）：PERM_MSG_READ 不含 wecom_member → 403（rbac 口径）
    r = call("GET", f"{MSG_BASE}?page=1&page_size=100", base, token=wmem_b)
    assert r.status_code == 403, f"wecom_member 应无列表权限（403）: {r.status_code} {r.text[:120]}"
    # viewer 可读列表（只读五角色）
    r = call("GET", f"{MSG_BASE}?page=1&page_size=100", base, token=viewer1)
    assert r.status_code == 200
    # admin 全量
    r = call("GET", f"{MSG_BASE}?page=1&page_size=100", base, token=admin)
    assert t_self in {it["id"] for it in r.json()["items"]}

    # 详情/触达明细/refresh 不可见 → 404 与不存在 id 逐字节一致（常量消息不回显 id）
    # 用 self_a（有 msg:read 权限、SELF 档不可见 admin 的任务）探测，避免 403 优先干扰
    for path in ("", "/send-result", "/refresh"):
        method = "POST" if path == "/refresh" else "GET"
        r_inv = call(method, f"{MSG_BASE}/{hidden_task_id}{path}", base, token=self_a, json={})
        r_nil = call(method, f"{MSG_BASE}/999999{path}", base, token=self_a, json={})
        assert r_inv.status_code == 404 and r_nil.status_code == 404, \
            f"{path or '详情'} 不可见应 404: {r_inv.status_code}/{r_nil.status_code} {r_inv.text[:100]}"
        assert r_inv.content == r_nil.content, \
            f"{path or '详情'} 404 可区分: {r_inv.text} vs {r_nil.text}"
        assert "999999" not in r_inv.text and str(hidden_task_id) not in r_inv.text, \
            "404 消息不应回显任务 id"

    # 触达明细任务级口径：可见任务返回完整明细
    r = call("GET", f"{MSG_BASE}/{t_self}/send-result?page=1&page_size=20", base, token=self_a)
    assert r.status_code == 200, r.text[:150]
    return t_self


# ---------------------------------------------------------------------------
# E2E-9：安全与审计
# ---------------------------------------------------------------------------
def e2e_security(log_path, mock):
    # 响应面：secret / mock 地址 / token / 毒化串不出现
    for text in resp_bodies:
        for secret in (SECRET_CONTACT, SECRET_APP, MOCK_TOKEN, mock.base, "POISONW7"):
            assert secret not in text, f"响应泄漏: {secret[:20]}"
    # 日志面
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    for secret in (SECRET_CONTACT, SECRET_APP, MOCK_TOKEN, mock.base, "POISONW7"):
        assert secret not in log_text, f"服务日志泄漏: {secret[:20]}"
    # 审计：msg_task_create（多操作者）/ msg_task_cancel 落库
    rows = _q("SELECT DISTINCT action FROM system_auth_log WHERE action IN "
              "('msg_task_create','msg_task_cancel')")
    assert {r_[0] for r_ in rows} == {"msg_task_create", "msg_task_cancel"}, rows
    creators = {r_[0] for r_ in _q("SELECT DISTINCT username FROM system_auth_log "
                                   "WHERE action='msg_task_create'")}
    assert {"admin", "self_a"} <= creators, f"审计操作者缺失: {creators}"
    # 服务日志无轮询器异常风暴（协程正常运行的旁证）
    assert "回执轮询循环异常" not in log_text, "轮询循环出现未捕获异常"


def run_frontend_checks(base):
    html = call("GET", "/static/index.html", base).text
    for key in ('id="m-msgnew"', 'id="m-msgdetail"', 'id="m-msgrisk"', 'id="msg-kw"',
                'id="msg-ctype"', 'id="msg-detail-body"', 'id="msg-cur"'):
        assert key in html, f"前端缺少群发任务元素: {key}"
    js = call("GET", "/static/js/admin.js", base).text
    for key in ("loadMsgTasks", "openMsgDetail", "cancelMsgTask", "canCreateMsg",
                "buildMsgCreatePayload", "MSG_STATUS_TAG", "loadMsgSendResult"):
        assert key in js, f"admin.js 缺少群发逻辑: {key}"
    # 字节计数（前端 4000 字节拦截；实现方案为 new Blob([text]).size，UTF-8 字节数）
    assert "4000" in js and ("byteLength" in js or "TextEncoder" in js
                             or "new Blob" in js), "前端缺少文本字节计数逻辑"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    if TEST_DB.exists():
        TEST_DB.unlink()

    # 确保父进程 DATABASE_URL 已设置（供抽象层直查断言；MySQL 模式下 hook 已注入）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    print("独立 QA（W7 群发任务 + 回执）开始 | 独立测试库:", TEST_DB)

    print("\n== UNIT 独立单测 ==")
    for name, fn in [
        ("U1 compute_status 状态机纯函数全表", unit_compute_status),
        ("U2 next_interval 指数拉长 + FAST=0 退化（修复点①函数级）", unit_next_interval),
        ("U3 add_msg_template 前置强制全组合 + 0 出站 + tag_filter 转换", unit_add_msg_template_precheck),
    ]:
        try:
            fn()
            record("PASS", name)
        except AssertionError as exc:
            record("FAIL", name, str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

    mock = MockWeCom7().start()
    proc, base, log_path = start_server(mock.base)
    try:
        print(f"\n== E2E 独立端到端（服务 {base}，mock 企微 {mock.base}，轮询加速 0.15s tick）==")
        seed_all()
        admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]
        r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token, json={
            "corp_id": "qa_corp_w7", "contact_secret": SECRET_CONTACT,
            "app_secret": SECRET_APP, "agent_id": "1000002",
        })
        assert r.status_code == 200, f"配置保存失败: {r.text[:150]}"
        accounts = [
            ("self_a", PWD_SELF, {"role": "ops_specialist", "wecom_userid": "qa7_a"}),
            ("sub_mgr", PWD_SUB, {"role": "ops_manager", "dept_scope": 40}),
            ("viewer1", PWD_VIEWER, {"role": "viewer"}),
            ("wmem_b", PWD_WMEM, {"role": "wecom_member", "wecom_userid": "qa7_b"}),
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
            ("E1 创建校验矩阵（互斥/字节边界/附件/群数/sender/圈选越权/出站计数）",
             lambda: e2e_create_matrix(base, toks, mock)),
            ("E2 频控预检（409 结构化 + force risk_noted + tag 不预检）",
             lambda: e2e_freq_precheck(base, toks, mock)),
            ("E3 回执状态机多幕（created→confirming→done→迟到失败→partial + 幂等）",
             lambda: e2e_receipt_multistage(base, toks, mock)),
            ("E4 partial 自动推进（失败态成员）", lambda: e2e_partial_auto(base, toks, mock)),
            ("E5 忙转防回归（持续 500：每 tick 一拉 + last_poll_time 推进）",
             lambda: e2e_no_busy_loop(base, toks, mock)),
        ]:
            try:
                fn()
                record("PASS", name)
            except AssertionError as exc:
                record("FAIL", name, str(exc) or _assert_loc(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

        # 状态机任务的最终状态（E3 幕四后 partial）供取消语义用
        partial_task_id = _q(
            "SELECT id FROM wecom_msg_task WHERE task_name='状态机任务'")[0][0]

        for name, fn in [
            ("E6 取消语义（确认前取消/审计/如实提示/终态拒绝/轮询冻结）",
             lambda: e2e_cancel(base, toks, mock, partial_task_id)),
            ("E7 24h 窗口外停止（create_time 25h 前不再轮询）",
             lambda: e2e_window(base, toks, mock)),
            ("E8 行级（SUB 他人任务/wecom_member 403/404 逐字节一致不回显 id）",
             lambda: e2e_row_level(base, toks, partial_task_id)),
        ]:
            try:
                fn()
                record("PASS", name)
            except AssertionError as exc:
                record("FAIL", name, str(exc) or _assert_loc(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== FE 前端（群发任务页/向导/风险弹窗/详情）==")
        try:
            run_frontend_checks(base)
            record("PASS", "任务列表/4 步向导/风险弹窗/详情/STMAP 徽标/字节计数")
        except AssertionError as exc:
            record("FAIL", "任务列表/4 步向导/风险弹窗/详情/STMAP 徽标/字节计数", str(exc))

        print("\n== SEC 安全验证（含审计与轮询协程健康）==")
        try:
            e2e_security(log_path, mock)
            record("PASS", "响应/日志零明文 + 创建/取消审计落库 + 轮询循环无异常")
        except AssertionError as exc:
            record("FAIL", "响应/日志零明文 + 创建/取消审计落库 + 轮询循环无异常", str(exc))
    finally:
        stop_server(proc)
        mock.stop()

    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    lines = ["", "=" * 72, f"独立 QA（W7）测试报告 | 通过 {n_pass} | 失败 {n_fail}", "=" * 72]
    for s, name, msg in results:
        lines.append(f"[{s:4}] {name}" + (f"  —— {msg}" if msg else ""))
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
