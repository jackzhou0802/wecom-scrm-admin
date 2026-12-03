# -*- coding: utf-8 -*-
"""QA 验证脚本：W9 客户分配/转移 + 获客自动化（M5 收官包）。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w9_transfers.py

覆盖：
  UNIT-A 防腐层 TransferClient（mock httpx）：transfer 请求体（handover/takeover/
        external_userid 去重/开场白）与逐客户 customer 列表透传、空列表/超限不出站、
        groupchat/transfer failed_chat_list、get_unassigned_list 分页体、
        transfer_result、contactway normalize_config 约束 + 四接口路径
  UNIT-B 逐客户 errcode 成功口径（0/81051 done，其余 failed）常量固化
  E2E（本地 mock 企微 HTTP 服务 + 独立库 + 空闲端口）：
        E2E-1 权限预检（wecom_member/viewer 403）
        E2E-2 待分配池（离职成员 status=0 本地口径 + 行级：SUB/SELF 不可见离职成员）
        E2E-3 获客活码 CRUD（写回企微 + config_id/二维码回显 + 修改/删除同步 +
              未入库成员提示 + 已删再删 400）
        E2E-4 客户分配全链路（逐客户 errcode 如实：成功 rewritten / 81052 失败原关系不变 /
              本地无跟进未出站 / 重复分配 502 / 释放语义 released / 200 部分成功）
        E2E-5 在职转接（本地前置校验 81054 拦截不出站 + 成功释放 + 离职/在职成员错用 400）
        E2E-6 批级失败（transfer 整批 errcode → 502 逐项失败 + 原关系不变）
        E2E-7 客户群转移（failed_chat_list 语义 + 本地非群主拦截 + 本地即时改群主）
        E2E-8 转移记录行级矩阵（ALL/SUB/SELF/DEPT）+ 审计落库
  FE    客户分配/获客活码页面与弹窗关键元素
  SEC   服务日志无 secret/token 明文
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

# 环境准备：导入 app 前注入（重试加速 + 测试 KEK；E2E 服务子进程同样注入）
KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w9_transfers.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w9_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ["SCRM_SYNC_RETRY_BASE"] = "0.05"
os.environ["SCRM_SYNC_RETRY_MAX"] = "2"

import httpx  # noqa: E402

results = []
resp_bodies = []

ADMIN_PASSWORD = "W9AdminPass_Qa123"
SECRET_CONTACT = "QAW9ContactSecret_7tR2vL0"
SECRET_APP = "QAW9AppSecret_9zK4mQ1"
MOCK_TOKEN = "mock-w9-token"

PWD_SELF1 = "W9SelfOne_456"
PWD_SUB1 = "W9SubOne_012"
PWD_LEADER1 = "W9LeaderOne_678"
PWD_VIEWER1 = "W9ViewerOne_789"
PWD_WMEM1 = "W9WmemOne_345"

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
SYNC_BASE = "/api/v1/wecom/sync"
TRANSFER_BASE = "/api/v1/wecom/transfers"
CW_BASE = "/api/v1/wecom/contact-ways"
CONFIG_BASE = "/api/v1/wecom/config"

CORP_ID = "wwW9CorpId000009"

# ---------------------------------------------------------------------------
# 组织数据：部门 local id 1..5（同 W8 口径）；成员 zhangsan/lisi/wangwu 在职，
# zhaoliu 离职（status=0，待分配来源，挂总部 dept1）
# ---------------------------------------------------------------------------
SEED_DEPTS = [
    (1, "总部", None, 1, 0),
    (10, "成都宝悦", 1, 2, 1),
    (101, "宝悦销售组", 2, 3, 0),
    (11, "成都宝创", 1, 4, 1),
    (111, "宝创销售组", 4, 5, 0),
]
# (userid, name, dept_wecom_ids, status)  1=在职 0=离职
SEED_MEMBERS = [
    ("zhangsan", "张三", [2, 3], 1),
    ("lisi", "李四", [3], 1),
    ("wangwu", "王五", [5], 1),
    ("zhaoliu", "赵六（离职）", [1], 0),
]
SEED_CUSTOMERS = [
    ("wmW9E1aaaa", "客户陈一"),
    ("wmW9E2bbbb", "客户孙二"),
    ("wmW9E3cccc", "客户王三"),
    ("wmW9E4dddd", "客户周四"),
]
# 有效跟进（member 与 SEED_MEMBERS 顺序对应 local id：zhangsan=1 lisi=2 wangwu=3 zhaoliu=4）
# zhaoliu→E1/E2（待分配池 2 个客户）；lisi→E2/E3；zhangsan→E3/E4；wangwu→E4
SEED_FOLLOWS = [
    ("zhaoliu", 4, "wmW9E1aaaa", 1),
    ("zhaoliu", 4, "wmW9E2bbbb", 1),
    ("zhangsan", 1, "wmW9E3cccc", 1),
    ("lisi", 2, "wmW9E3cccc", 1),
    ("lisi", 2, "wmW9E2bbbb", 1),
    ("wangwu", 3, "wmW9E4dddd", 1),
    ("zhangsan", 1, "wmW9E4dddd", 1),
]
SEED_GROUPS = [
    ("wrW9G1gggg", "宝悦客户群A", "zhaoliu", 5, 1),   # 离职群主 → 待转移
    ("wrW9G2hhhh", "宝创客户群B", "lisi", 8, 1),
]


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


def call(method, path, base, token=None, **kw):
    headers = kw.pop("headers", {})
    if token:
        headers.setdefault("Authorization", f"Bearer {token}")
    r = httpx.request(method, f"{base}{path}", timeout=kw.pop("timeout", 30),
                      headers=headers, **kw)
    resp_bodies.append(r.text)
    return r


def login(base: str, username: str, password: str):
    return call("POST", f"{AUTH_BASE}/login", base, json={"username": username, "password": password})


# ===========================================================================
# UNIT-A：TransferClient / ContactWayClient（mock httpx 响应）
# ===========================================================================
class StubResponse:
    def __init__(self, data: dict):
        self._data = data

    def json(self) -> dict:
        return self._data


class StubHttpClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []  # (method, url, params, json)

    async def post(self, url, params=None, json=None, timeout=None):
        self.requests.append(("POST", url, dict(params or {}), json))
        if not self.responses:
            raise AssertionError("StubHttpClient 响应队列已耗尽")
        return self.responses.pop(0)


class StubTokenStore:
    def __init__(self):
        self.invalidated = []

    async def get_valid_token(self, config_id, scope, corp_id, corp_secret):
        assert scope == "contact", f"客户继承接口必须用 contact scope: {scope}"
        from wecom_client.token import TokenResult
        return TokenResult(success=True, errcode=0, errmsg="ok", error_type="success",
                           elapsed_ms=0, access_token="FAKE_W9_TOKEN")

    def invalidate(self, config_id, scope=None):
        self.invalidated.append((config_id, scope))


def _transfer_client_with(stub):
    from wecom_client.transfer import TransferClient
    return TransferClient(1, "corp", "secret", http_client=stub, store=StubTokenStore())


def _cway_client_with(stub):
    from wecom_client.contactway import ContactWayClient
    return ContactWayClient(1, "corp", "secret", http_client=stub, store=StubTokenStore())


def unit_transfer_client():
    from wecom_client.contacts import WeComApiError
    from wecom_client.token import WECOM_API_BASE
    from wecom_client.transfer import (
        TRANSFER_CUSTOMER_PATH,
        TRANSFER_GROUPCHAT_PATH,
        TRANSFER_RESULT_PATH,
        UNASSIGNED_LIST_PATH,
    )

    # ① transfer：请求体（handover/takeover/external_userid 去重/开场白）+ 逐客户透传
    stub = StubHttpClient([StubResponse({"errcode": 0, "errmsg": "ok", "customer": [
        {"external_userid": "wmE1", "errcode": 0},
        {"external_userid": "wmE2", "errcode": 81052},
    ]})])
    client = _transfer_client_with(stub)
    resp = run_async(client.transfer_customer("u_from", "u_to",
                                              ["wmE1", "wmE2", "wmE1"], "欢迎语"))
    method, url, params, body = stub.requests[0]
    assert method == "POST" and url == f"{WECOM_API_BASE}{TRANSFER_CUSTOMER_PATH}"
    assert "access_token" in params
    assert body["handover_userid"] == "u_from" and body["takeover_userid"] == "u_to"
    assert body["external_userid"] == ["wmE1", "wmE2"], body      # 去重保序
    assert body["transfer_success_msg"] == "欢迎语"
    assert resp[1]["errcode"] == 81052                            # 逐客户原样透传

    # ② transfer：无开场白 → 无该键
    stub = StubHttpClient([StubResponse({"errcode": 0, "customer": []})])
    client = _transfer_client_with(stub)
    run_async(client.transfer_customer("a", "b", ["wmE1"]))
    assert "transfer_success_msg" not in stub.requests[0][3]

    # ③ transfer：空列表 / 超限 → 不出站
    try:
        run_async(_transfer_client_with(StubHttpClient([])).transfer_customer("a", "b", []))
        raise AssertionError("空 external_userid 应抛错")
    except WeComApiError:
        pass
    try:
        run_async(_transfer_client_with(StubHttpClient([])).transfer_customer(
            "a", "b", [f"e{i}" for i in range(1001)]))
        raise AssertionError("超限应抛错")
    except WeComApiError:
        pass

    # ④ groupchat/transfer：返回 failed_chat_list
    stub = StubHttpClient([StubResponse({"errcode": 0, "failed_chat_list": ["c1"]})])
    client = _transfer_client_with(stub)
    failed = run_async(client.transfer_group(["c1", "c2", "c1"], "new_owner"))
    method, url, params, body = stub.requests[0]
    assert url == f"{WECOM_API_BASE}{TRANSFER_GROUPCHAT_PATH}"
    assert body["chat_id_list"] == ["c1", "c2"] and body["new_owner"] == "new_owner"
    assert failed == ["c1"]
    # 空 chat_ids / 空 owner → 不出站
    for bad in (lambda: client.transfer_group([], "o"), lambda: client.transfer_group(["c"], "")):
        try:
            run_async(_transfer_client_with(StubHttpClient([])) and bad())
            raise AssertionError("空参数应抛错")
        except WeComApiError:
            pass

    # ⑤ get_unassigned_list：默认 page_size=1000；带 page_id
    stub = StubHttpClient([StubResponse({"errcode": 0, "info": [
        {"handover_userid": "u1", "external_userid": "wmE9"}], "is_last": True})])
    client = _transfer_client_with(stub)
    resp = run_async(client.get_unassigned_list("p2", 500))
    body = stub.requests[0][3]
    assert body["page_size"] == 500 and body["page_id"] == "p2"
    assert resp["info"][0]["handover_userid"] == "u1" and resp["is_last"] is True
    stub = StubHttpClient([StubResponse({"errcode": 0})])
    run_async(_transfer_client_with(stub).get_unassigned_list())
    assert stub.requests[0][3] == {"page_size": 1000}

    # ⑥ transfer_result：handover/takeover + cursor
    stub = StubHttpClient([StubResponse({"errcode": 0, "customer": [
        {"external_userid": "wmE1", "status": 0}]})])
    run_async(_transfer_client_with(stub).transfer_result("a", "b", "cur1"))
    body = stub.requests[0][3]
    assert body == {"handover_userid": "a", "takeover_userid": "b", "cursor": "cur1"}

    # ⑦ TransferClient 路径归属（URL 均在 externalcontact 域下）
    assert UNASSIGNED_LIST_PATH == "/cgi-bin/externalcontact/get_unassigned_list"
    assert TRANSFER_CUSTOMER_PATH == "/cgi-bin/externalcontact/transfer"
    assert TRANSFER_RESULT_PATH == "/cgi-bin/externalcontact/transfer_result"


def unit_contactway_client():
    from wecom_client.contacts import WeComApiError
    from wecom_client.contactway import (
        CONTACT_WAY_ADD_PATH,
        CONTACT_WAY_DEL_PATH,
        CONTACT_WAY_GET_PATH,
        CONTACT_WAY_UPDATE_PATH,
    )
    from wecom_client.token import WECOM_API_BASE

    # ① normalize_config：type=1 取第一个成员；type=2 全量；auto_add_tag 透传
    cfg = _cway_client_with(StubHttpClient([])).normalize_config(
        1, 1, ["u1", "u2"], remark="活码A", skip_verify=True, state="ch1",
        auto_tag_ids=["etT1"])
    assert cfg["user"] == ["u1"] and cfg["type"] == 1 and cfg["scene"] == 1
    assert cfg["remark"] == "活码A" and cfg["skip_verify"] is True and cfg["state"] == "ch1"
    assert cfg["auto_add_tag"] == ["etT1"]
    cfg2 = _cway_client_with(StubHttpClient([])).normalize_config(2, 1, ["u1", "u2", "u1"])
    assert cfg2["user"] == ["u1", "u2"]
    # 约束：空成员 / 非法 type / 非法 scene
    for bad in (
        lambda: _cway_client_with(StubHttpClient([])).normalize_config(1, 1, []),
        lambda: _cway_client_with(StubHttpClient([])).normalize_config(3, 1, ["u1"]),
        lambda: _cway_client_with(StubHttpClient([])).normalize_config(1, 3, ["u1"]),
    ):
        try:
            bad()
            raise AssertionError("非法 config 应抛错")
        except WeComApiError:
            pass

    # ② add：返回 config_id + qr_code；缺 config_id 抛错
    stub = StubHttpClient([StubResponse({"errcode": 0, "config_id": "cw_1",
                                         "qr_code": "https://qr/x.png"})])
    client = _cway_client_with(stub)
    data = run_async(client.add_contact_way({"type": 1, "scene": 1, "user": ["u1"]}))
    method, url, params, body = stub.requests[0]
    assert url == f"{WECOM_API_BASE}{CONTACT_WAY_ADD_PATH}" and body["config"]["type"] == 1
    assert data == {"config_id": "cw_1", "qr_code": "https://qr/x.png"}
    try:
        run_async(_cway_client_with(StubHttpClient([
            StubResponse({"errcode": 0})])).add_contact_way({"user": ["u1"]}))
        raise AssertionError("缺 config_id 应抛错")
    except WeComApiError:
        pass

    # ③ update / del / get 路径与请求体
    stub = StubHttpClient([StubResponse({"errcode": 0})])
    run_async(_cway_client_with(stub).update_contact_way("cw_1", {"type": 2}))
    assert stub.requests[0][1] == f"{WECOM_API_BASE}{CONTACT_WAY_UPDATE_PATH}"
    assert stub.requests[0][3] == {"config_id": "cw_1", "config": {"type": 2}}
    stub = StubHttpClient([StubResponse({"errcode": 0})])
    run_async(_cway_client_with(stub).del_contact_way("cw_1"))
    assert stub.requests[0][1] == f"{WECOM_API_BASE}{CONTACT_WAY_DEL_PATH}"
    assert stub.requests[0][3] == {"config_id": "cw_1"}
    stub = StubHttpClient([StubResponse({"errcode": 0, "config": {"user": ["u1"]}})])
    run_async(_cway_client_with(stub).get_contact_way("cw_1"))
    assert stub.requests[0][1] == f"{WECOM_API_BASE}{CONTACT_WAY_GET_PATH}"


def unit_errcode_semantics():
    """逐客户 errcode 成功口径：0/81051=done，其余=failed（联调口径固化）。"""
    from wecom_client.transfer import TRANSFER_OK_ERRCODES
    assert 0 in TRANSFER_OK_ERRCODES and 81051 in TRANSFER_OK_ERRCODES
    for bad in (81052, 81053, 81054, 40058):
        assert bad not in TRANSFER_OK_ERRCODES


# ===========================================================================
# mock 企微 HTTP 服务（E2E：gettoken + transfer/groupchat/transfer + 活码四接口）
# ===========================================================================
class MockWeComTransfer:
    """本地 mock 企微服务：逐客户 errcode / failed_chat_list / 活码全部可编程。"""

    def __init__(self):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.lock = threading.Lock()
        self.transfer_map = {}       # (handover, takeover) -> {external_userid: errcode}
        self.transfer_batch_err = None   # {"errcode": x, "errmsg": y} → 整批失败
        self.transfer_calls = []     # [(handover, takeover, [ext...], msg)]
        self.group_failed = set()    # 每次命中 failed_chat_list 的 chat_id
        self.group_calls = []        # [(chat_ids, new_owner)]
        self.cway_counter = 0
        self.cway_store = {}         # config_id -> config（含 qr_code/user）
        self.cway_updates = []       # [(config_id, config)]
        self.cway_deleted = []       # [config_id]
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
                parsed = urlparse(self.path)
                if parsed.path == "/cgi-bin/gettoken":
                    self._send({"errcode": 0, "errmsg": "ok", "access_token": MOCK_TOKEN})
                else:
                    self._send({"errcode": 404, "errmsg": "no such api"})

            def do_POST(self):
                parsed = urlparse(self.path)
                q = parse_qs(parsed.query)
                token = q.get("access_token", [""])[0]
                if token != MOCK_TOKEN:
                    self._send({"errcode": 40014, "errmsg": "invalid access_token"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if parsed.path == "/cgi-bin/externalcontact/transfer":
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
                elif parsed.path == "/cgi-bin/externalcontact/groupchat/transfer":
                    with server.lock:
                        chat_ids = list(body.get("chat_id_list") or [])
                        server.group_calls.append((chat_ids, body.get("new_owner")))
                        failed = [c for c in chat_ids if c in server.group_failed]
                    self._send({"errcode": 0, "errmsg": "ok", "failed_chat_list": failed})
                elif parsed.path == "/cgi-bin/externalcontact/add_contact_way":
                    with server.lock:
                        server.cway_counter += 1
                        config_id = f"cw_cfg_{server.cway_counter}"
                        config = dict(body.get("config") or {})
                        config["qr_code"] = f"https://qr.w9mock/{server.cway_counter}.png"
                        server.cway_store[config_id] = config
                    self._send({"errcode": 0, "errmsg": "ok",
                                "config_id": config_id, "qr_code": config["qr_code"]})
                elif parsed.path == "/cgi-bin/externalcontact/update_contact_way":
                    with server.lock:
                        config_id = body.get("config_id")
                        config = dict(body.get("config") or {})
                        if config_id in server.cway_store:
                            server.cway_store[config_id].update(config)
                            server.cway_updates.append((config_id, config))
                    self._send({"errcode": 0, "errmsg": "ok"})
                elif parsed.path == "/cgi-bin/externalcontact/del_contact_way":
                    with server.lock:
                        server.cway_deleted.append(body.get("config_id"))
                        server.cway_store.pop(body.get("config_id"), None)
                    self._send({"errcode": 0, "errmsg": "ok"})
                elif parsed.path == "/cgi-bin/externalcontact/get_contact_way":
                    with server.lock:
                        config = dict(server.cway_store.get(body.get("config_id"), {}))
                    self._send({"errcode": 0, "errmsg": "ok", "config": config})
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


# ===========================================================================
# E2E：服务子进程（独立库 + 空闲端口 + mock 企微）
# ===========================================================================
def start_server(wecom_base: str):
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
        "SCRM_MSG_POLL_BASE_SECONDS": "0.2",
        "SCRM_MSG_POLL_FAST_ROUNDS": "2",
        "SCRM_MSG_POLL_MAX_SECONDS": "0.4",
        "SCRM_MSG_POLL_WINDOW_HOURS": "24",
        "SCRM_MSG_POLL_TICK_SECONDS": "0.2",
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "w9_server.log"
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


def seed_org():
    """直插组织 + 客户 + 跟进 + 群（含离职成员 zhaoliu status=0）——不触外网。"""
    from tests._qa_db_hook import qa_execute
    db_url = _db_url()
    now = "2026-11-22 10:00:00"

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=db_url)

    for wecom_id, name, parent, order, is_store in SEED_DEPTS:
        _ex(
            "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,order_no,"
            "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (wecom_id, name, parent, wecom_id, order, is_store, name, now, now, now))
    for userid, name, dept_list, status in SEED_MEMBERS:
        _ex(
            "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,is_leader,"
            "status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,NULL,?,NULL,0,?,?,'admin',?,'admin',?,0)",
            (userid, name, dept_list[0], status, now, now, now))
        for dep in dept_list:
            _ex(
                "INSERT INTO wecom_member_dept (member_id,department_id) VALUES "
                "((SELECT id FROM wecom_member WHERE wecom_userid=?), ?)", (userid, dep))
    for euid, name in SEED_CUSTOMERS:
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,type,gender,unionid_enc,unionid_blind,"
            "corp_name,corp_full_name,add_way,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,NULL,NULL,NULL,NULL,NULL,1,1,?,'admin',?,'admin',?,0)",
            (euid, name, now, now, now))
    for wecom_userid, member_local, euid, status in SEED_FOLLOWS:
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,wecom_userid,"
            "follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,?,?,NULL,1,?,NULL,"
            "NULL,NULL,1,?,'admin',?,'admin',?,0)",
            (euid, euid, member_local, wecom_userid, now, now, now, now))
    for chat_id, name, owner, member_count, status in SEED_GROUPS:
        _ex(
            "INSERT INTO wecom_group_chat (chat_id,name,owner,owner_member_id,member_count,"
            "notice,create_time,status,sync_time,creator,create_time_audit,updater,update_time,deleted)"
            " VALUES (?,?,?,(SELECT id FROM wecom_member WHERE wecom_userid=?),?,NULL,?,1,?,'admin',?,'admin',?,0)",
            (chat_id, name, owner, owner, member_count, now, now, now, now))


def _db_url():
    """MySQL 模式走注入 DSN，sqlite 模式走 TEST_DB 文件。"""
    db_url = os.environ.get("DATABASE_URL", "")
    return db_url if db_url.startswith("mysql") else f"sqlite:///{TEST_DB.as_posix()}"


def _db_exec(sql, params=()):
    from tests._qa_db_hook import qa_execute
    qa_execute(sql, params, db_url=_db_url())


def _db_one(sql, params=()):
    from tests._qa_db_hook import qa_query
    rows = qa_query(sql, params, db_url=_db_url())
    return rows[0] if rows else None


def _db_all(sql, params=()):
    from tests._qa_db_hook import qa_query
    return qa_query(sql, params, db_url=_db_url())


def run_e2e(base: str, mock: MockWeComTransfer):
    admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]

    # ---------------- 接入配置（活码/分配出站依赖 contact secret） ----------------
    r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token,
             json={"corp_id": CORP_ID, "contact_secret": SECRET_CONTACT,
                   "app_secret": SECRET_APP, "agent_id": "1000002"})
    assert r.status_code == 200, f"配置保存失败: {r.text[:150]}"

    # ---------------- 数据准备 + 账号 ----------------
    seed_org()
    accounts = [
        ("self1", PWD_SELF1, {"role": "ops_specialist", "wecom_userid": "zhangsan"}),
        ("sub1", PWD_SUB1, {"role": "ops_manager", "dept_scope": 10}),
        ("leader1", PWD_LEADER1, {"role": "store_leader", "dept_scope": 10}),
        ("viewer1", PWD_VIEWER1, {"role": "viewer", "wecom_userid": "lisi"}),
        ("wmem1", PWD_WMEM1, {"role": "wecom_member", "wecom_userid": "wangwu"}),
    ]
    for username, password, extra in accounts:
        r = call("POST", f"{USERS_BASE}", base, token=admin_token,
                 json={"username": username, "password": password, **extra})
        assert r.status_code == 200, f"创建 {username} 失败: {r.text[:150]}"
    toks = {}
    for username, password, _ in accounts:
        toks[username] = login(base, username, password).json()["token"]

    # ---------------- E2E-1 权限预检 ----------------
    r = call("GET", f"{TRANSFER_BASE}/pending", base, token=toks["wmem1"])
    assert r.status_code == 403, "wecom_member 无 wecom:transfer:read 应 403"
    record("PASS", "E2E-1a wecom_member 待分配池 403")
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=toks["viewer1"],
             json={"from_userid": "zhaoliu", "to_userid": "zhangsan",
                   "external_userids": ["wmW9E1aaaa"]})
    assert r.status_code == 403, "viewer 无 wecom:transfer:exec 应 403"
    r = call("POST", f"{TRANSFER_BASE}/group", base, token=toks["self1"],
             json={"from_userid": "zhaoliu", "new_owner": "zhangsan", "chat_ids": ["wrW9G1gggg"]})
    assert r.status_code == 403, "ops_specialist 无 wecom:transfer:exec 应 403"
    r = call("POST", CW_BASE, base, token=toks["leader1"],
             json={"way_name": "x", "user": ["zhangsan"]})
    assert r.status_code == 403, "store_leader 无 wecom:contactway:config 应 403"
    record("PASS", "E2E-1b viewer/ops_specialist 执行 403 + leader 活码 403")

    # ---------------- E2E-2 待分配池（本地口径 + 行级） ----------------
    r = call("GET", f"{TRANSFER_BASE}/pending", base, token=admin_token)
    assert r.status_code == 200
    pool = r.json()
    assert len(pool["resigned_members"]) == 1, pool["resigned_members"]
    zm = pool["resigned_members"][0]
    assert zm["from_userid"] == "zhaoliu" and zm["customer_count"] == 2 and zm["group_count"] == 1, zm
    pool_custs = {c["external_userid"]: c for c in pool["customers"]}
    assert set(pool_custs) == {"wmW9E1aaaa", "wmW9E2bbbb"}
    assert all(c["from_userid"] == "zhaoliu" for c in pool_custs.values())
    assert [g["chat_id"] for g in pool["groups"]] == ["wrW9G1gggg"]
    assert pool["total"] == 3
    record("PASS", "E2E-2a admin 待分配池：zhaoliu 2 客户 + 1 群（本地口径核算）")

    r = call("GET", f"{TRANSFER_BASE}/pending", base, token=toks["sub1"])
    assert r.status_code == 200 and r.json()["total"] == 0, "sub1(SUB 部门10) 不可见离职成员 zhaoliu"
    r = call("GET", f"{TRANSFER_BASE}/pending", base, token=toks["self1"])
    assert r.status_code == 200 and r.json()["total"] == 0, "self1(SELF zhangsan) 不可见 zhaoliu"
    record("PASS", "E2E-2b 行级：SUB/SELF 档待分配池为空")

    # ---------------- E2E-3 获客活码 CRUD ----------------
    cway_body = {
        "way_name": "门店获客码", "way_type": 2, "scene": 1,
        "user": ["zhangsan", "lisi"], "skip_verify": True,
        "state": "w9channel", "auto_tag_ids": ["etTagX1", "etTagX2"],
    }
    r = call("POST", CW_BASE, base, token=admin_token, json=cway_body)
    assert r.status_code == 200, r.text[:200]
    cway = r.json()
    assert cway["config_id"].startswith("cw_cfg_") and cway["qr_code_url"].startswith("https://qr.w9mock/")
    way_id = cway["id"]
    row = _db_one("SELECT config_id,way_name,qr_code_url,member_userids,auto_tag_ids,state,skip_verify"
                  " FROM wecom_contact_way WHERE id=?", (way_id,))
    assert row[0] == cway["config_id"] and row[1] == "门店获客码"
    assert row[2] == cway["qr_code_url"]
    assert json.loads(row[3]) == ["zhangsan", "lisi"]
    assert json.loads(row[4]) == ["etTagX1", "etTagX2"]
    assert row[5] == "w9channel" and row[6] == 1
    # 企微收到的 config：type=2 全量成员 + auto_add_tag
    sent_cfg = list(mock.cway_store.values())[0]
    assert sent_cfg["user"] == ["zhangsan", "lisi"] and sent_cfg["auto_add_tag"] == ["etTagX1", "etTagX2"]
    assert sent_cfg["remark"] == "门店获客码" and sent_cfg["skip_verify"] is True
    record("PASS", "E2E-3a 活码创建：写回企微 + config_id/二维码/JSON 列落库")

    r = call("POST", CW_BASE, base, token=admin_token,
             json={"way_name": "缺成员", "user": []})
    assert r.status_code == 422, "user 空列表应 422"
    record("PASS", "E2E-3b 活码创建校验 422（user 必填）")

    # 修改：写回企微（config_id + 全量 config）+ 本地同步
    upd = dict(cway_body)
    upd["way_name"] = "门店获客码V2"
    upd["user"] = ["zhangsan"]
    r = call("PUT", f"{CW_BASE}/{way_id}", base, token=admin_token, json=upd)
    assert r.status_code == 200, r.text[:200]
    assert len(mock.cway_updates) == 1
    upd_cfg_id, upd_cfg = mock.cway_updates[0]
    assert upd_cfg_id == cway["config_id"] and upd_cfg["remark"] == "门店获客码V2"
    assert upd_cfg["user"] == ["zhangsan"] and upd_cfg["type"] == 2
    row = _db_one("SELECT way_name,member_userids FROM wecom_contact_way WHERE id=?", (way_id,))
    assert row[0] == "门店获客码V2" and json.loads(row[1]) == ["zhangsan"]
    record("PASS", "E2E-3c 活码修改：写回企微全量 config + 本地同步")

    # 详情：企微最新 config 合并回显
    r = call("GET", f"{CW_BASE}/{way_id}", base, token=admin_token)
    assert r.status_code == 200
    detail = r.json()
    assert detail["config_id"] == cway["config_id"]
    assert detail["user"] == ["zhangsan"] and detail["way_name"] == "门店获客码V2"
    assert detail["qr_code_url"].startswith("https://qr.w9mock/")
    record("PASS", "E2E-3d 活码详情：企微 get_contact_way 合并回显")

    # 列表 + 删除
    r = call("GET", CW_BASE, base, token=admin_token)
    assert r.status_code == 200 and r.json()["total"] == 1
    r = call("DELETE", f"{CW_BASE}/{way_id}", base, token=admin_token)
    assert r.status_code == 200 and r.json()["status"] == 0
    assert mock.cway_deleted == [cway["config_id"]]
    r = call("DELETE", f"{CW_BASE}/{way_id}", base, token=admin_token)
    assert r.status_code == 400, "已删除活码再删应 400"
    row = _db_one("SELECT status FROM wecom_contact_way WHERE id=?", (way_id,))
    assert row[0] == 0, "本地软删保留历史"
    record("PASS", "E2E-3e 活码删除：写回企微 + 本地软删 + 重复删除 400")

    # ---------------- E2E-4 客户分配全链路（逐客户 errcode 如实） ----------------
    mock.transfer_map[("zhaoliu", "zhangsan")] = {
        "wmW9E1aaaa": 0, "wmW9E2bbbb": 81052,
    }
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=admin_token,
             json={"from_userid": "zhaoliu", "to_userid": "zhangsan",
                   "external_userids": ["wmW9E1aaaa", "wmW9E2bbbb", "wmW9E9zzzz"],
                   "transfer_success_msg": "后续由张三为您服务"})
    assert r.status_code == 200, f"部分成功应 200: {r.text[:200]}"
    data = r.json()
    by_ext = {x["external_userid"]: x for x in data["results"]}
    assert data["success_count"] == 1 and data["failed_count"] == 2, data
    # E1 成功：errcode 0 + 本地改写（zhangsan 无 E1 行 → rewritten）
    assert by_ext["wmW9E1aaaa"]["status"] == "success"
    assert by_ext["wmW9E1aaaa"]["errcode"] == 0
    assert by_ext["wmW9E1aaaa"]["local_action"] == "rewritten", by_ext["wmW9E1aaaa"]
    row = _db_one("SELECT wecom_userid,member_id,status FROM wecom_customer_follow"
                  " WHERE external_userid='wmW9E1aaaa'")
    assert row[0] == "zhangsan" and row[2] == 1, "E1 关系即时改写为 zhangsan"
    member_id = _db_one("SELECT id FROM wecom_member WHERE wecom_userid='zhangsan'")[0]
    assert row[1] == member_id, "member_id 同步指向 zhangsan"
    # E2 失败（81052 原成员无此客户——mock 语义）：原关系不变
    assert by_ext["wmW9E2bbbb"]["status"] == "failed"
    assert by_ext["wmW9E2bbbb"]["errcode"] == 81052
    row = _db_one("SELECT wecom_userid,status FROM wecom_customer_follow"
                  " WHERE external_userid='wmW9E2bbbb' AND wecom_userid='zhaoliu'")
    assert row is not None and row[1] == 1, "失败项 zhaoliu-E2 关系保持不变"
    # E9 本地无跟进关系 → 未出站失败
    assert by_ext["wmW9E9zzzz"]["status"] == "failed"
    assert "本地校验" in (by_ext["wmW9E9zzzz"]["errmsg"] or "")
    assert len(mock.transfer_calls) == 1
    assert mock.transfer_calls[0][2] == ["wmW9E1aaaa", "wmW9E2bbbb"], "未出站项不进企微请求"
    assert mock.transfer_calls[0][3] == "后续由张三为您服务"
    record("PASS", "E2E-4a 离职分配：逐客户 errcode 如实（成功改写/81052 不变/本地拦截未出站）")

    # 记录逐项落库
    rec1 = _db_one("SELECT status,err_code FROM wecom_transfer_record WHERE external_userid='wmW9E1aaaa'")
    rec2 = _db_one("SELECT status,err_code FROM wecom_transfer_record WHERE external_userid='wmW9E2bbbb'")
    assert rec1[0] == "done" and rec1[1] == 0
    assert rec2[0] == "failed" and rec2[1] == 81052
    audit = _db_one("SELECT COUNT(*) FROM system_auth_log WHERE action='customer_transfer'")
    assert audit[0] >= 1, "分配操作落审计"
    record("PASS", "E2E-4b 转移记录逐项落库（done/failed + err_code）+ 审计")

    # 幂等重复分配：E1 已不在 zhaoliu 名下 → 本地拦截 502，无新记录
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=admin_token,
             json={"from_userid": "zhaoliu", "to_userid": "zhangsan",
                   "external_userids": ["wmW9E1aaaa"]})
    assert r.status_code == 502, "全部失败应 502"
    body = r.json()
    assert body["results"][0]["status"] == "failed" and "本地校验" in body["results"][0]["errmsg"]
    cnt = _db_one("SELECT COUNT(*) FROM wecom_transfer_record")[0]
    assert cnt == 2, f"本地拦截不落记录（当前 {cnt}）"
    record("PASS", "E2E-4c 幂等重复分配：本地拦截 502（不出站/不落记录）")

    # 释放语义：E2 分给 lisi（lisi 已有 E2 有效行 → zhaoliu 行解除、lisi 行保留）
    mock.transfer_map[("zhaoliu", "lisi")] = {"wmW9E2bbbb": 0}
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=admin_token,
             json={"from_userid": "zhaoliu", "to_userid": "lisi",
                   "external_userids": ["wmW9E2bbbb"]})
    assert r.status_code == 200
    item = r.json()["results"][0]
    assert item["status"] == "success" and item["local_action"] == "released", item
    row = _db_one("SELECT status FROM wecom_customer_follow"
                  " WHERE external_userid='wmW9E2bbbb' AND wecom_userid='zhaoliu'")
    assert row[0] == 0, "原跟进行解除（保历史）"
    row = _db_one("SELECT status FROM wecom_customer_follow"
                  " WHERE external_userid='wmW9E2bbbb' AND wecom_userid='lisi'")
    assert row[0] == 1, "接替人已有行保持有效"
    record("PASS", "E2E-4d 释放语义：接替人已有行 → 原行解除保历史")

    # 行级：sub1（SUB 部门10）不可见 zhaoliu → 执行 403
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=toks["sub1"],
             json={"from_userid": "zhaoliu", "to_userid": "zhangsan",
                   "external_userids": ["wmW9E1aaaa"]})
    assert r.status_code == 403, "可见域未覆盖移交方应 403"
    record("PASS", "E2E-4e 行级：执行要求可见域同时覆盖移交方与接替方")

    # ---------------- E2E-5 在职转接 ----------------
    # 离职/在职错用：/customer 要求离职成员
    r = call("POST", f"{TRANSFER_BASE}/customer", base, token=admin_token,
             json={"from_userid": "zhangsan", "to_userid": "lisi",
                   "external_userids": ["wmW9E3cccc"]})
    assert r.status_code == 400 and "离职" in r.text
    # /customer-active 要求在职成员
    r = call("POST", f"{TRANSFER_BASE}/customer-active", base, token=admin_token,
             json={"from_userid": "zhaoliu", "to_userid": "lisi",
                   "external_userids": ["wmW9E1aaaa"]})
    assert r.status_code == 400 and "在职" in r.text
    record("PASS", "E2E-5a 离职/在职成员错用端点 400")

    # 前置校验：接替成员非客户联系人（81054 语义）→ 本地拦截不出站
    calls_before = len(mock.transfer_calls)
    r = call("POST", f"{TRANSFER_BASE}/customer-active", base, token=admin_token,
             json={"from_userid": "wangwu", "to_userid": "lisi",
                   "external_userids": ["wmW9E4dddd"]})
    assert r.status_code == 502
    item = r.json()["results"][0]
    assert item["status"] == "failed" and "81054" in (item["errmsg"] or "")
    assert len(mock.transfer_calls) == calls_before, "本地拦截不出站"
    row = _db_one("SELECT status FROM wecom_customer_follow"
                  " WHERE external_userid='wmW9E4dddd' AND wecom_userid='wangwu'")
    assert row[0] == 1, "被拦截项原关系不变"
    record("PASS", "E2E-5b 在职转接前置校验：接替人非客户联系人本地拦截（不出站）")

    # 成功：zhangsan → lisi 转 E3（lisi 已有 E3 行 → released）
    mock.transfer_map[("zhangsan", "lisi")] = {"wmW9E3cccc": 0}
    r = call("POST", f"{TRANSFER_BASE}/customer-active", base, token=admin_token,
             json={"from_userid": "zhangsan", "to_userid": "lisi",
                   "external_userids": ["wmW9E3cccc"]})
    assert r.status_code == 200
    item = r.json()["results"][0]
    assert item["status"] == "success" and item["local_action"] == "released"
    row = _db_one("SELECT status FROM wecom_customer_follow"
                  " WHERE external_userid='wmW9E3cccc' AND wecom_userid='zhangsan'")
    assert row[0] == 0
    record("PASS", "E2E-5c 在职转接成功：释放语义 + 记录落库")

    # ---------------- E2E-6 批级失败（transfer 整批 errcode） ----------------
    mock.transfer_batch_err = {"errcode": 81013, "errmsg": "invalid userid: wangwu"}
    r = call("POST", f"{TRANSFER_BASE}/customer-active", base, token=admin_token,
             json={"from_userid": "wangwu", "to_userid": "zhangsan",
                   "external_userids": ["wmW9E4dddd"]})
    assert r.status_code == 502
    body = r.json()
    assert body["results"][0]["status"] == "failed"
    assert body["results"][0]["errcode"] == 81013, body["results"][0]
    row = _db_one("SELECT status FROM wecom_customer_follow"
                  " WHERE external_userid='wmW9E4dddd' AND wecom_userid='wangwu'")
    assert row[0] == 1, "批级失败原关系不变"
    rec = _db_one("SELECT status,err_code FROM wecom_transfer_record WHERE external_userid='wmW9E4dddd'")
    assert rec[0] == "failed" and rec[1] == 81013
    mock.transfer_batch_err = None
    record("PASS", "E2E-6 批级失败：整批 errcode 如实逐项透传 + 原关系不变 + 记录落库")

    # ---------------- E2E-7 客户群转移 ----------------
    # 本地拦截：非群主/不存在
    r = call("POST", f"{TRANSFER_BASE}/group", base, token=admin_token,
             json={"from_userid": "zhaoliu", "new_owner": "zhangsan",
                   "chat_ids": ["wrW9G1gggg", "wrW9GXxxxx", "wrW9G2hhhh"]})
    # wrW9G2 群主是 lisi（非 zhaoliu）→ 本地失败；G1 成功；GX 不存在失败
    assert r.status_code == 200, r.text[:200]
    data = r.json()
    by_chat = {x["chat_id"]: x for x in data["results"]}
    assert by_chat["wrW9G1gggg"]["status"] == "success"
    assert by_chat["wrW9GXxxxx"]["status"] == "failed"
    assert by_chat["wrW9G2hhhh"]["status"] == "failed" and "群主" in (by_chat["wrW9G2hhhh"]["errmsg"] or "")
    assert len(mock.group_calls) == 1
    assert mock.group_calls[0] == (["wrW9G1gggg"], "zhangsan"), "本地拦截项不出站"
    row = _db_one("SELECT owner,owner_member_id FROM wecom_group_chat WHERE chat_id='wrW9G1gggg'")
    assert row[0] == "zhangsan", "本地群主即时改写"
    member_id = _db_one("SELECT id FROM wecom_member WHERE wecom_userid='zhangsan'")[0]
    assert row[1] == member_id
    record("PASS", "E2E-7a 群转移：failed_chat_list 语义成功 + 本地非群主/不存在拦截")

    # failed_chat_list 命中 → 失败，群主不变
    mock.group_failed.add("wrW9G2hhhh")
    r = call("POST", f"{TRANSFER_BASE}/group", base, token=admin_token,
             json={"from_userid": "lisi", "new_owner": "wangwu",
                   "chat_ids": ["wrW9G2hhhh"]})
    assert r.status_code == 502
    assert r.json()["results"][0]["status"] == "failed"
    row = _db_one("SELECT owner FROM wecom_group_chat WHERE chat_id='wrW9G2hhhh'")
    assert row[0] == "lisi", "failed_chat_list 命中群主不变"
    mock.group_failed.clear()
    record("PASS", "E2E-7b failed_chat_list 命中：失败如实 + 群主不变")

    # ---------------- E2E-8 转移记录 + 行级矩阵 + 审计 ----------------
    r = call("GET", f"{TRANSFER_BASE}/records", base, token=admin_token)
    assert r.status_code == 200
    total_admin = r.json()["total"]
    # 7 条：E1 done / E2→zhangsan failed 81052 / E2→lisi done / E3 active done /
    #       E4 批失败 failed / G1 done / G2 failed_chat_list failed
    assert total_admin == 7, f"admin 全量记录应 7 条（当前 {total_admin}）"
    r = call("GET", f"{TRANSFER_BASE}/records?transfer_type=group", base, token=admin_token)
    group_total = r.json()["total"]
    r = call("GET", f"{TRANSFER_BASE}/records?transfer_type=customer", base, token=admin_token)
    cust_total = r.json()["total"]
    assert group_total + cust_total == total_admin
    r = call("GET", f"{TRANSFER_BASE}/records?status=failed", base, token=admin_token)
    failed_total = r.json()["total"]
    r = call("GET", f"{TRANSFER_BASE}/records?status=done", base, token=admin_token)
    done_total = r.json()["total"]
    assert failed_total + done_total == total_admin
    record("PASS", f"E2E-8a 记录全量 {total_admin} 条（customer {cust_total} / group {group_total}；"
                   f"done {done_total} / failed {failed_total}）")

    # 行级：sub1（zhangsan+lisi 可见）= 全部 6 条均含其一？G2(lisi→wangwu) 含 lisi ✓
    r = call("GET", f"{TRANSFER_BASE}/records", base, token=toks["sub1"])
    assert r.json()["total"] == total_admin, "sub1 覆盖 zhangsan/lisi 应见全部"
    # self1（SELF zhangsan）：G2(lisi→wangwu) 不可见
    r = call("GET", f"{TRANSFER_BASE}/records", base, token=toks["self1"])
    total_self = r.json()["total"]
    assert total_self < total_admin, "SELF 档应少于全量"
    self_ids = {x["chat_id"] or x["external_userid"] for x in r.json()["items"]}
    assert "wrW9G2hhhh" not in self_ids, "lisi→wangwu 记录对 self1(SELF zhangsan) 不可见"
    # leader1（DEPT 部门10 → 仅 zhangsan）
    r = call("GET", f"{TRANSFER_BASE}/records", base, token=toks["leader1"])
    assert r.json()["total"] == total_self, "DEPT(部门10) 与 SELF(zhangsan) 同见 zhangsan 相关记录"
    record("PASS", f"E2E-8b 行级矩阵：ALL {total_admin} / SELF {total_self}（lisi→wangwu 不可见）")

    # 审计全量核对
    audits = _db_all("SELECT action,status FROM system_auth_log WHERE action IN"
                     " ('customer_transfer','transfer_group','contactway_create',"
                     "'contactway_update','contactway_delete')")
    actions = {a[0] for a in audits}
    assert {"customer_transfer", "transfer_group", "contactway_create",
            "contactway_update", "contactway_delete"} <= actions, actions
    record("PASS", f"E2E-8c 审计覆盖：{sorted(actions)}")


# ===========================================================================
# FE：前端关键元素
# ===========================================================================
def run_fe():
    html = (PROJECT_DIR / "static" / "index.html").read_text(encoding="utf-8")
    js = (PROJECT_DIR / "static" / "js" / "admin.js").read_text(encoding="utf-8")
    css = (PROJECT_DIR / "static" / "css" / "admin.css").read_text(encoding="utf-8")

    for needle in ('data-mod="transfer"', 'id="page-transfers"', 'id="page-contactway"',
                   'id="m-transfer"', 'id="m-cway"', 'id="btn-transfer-new"',
                   'id="btn-cway-new"', 'id="tb-pool-cust"', 'id="tb-trrec"'):
        assert needle in html, f"index.html 缺 {needle}"
    record("PASS", "FE-1 客户分配/获客活码页面 + 分配向导/活码弹窗元素齐全")

    for needle in ('var TRANSFER_API', 'var CONTACT_WAY_API',
                   'transfer: { name: "客户分配"', 'page === "transfers"', 'page === "contactway"',
                   "function loadTransferPool", "function openTransferWizard",
                   "function renderCustomerResults", "function renderGroupResults",
                   "function loadTransferRecords", "function loadContactWays",
                   "function openCwayModal", "function deleteContactWay",
                   'TRANSFER_API + "/pending"', '"/customer" : "/customer-active"',
                   'TRANSFER_API + "/group"',
                   'TRANSFER_API + "/records?page="', 'wecom:transfer:read', 'wecom:contactway:config'):
        assert needle in js, f"admin.js 缺 {needle}"
    record("PASS", "FE-2 W9 JS：模块注册/页面钩子/池/向导/逐项结果/记录/活码齐全")

    for needle in (".tr-tabs", ".tr-tab", ".tr-rt-sum", ".qr-img"):
        assert needle in css, f"admin.css 缺 {needle}"
    record("PASS", "FE-3 CSS：向导 Tab/逐项结果/二维码样式")


# ===========================================================================
# SEC：日志无敏感明文
# ===========================================================================
def run_sec(log_path: Path):
    text = log_path.read_text(encoding="utf-8", errors="ignore")
    assert SECRET_CONTACT not in text, "服务日志泄漏客户联系 secret"
    assert SECRET_APP not in text, "服务日志泄漏通讯录 secret"
    assert MOCK_TOKEN not in text, "服务日志泄漏 access_token"
    record("PASS", "SEC 服务日志无 secret/token 明文")


# ===========================================================================
# 主流程
# ===========================================================================
def main():
    print("=" * 62)
    print("W9 客户分配/转移 + 获客自动化 QA（UNIT + E2E + FE + SEC）")
    print("=" * 62)

    # 独立测试库（不动 data/scrm.db）
    if os.environ.get("DATABASE_URL", "").startswith("mysql"):
        from tests._qa_db_hook import reset_mysql_qa_if_needed
        reset_mysql_qa_if_needed()  # MySQL 回归模式：清空 scrm_qa 全表
        print("[mode] MySQL 回归（scrm_qa）")
    else:
        if TEST_DB.exists():
            TEST_DB.unlink()

    mock = MockWeComTransfer().start()
    proc = None
    try:
        # ---------------- UNIT ----------------
        print("\n--- UNIT-A 防腐层 TransferClient ---")
        try:
            unit_transfer_client()
            record("PASS", "UNIT-A TransferClient：请求体/逐客户透传/约束不出站/群转移语义")
        except AssertionError as e:
            record("FAIL", "UNIT-A TransferClient", str(e))

        print("\n--- UNIT-A 防腐层 ContactWayClient ---")
        try:
            unit_contactway_client()
            record("PASS", "UNIT-A ContactWayClient：normalize 约束 + 四接口路径/请求体")
        except AssertionError as e:
            record("FAIL", "UNIT-A ContactWayClient", str(e))

        print("\n--- UNIT-B errcode 口径 ---")
        try:
            unit_errcode_semantics()
            record("PASS", "UNIT-B 逐客户 errcode 成功口径（0/81051 done）固化")
        except AssertionError as e:
            record("FAIL", "UNIT-B errcode 口径", str(e))

        # ---------------- E2E ----------------
        print("\n--- E2E（独立库 + mock 企微服务） ---")
        proc, base, log_path = start_server(mock.base)
        try:
            run_e2e(base, mock)
        finally:
            stop_server(proc)

        # ---------------- FE / SEC ----------------
        print("\n--- FE ---")
        try:
            run_fe()
        except AssertionError as e:
            record("FAIL", "FE", str(e))

        print("\n--- SEC ---")
        try:
            run_sec(log_path)
        except AssertionError as e:
            record("FAIL", "SEC", str(e))
    finally:
        mock.stop()

    # ---------------- 汇总 ----------------
    total = len(results)
    failed = [r for r in results if r[0] == "FAIL"]
    print("\n" + "=" * 62)
    print(f"总计 {total} 项：PASS {total - len(failed)} / FAIL {len(failed)}")
    if failed:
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
