# -*- coding: utf-8 -*-
"""QA 验证脚本：W5 企业标签库 + 打标签 + 客户本地备注。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w5_tags.py

覆盖：
  UNIT-A 防腐层 CorpTagClient（mock httpx）：get_corp_tag_list/add_corp_tag/
        del_corp_tag/mark_tag 请求体与参数约束/token 失效重放/错误分类
  UNIT-B 标签同步引擎（mock 客户端）：分组+未分组+规则组 upsert/幂等重跑/
        企微删标签软删/再现恢复/拉取失败
  E2E（本地 mock 企微 HTTP 服务 + 独立库 + 空闲端口）：
        E2E-1 标签库同步（成功/幂等/软删/恢复）+ 管理（新增写回回显/删除/规则组限制）
        E2E-2 标签名称解析（列表/详情/跟进明细；未同步回退 tag_id）
        E2E-3 打标签（幂等跳过/部分失败/SELF 行级 403/不可见 404/非法成员 400/
              未知标签 failed/规则组限制/同时空 422/auth_error 不重试/rate_limit 重试一次）
        E2E-4 本地备注（保存/清空/越权 404/无权限 403/超长 422）
        E2E-5 权限矩阵（viewer 读标签库 ✅ / wecom_member ❌；写仅 admin/ops_manager）
        E2E-6 审计（tag_create/tag_delete/customer_mark_tag/customer_remark_edit 落库）
  FE    标签库页/打标签/备注弹窗关键元素与权限点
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
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

# 环境准备：导入 app 前注入（重试加速 + 测试 KEK + 独立测试库）
KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w5_tags.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w5_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ["SCRM_SYNC_RETRY_BASE"] = "0.05"
os.environ["SCRM_SYNC_RETRY_MAX"] = "2"

import httpx  # noqa: E402

results = []
resp_bodies = []

ADMIN_PASSWORD = "W5AdminPass_Qa123"
SECRET_CONTACT = "QAW5ContactSecret_Km3vBx8"
SECRET_APP = "QAW5AppSecret_P2n8Qz6"
ALL_PLAINTEXTS = [SECRET_CONTACT, SECRET_APP]
PWD_SELF1 = "W5SelfOne_456"
PWD_SUB1 = "W5SubOne_012"
PWD_VIEWER1 = "W5ViewerOne_789"
PWD_WMEM1 = "W5WmemOne_345"

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
SYNC_BASE = "/api/v1/wecom/sync"
CUST_BASE = "/api/v1/wecom/customers"
TAG_BASE = "/api/v1/wecom/tags"
CONFIG_BASE = "/api/v1/wecom/config"

CORP_ID = "wwW5CorpId000005"

# ---------------------------------------------------------------------------
# 组织数据（与 W4 一致）：部门 local id 1..5；成员 local id 1..4
# ---------------------------------------------------------------------------
SEED_DEPTS = [
    (1, "总部", None, 1, 0),
    (10, "成都宝悦", 1, 2, 1),
    (101, "宝悦销售组", 2, 3, 0),
    (11, "成都宝创", 1, 4, 1),
    (111, "宝创销售组", 4, 5, 0),
]
SEED_MEMBERS = [
    ("zhangsan", "张三", [2, 3]),
    ("lisi", "李四", [3]),
    ("wangwu", "王五", [5]),
    ("zhaoliu", "赵六", [1]),
]
# 客户：c1/c2/c3（宝悦子树 zhangsan/lisi）、c4（宝创 wangwu）
# (external_userid, name, add_way, customer_tags)
SEED_CUSTOMERS = [
    ("wmW5c1aaaa", "客户陈一", 1, ["etTAG1"]),
    ("wmW5c2bbbb", "客户孙二", 2, ["etTAG1", "etTAG3"]),
    ("wmW5c3cccc", "客户王三", 3, []),
    ("wmW5d4dddd", "客户刘四", 4, []),
]
# 跟进关系：(external_userid, member_local_id, wecom_userid, follow_state, add_way, days_ago, follow_tags_json)
SEED_FOLLOWS = [
    ("wmW5c1aaaa", 1, "zhangsan", "0", 1, 10, '["etTAG1"]'),
    ("wmW5c2bbbb", 1, "zhangsan", "0", 2, 8, '["etTAG1"]'),
    ("wmW5c2bbbb", 2, "lisi", "1", 3, 6, '["etTAG1","etTAG3"]'),
    ("wmW5c3cccc", 2, "lisi", "0", 3, 4, "[]"),
    ("wmW5d4dddd", 3, "wangwu", "0", 4, 2, "[]"),
]

# mock 企微标签库（get_corp_tag_list 返回；etTAG9 为规则组 type=3）
MOCK_TAGLIB = {
    "errcode": 0,
    "errmsg": "ok",
    "taglist": [
        {
            "groupid": "etg1", "group_name": "客户分级",
            "tag": [
                {"type": 1, "name": "高意向", "tag_id": "etTAG1"},
                {"type": 1, "name": "待跟进", "tag_id": "etTAG2"},
                {"type": 3, "name": "规则组A", "tag_id": "etTAG9"},
            ],
        },
        {
            "groupid": "etg2", "group_name": "渠道",
            "tag": [
                {"type": 1, "name": "到店客户", "tag_id": "etTAG3"},
                {"type": 1, "name": "试驾客户", "tag_id": "etTAG5"},
            ],
        },
    ],
}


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
# UNIT-A：CorpTagClient（mock httpx 响应）
# ===========================================================================
class StubResponse:
    def __init__(self, data: dict):
        self._data = data

    def json(self) -> dict:
        return self._data


class StubHttpClient:
    """按序返回预置响应的假 http client（POST 通道）。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []  # (method, url, params, json)

    async def post(self, url, params=None, json=None, timeout=None):
        self.requests.append(("POST", url, dict(params or {}), json))
        if not self.responses:
            raise AssertionError("StubHttpClient 响应队列已耗尽")
        return self.responses.pop(0)


class StubTokenStore:
    """假 TokenStore：恒返回成功 token（contact scope 断言），不打真实企微。"""

    def __init__(self):
        self.invalidated = []

    async def get_valid_token(self, config_id, scope, corp_id, corp_secret):
        assert scope == "contact", f"标签接口必须用 contact scope: {scope}"
        from wecom_client.token import TokenResult
        return TokenResult(success=True, errcode=0, errmsg="ok", error_type="success",
                           elapsed_ms=0, access_token="FAKE_TAG_TOKEN")

    def invalidate(self, config_id, scope=None):
        self.invalidated.append((config_id, scope))

    def invalidate_all(self):
        self.invalidated.append("ALL")


def _client_with(stub):
    from wecom_client.corptag import CorpTagClient
    return CorpTagClient(1, "corp", "secret", http_client=stub, store=StubTokenStore())


def unit_corptag_client():
    from wecom_client.contacts import WeComApiError
    from wecom_client.corptag import CORP_TAG_LIST_PATH, CORP_TAG_ADD_PATH, CORP_TAG_DEL_PATH, CORP_TAG_MARK_PATH
    from wecom_client.token import WECOM_API_BASE

    # get_corp_tag_list：POST 请求 + 响应解析
    stub = StubHttpClient([StubResponse(dict(MOCK_TAGLIB))])
    client = _client_with(stub)
    data = run_async(client.get_corp_tag_list())
    assert data["errcode"] == 0 and len(data["taglist"]) == 2
    method, url, params, body = stub.requests[0]
    assert method == "POST" and url == f"{WECOM_API_BASE}{CORP_TAG_LIST_PATH}"
    assert "access_token" in params, "请求须携带 access_token 查询参数"

    # add_corp_tag：请求体（group_id 省略 / 携带）
    stub = StubHttpClient([
        StubResponse({"errcode": 0, "tag_id": "etNEW1"}),
        StubResponse({"errcode": 0, "tag_id": "etNEW2"}),
    ])
    client = _client_with(stub)
    run_async(client.add_corp_tag(None, "新标签"))
    run_async(client.add_corp_tag("etg1", "归组标签"))
    assert stub.requests[0][3] == {"tag_name": "新标签"}, stub.requests[0][3]
    assert stub.requests[1][3] == {"tag_name": "归组标签", "group_id": "etg1"}

    # del_corp_tag：tag_id/group_id 二选一；都缺 → 抛错
    stub = StubHttpClient([
        StubResponse({"errcode": 0}),
        StubResponse({"errcode": 0}),
    ])
    client = _client_with(stub)
    run_async(client.del_corp_tag(tag_id="etTAG1"))
    run_async(client.del_corp_tag(group_id="etg1"))
    assert stub.requests[0][3] == {"tag_id": ["etTAG1"]}
    assert stub.requests[1][3] == {"group_id": ["etg1"]}
    try:
        run_async(client.del_corp_tag())
        raise AssertionError("del_corp_tag 无参应抛错")
    except WeComApiError:
        pass

    # mark_tag：请求体组装（add+remove 同时）+ 空过滤
    stub = StubHttpClient([
        StubResponse({"errcode": 0}),
        StubResponse({"errcode": 0}),
        StubResponse({"errcode": 0, "invalid_tags": ["etBAD"]}),
    ])
    client = _client_with(stub)
    run_async(client.mark_tag("zhangsan", "wmX", add_tag=["etTAG1", "", "etTAG2"], remove_tag=["etTAG3"]))
    run_async(client.mark_tag("zhangsan", "wmX", add_tag=["etTAG1"], remove_tag=[]))
    run_async(client.mark_tag("zhangsan", "wmX", remove_tag=["etBAD"]))
    body = stub.requests[0][3]
    assert body["userid"] == "zhangsan" and body["external_userid"] == "wmX"
    assert body["add_tag"] == ["etTAG1", "etTAG2"] and body["remove_tag"] == ["etTAG3"]
    body2 = stub.requests[1][3]
    assert "remove_tag" not in body2, "空列表不应出现在请求体"
    # 标准化：invalid_tags 缺失时补 []
    stub3 = StubHttpClient([StubResponse({"errcode": 0})])
    client3 = _client_with(stub3)
    d3 = run_async(client3.mark_tag("u", "e", add_tag=["t"]))
    assert d3["invalid_tags"] == []
    # add/remove 同时空 → 抛错（约束前置到客户端）
    try:
        run_async(client3.mark_tag("u", "e", add_tag=[], remove_tag=[]))
        raise AssertionError("mark_tag 同时空应抛错")
    except WeComApiError:
        pass

    # token 失效重放（40014）：第一次失效 → 失效缓存重试一次成功
    stub = StubHttpClient([
        StubResponse({"errcode": 40014, "errmsg": "invalid access_token"}),
        StubResponse({"errcode": 0, "tag_id": "etR"}),
    ])
    client = _client_with(stub)
    data = run_async(client.add_corp_tag(None, "重放标签"))
    assert data["errcode"] == 0 and len(stub.requests) == 2

    # 错误分类：40029 auth_error 直接抛
    stub = StubHttpClient([StubResponse({"errcode": 40029, "errmsg": "invalid secret"})])
    client = _client_with(stub)
    try:
        run_async(client.add_corp_tag(None, "x"))
        raise AssertionError("40029 应抛 WeComApiError")
    except WeComApiError as exc:
        assert exc.errcode == 40029 and exc.error_type == "auth_error"


# ===========================================================================
# UNIT-B：标签同步引擎（mock 客户端 + 内存库）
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


class FakeTagClient:
    def __init__(self, taglib: dict, fail: bool = False):
        self.taglib = taglib
        self.fail = fail

    async def get_corp_tag_list(self):
        if self.fail:
            from wecom_client.contacts import WeComApiError
            raise WeComApiError(40029, "invalid secret", "auth_error")
        return dict(self.taglib)


def _new_task(db):
    from app.models import WeComSyncTask

    task = WeComSyncTask(task_type="tags", trigger_type="manual", status="running",
                         creator="t", updater="t")
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def unit_tags_sync():
    from sqlalchemy import select

    from app.models import WeComCorpTag, WeComSyncLog, WeComSyncTask
    from app.sync.tags import run_tags_sync

    db = _unit_session()
    client = FakeTagClient(MOCK_TAGLIB)
    task = _new_task(db)
    status = run_async(run_tags_sync(db, client, task.id))
    db.expire_all()
    task = db.get(WeComSyncTask, task.id)
    assert status == "success", f"任务状态异常: {status}"
    rows = {r.tag_id: r for r in db.execute(select(WeComCorpTag)).scalars()}
    assert len(rows) == 5, f"应 5 个标签: {len(rows)}"
    assert rows["etTAG1"].tag_name == "高意向" and rows["etTAG1"].group_name == "客户分级"
    assert rows["etTAG9"].tag_type == 3, "规则组标签应照常落库"
    assert rows["etTAG5"].group_id == "etg2"

    # 幂等重跑：全 skip
    task2 = _new_task(db)
    status2 = run_async(run_tags_sync(db, client, task2.id))
    db.expire_all()
    assert status2 == "success"
    logs2 = db.execute(select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task2.id)).scalars().all()
    assert {l.action for l in logs2} == {"skip"}, f"重跑应全 skip: {{l.action for l in logs2}}"

    # 企微侧变更：删 etTAG2、加 etTAG6（未分组形态）→ 软删 + 新增
    lib3 = json.loads(json.dumps(MOCK_TAGLIB))
    lib3["taglist"][0]["tag"] = [t for t in lib3["taglist"][0]["tag"] if t["tag_id"] != "etTAG2"]
    lib3["taglist"].append({"type": 1, "name": "新渠道", "tag_id": "etTAG6"})  # 未分组直挂形态
    task3 = _new_task(db)
    status3 = run_async(run_tags_sync(db, FakeTagClient(lib3), task3.id))
    db.expire_all()
    assert status3 == "success"
    rows3 = {r.tag_id: r for r in db.execute(select(WeComCorpTag)).scalars()}
    assert rows3["etTAG2"].status == 0, "企微已删标签应软删"
    assert rows3["etTAG6"].status == 1 and rows3["etTAG6"].group_id is None, "未分组标签应落库"
    logs3 = db.execute(select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task3.id)).scalars().all()
    actions3 = {l.action for l in logs3}
    assert "delete" in actions3 and "insert" in actions3, f"应含 insert/delete: {actions3}"

    # 软删标签再次出现 → 恢复 status=1
    task4 = _new_task(db)
    run_async(run_tags_sync(db, client, task4.id))
    db.expire_all()
    rows4 = {r.tag_id: r for r in db.execute(select(WeComCorpTag)).scalars()}
    assert rows4["etTAG2"].status == 1, "软删标签再次出现应恢复"

    # 拉取失败 → 任务 failed + 错误码日志
    task5 = _new_task(db)
    status5 = run_async(run_tags_sync(db, FakeTagClient(MOCK_TAGLIB, fail=True), task5.id))
    db.expire_all()
    assert status5 == "failed"
    logs5 = db.execute(select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task5.id)).scalars().all()
    assert logs5 and logs5[0].error_code == "40029"


# ===========================================================================
# mock 企微 HTTP 服务（E2E：gettoken + 标签四接口）
# ===========================================================================
class MockWeCom:
    """本地 mock 企微服务：可编程标签库 + mark_tag 调用记录 + 失败序列。"""

    def __init__(self):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.lock = threading.Lock()
        self.taglib = json.loads(json.dumps(MOCK_TAGLIB))
        self.next_tag_seq = 100
        self.mark_calls = []          # (userid, external_userid, add, remove)
        self.mark_fail_queue = []     # [(errcode, errmsg), ...] 先进先出
        self.token_requests = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # 静默（不刷测试输出）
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
                    q = parse_qs(parsed.query)
                    with server.lock:
                        server.token_requests.append(
                            (q.get("corpid", [""])[0], q.get("corpsecret", [""])[0]))
                    self._send({"errcode": 0, "errmsg": "ok", "access_token": "mock-w5-token"})
                else:
                    self._send({"errcode": 404, "errmsg": "no such api"})

            def do_POST(self):
                parsed = urlparse(self.path)
                q = parse_qs(parsed.query)
                token = q.get("access_token", [""])[0]
                if token != "mock-w5-token":
                    self._send({"errcode": 40014, "errmsg": "invalid access_token"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                path = parsed.path
                if path == "/cgi-bin/externalcontact/get_corp_tag_list":
                    with server.lock:
                        self._send(dict(server.taglib))
                elif path == "/cgi-bin/externalcontact/add_corp_tag":
                    with server.lock:
                        server.next_tag_seq += 1
                        new_id = f"etMOCK{server.next_tag_seq}"
                        group_id = body.get("group_id")
                        group_name = None
                        for g in server.taglib["taglist"]:
                            if g.get("groupid") == group_id:
                                group_name = g.get("group_name")
                        server.taglib["taglist"].append({
                            "type": 1, "name": body.get("tag_name"), "tag_id": new_id,
                            "groupid": group_id, "group_name": group_name,
                        })
                        self._send({"errcode": 0, "tag_id": new_id, "group_id": group_id or ""})
                elif path == "/cgi-bin/externalcontact/del_corp_tag":
                    tag_ids = body.get("tag_id") or []
                    group_ids = body.get("group_id") or []
                    with server.lock:
                        removed = set(tag_ids)
                        server.taglib["taglist"] = [
                            t for t in server.taglib["taglist"] if t.get("tag_id") not in removed
                        ]
                    self._send({"errcode": 0, "errmsg": "deleted", "tag_id": tag_ids, "group_id": group_ids})
                elif path == "/cgi-bin/externalcontact/mark_tag":
                    with server.lock:
                        server.mark_calls.append((
                            body.get("userid"), body.get("external_userid"),
                            tuple(body.get("add_tag") or []), tuple(body.get("remove_tag") or []),
                        ))
                        if server.mark_fail_queue:
                            errcode, errmsg = server.mark_fail_queue.pop(0)
                            self._send({"errcode": errcode, "errmsg": errmsg})
                        else:
                            self._send({"errcode": 0, "errmsg": "ok"})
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

    def count_mark_calls(self):
        with self.lock:
            return len(self.mark_calls)

    def last_mark_call(self):
        with self.lock:
            return self.mark_calls[-1] if self.mark_calls else None


# ===========================================================================
# E2E：服务子进程（独立库 + 空闲端口 + mock 企微 base + 可见域缓存禁用）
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
        "SCRM_SYNC_RETRY_MAX": "2",
        "SCRM_WECOM_API_BASE": wecom_base,
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "w5_tags_server.log"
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


def seed_org_and_customers():
    """直插组织 + 客户数据（模拟一次成功客户同步的结果，不触外网）。"""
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
            " VALUES (?,?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (wecom_id, name, parent, wecom_id, order, is_store, name, now, now, now))
    for userid, name, dept_list in SEED_MEMBERS:
        _ex(
            "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,is_leader,"
            "status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,NULL,?,NULL,0,1,?,'admin',?,'admin',?,0)",
            (userid, name, dept_list[0], now, now, now))
        for dep in dept_list:
            _ex(
                "INSERT INTO wecom_member_dept (member_id,department_id) VALUES "
                "((SELECT id FROM wecom_member WHERE wecom_userid=?), ?)", (userid, dep))
    # 客户主表（unionid 置空：本包不涉敏感链路，W4 已覆盖）
    for euid, name, add_way, _tags in SEED_CUSTOMERS:
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,type,gender,unionid_enc,unionid_blind,"
            "corp_name,corp_full_name,add_way,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,NULL,NULL,NULL,NULL,NULL,?,1,?,'admin',?,'admin',?,0)",
            (euid, name, add_way, now, now, now))
    # 跟进关系
    for euid, member_local, wecom_userid, state, add_way, days_ago, follow_tags in SEED_FOLLOWS:
        add_time = datetime(2026, 11, 20 - days_ago, 10, 0, 0).strftime("%Y-%m-%d %H:%M:%S")
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,wecom_userid,"
            "follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,?,?,?,?,?,NULL,?,?,1,?,"
            "'admin',?,'admin',?,0)",
            (euid, euid, member_local, wecom_userid, state, add_way, add_time,
             "操作员" + wecom_userid, follow_tags, now, now, now))
    # 客户级标签聚合（tag_name 未同步 → 解析回退验证）
    for euid, _, _, ctags in SEED_CUSTOMERS:
        for tag_id in ctags:
            _ex(
                "INSERT INTO wecom_customer_tag (customer_id,tag_id,sync_time) VALUES "
                "((SELECT id FROM wecom_customer WHERE external_userid=?), ?, ?)", (euid, tag_id, now))


def _wait_task(base: str, task_id: int, token: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = call("GET", f"{SYNC_BASE}/tasks/{task_id}", base, token=token)
        if r.status_code == 200:
            data = r.json()
            if data["status"] != "running":
                return data
        time.sleep(0.2)
    raise AssertionError(f"任务 #{task_id} 等待超时")


def run_e2e(base: str, mock: MockWeCom):
    admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]

    # ---------------- 数据准备 ----------------
    seed_org_and_customers()

    # ---------------- 创建测试账号 ----------------
    accounts = [
        ("self1", PWD_SELF1, {"role": "ops_specialist", "wecom_userid": "zhangsan"}),
        ("sub1", PWD_SUB1, {"role": "ops_manager", "dept_scope": 10}),
        ("viewer1", PWD_VIEWER1, {"role": "viewer", "wecom_userid": "lisi"}),
        ("wmem1", PWD_WMEM1, {"role": "wecom_member", "wecom_userid": "wangwu"}),
    ]
    for username, password, extra in accounts:
        r = call("POST", f"{USERS_BASE}", base, token=admin_token,
                 json={"username": username, "password": password, **extra})
        assert r.status_code == 200, f"创建 {username} 失败: {r.status_code} {r.text[:150]}"
    toks = {}
    for username, password, _ in accounts:
        r = login(base, username, password)
        assert r.status_code == 200, f"{username} 登录失败: {r.text[:120]}"
        toks[username] = r.json()["token"]

    # ---------------- E2E-2 前置：未同步标签库时名称回退 ----------------
    r = call("GET", f"{CUST_BASE}/wmW5c1aaaa", base, token=admin_token)
    assert r.status_code == 200
    d0 = r.json()
    assert d0["tags"][0]["tag_id"] == "etTAG1" and d0["tags"][0]["tag_name"] is None, \
        "未同步标签库时 tag_name 应为 None（前端回退 id）"

    # ---------------- 保存配置（指向 mock 企微）+ E2E-1 标签库同步 ----------------
    r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token, json={
        "corp_id": CORP_ID, "contact_secret": SECRET_CONTACT,
        "app_secret": SECRET_APP, "agent_id": "1000002",
    })
    assert r.status_code == 200, f"配置保存失败: {r.text[:120]}"
    # 无权限触发 → 403
    r = call("POST", f"{SYNC_BASE}/tags", base, token=toks["self1"], json={})
    assert r.status_code == 403, "无 sync:trigger 应 403"
    # admin 触发 → success
    r = call("POST", f"{SYNC_BASE}/tags", base, token=admin_token, json={})
    assert r.status_code == 200 and r.json()["task_type"] == "tags", f"触发失败: {r.text[:150]}"
    detail = _wait_task(base, r.json()["task_id"], admin_token)
    assert detail["status"] == "success", f"标签同步应 success: {detail.get('remark')}"
    # 5 标签落库（含规则组）
    r = call("GET", f"{TAG_BASE}?page=1&page_size=50", base, token=admin_token)
    assert r.json()["total"] == 5, f"标签库应 5 条: {r.json()['total']}"
    items = {t["tag_id"]: t for t in r.json()["items"]}
    assert items["etTAG1"]["tag_name"] == "高意向" and items["etTAG1"]["group_name"] == "客户分级"
    assert items["etTAG9"]["tag_type"] == 3, "规则组标签应落库"
    # 类型筛选
    r = call("GET", f"{TAG_BASE}?tag_type=3", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["tag_id"] == "etTAG9"
    # 关键字筛选
    r = call("GET", f"{TAG_BASE}?keyword=高意向", base, token=admin_token)
    assert r.json()["total"] == 1

    # 重跑幂等（skip）
    r = call("POST", f"{SYNC_BASE}/tags", base, token=admin_token, json={})
    detail = _wait_task(base, r.json()["task_id"], admin_token)
    assert detail["status"] == "success" and detail["success"] == 5 and detail["fail"] == 0, \
        f"重跑应全 skip: {detail}"

    # ---------------- E2E-5：标签库权限矩阵 ----------------
    r = call("GET", f"{TAG_BASE}", base, token=toks["viewer1"])
    assert r.status_code == 200 and r.json()["total"] == 5, "viewer 应可读标签库"
    r = call("GET", f"{TAG_BASE}", base, token=toks["wmem1"])
    assert r.status_code == 403, "wecom_member 标签库读应 403"
    r = call("POST", f"{TAG_BASE}", base, token=toks["self1"], json={"tag_name": "越权标签"})
    assert r.status_code == 403, "ops_specialist 新增标签应 403"
    r = call("POST", f"{TAG_BASE}", base, token=toks["viewer1"], json={"tag_name": "越权标签"})
    assert r.status_code == 403, "viewer 新增标签应 403"

    # ---------------- E2E-1b：新增企业标签（写回 + 回显）----------------
    r = call("POST", f"{TAG_BASE}", base, token=admin_token, json={"tag_name": "重点客户"})
    assert r.status_code == 200, f"新增标签失败: {r.text[:150]}"
    created = r.json()
    assert created["tag_name"] == "重点客户" and created["tag_id"].startswith("etMOCK"), created
    # 本地回显
    r = call("GET", f"{TAG_BASE}?keyword=重点客户", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["tag_id"] == created["tag_id"]
    # 归组：group_id 不存在 → 400
    r = call("POST", f"{TAG_BASE}", base, token=admin_token, json={"tag_name": "归组标签", "group_id": "etNOPE"})
    assert r.status_code == 400, "不存在的分组应 400"
    # 归组成功：etg1
    r = call("POST", f"{TAG_BASE}", base, token=admin_token, json={"tag_name": "分级标签B", "group_id": "etg1"})
    assert r.status_code == 200 and r.json()["group_name"] == "客户分级", r.json()
    # 名称过短 → 422
    r = call("POST", f"{TAG_BASE}", base, token=admin_token, json={"tag_name": "短"})
    assert r.status_code == 422, "过短标签名应 422"

    # ---------------- E2E-1c：删除企业标签（写回 + 软删）----------------
    del_id = created["tag_id"]
    r = call("DELETE", f"{TAG_BASE}/{del_id}", base, token=admin_token)
    assert r.status_code == 200, f"删除失败: {r.text[:150]}"
    r = call("GET", f"{TAG_BASE}?status=0&keyword=重点客户", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["status"] == 0, "删除后本地应软删"
    # 规则组删除 → 400
    r = call("DELETE", f"{TAG_BASE}/etTAG9", base, token=admin_token)
    assert r.status_code == 400, "规则组标签删除应 400"
    # 不存在 → 404
    r = call("DELETE", f"{TAG_BASE}/etNoSuch", base, token=admin_token)
    assert r.status_code == 404

    # ---------------- E2E-2：标签名称解析（同步后）----------------
    r = call("GET", f"{CUST_BASE}?keyword=陈一", base, token=admin_token)
    row = r.json()["items"][0]
    assert row["tags"][0]["tag_id"] == "etTAG1" and row["tags"][0]["tag_name"] == "高意向", \
        f"列表标签名解析失败: {row['tags']}"
    r = call("GET", f"{CUST_BASE}/wmW5c2bbbb", base, token=admin_token)
    d = r.json()
    assert {t["tag_name"] for t in d["tags"]} == {"高意向", "到店客户"}, d["tags"]
    # 跟进明细标签名
    lisi_follow = [f for f in d["follows"] if f["wecom_userid"] == "lisi"][0]
    assert {t["tag_name"] for t in lisi_follow["tags"]} == {"高意向", "到店客户"}, lisi_follow["tags"]
    r = call("GET", f"{CUST_BASE}/wmW5c2bbbb/follows", base, token=admin_token)
    assert r.json()["total"] == 2
    fl = [f for f in r.json()["items"] if f["wecom_userid"] == "lisi"][0]
    assert fl["tags"][0]["tag_name"] in ("高意向", "到店客户")

    # ---------------- E2E-3：客户打标签 ----------------
    # 3.1 正常打标：self1(zhangsan, SELF) 给 c1 打 etTAG2 → 成功 + 本地刷新
    calls_before = mock.count_mark_calls()
    r = call("POST", f"{CUST_BASE}/wmW5c1aaaa/tags", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "add_tag": ["etTAG2"]})
    assert r.status_code == 200, f"打标失败: {r.text[:200]}"
    body = r.json()
    assert body["results"][0]["status"] == "success" and body["success_count"] == 1, body
    assert mock.count_mark_calls() == calls_before + 1
    mc = mock.last_mark_call()
    assert mc[0] == "zhangsan" and mc[1] == "wmW5c1aaaa" and mc[2] == ("etTAG2",), mc
    # 本地刷新 + 名称解析
    r = call("GET", f"{CUST_BASE}/wmW5c1aaaa", base, token=toks["self1"])
    assert {t["tag_name"] for t in r.json()["tags"]} == {"高意向", "待跟进"}, r.json()["tags"]

    # 3.2 幂等：再打 etTAG2 → skipped，不调企微
    r = call("POST", f"{CUST_BASE}/wmW5c1aaaa/tags", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "add_tag": ["etTAG2"]})
    body = r.json()
    assert body["skipped_count"] == 1 and mock.count_mark_calls() == calls_before + 1, body
    # remove 不存在的标签 → skipped
    r = call("POST", f"{CUST_BASE}/wmW5c1aaaa/tags", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "remove_tag": ["etTAG5"]})
    assert r.json()["skipped_count"] == 1, "remove 不存在标签应 skipped"

    # 3.3 取消标签：remove etTAG2 → success + 本地删除
    r = call("POST", f"{CUST_BASE}/wmW5c1aaaa/tags", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "remove_tag": ["etTAG2"]})
    body = r.json()
    assert body["results"][0]["action"] == "remove" and body["success_count"] == 1, body
    r = call("GET", f"{CUST_BASE}/wmW5c1aaaa", base, token=toks["self1"])
    assert {t["tag_id"] for t in r.json()["tags"]} == {"etTAG1"}, "取消后本地应删除"

    # 3.4 未知标签（不在企业标签库）→ 逐项 failed，不调企微
    calls_before = mock.count_mark_calls()
    r = call("POST", f"{CUST_BASE}/wmW5c1aaaa/tags", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "add_tag": ["etFAKE1"]})
    body = r.json()
    assert body["failed_count"] == 1 and body["results"][0]["status"] == "failed", body
    assert mock.count_mark_calls() == calls_before, "未知标签不应调企微"
    # 规则组标签手动打 → failed
    r = call("POST", f"{CUST_BASE}/wmW5c1aaaa/tags", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "add_tag": ["etTAG9"]})
    assert r.json()["failed_count"] == 1, "规则组标签手动打标应 failed"

    # 3.5 add/remove 同时空 → 422
    r = call("POST", f"{CUST_BASE}/wmW5c1aaaa/tags", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "add_tag": [], "remove_tag": []})
    assert r.status_code == 422, "add/remove 同时空应 422"

    # 3.6 非法成员（wangwu 与 c1 无跟进关系）→ 400
    r = call("POST", f"{CUST_BASE}/wmW5c1aaaa/tags", base, token=toks["self1"],
             json={"wecom_userid": "wangwu", "add_tag": ["etTAG2"]})
    assert r.status_code == 400, "无跟进关系成员应 400"

    # 3.7 SELF 行级限制：self1 用 lisi 给 c2 打标 → 403
    r = call("POST", f"{CUST_BASE}/wmW5c2bbbb/tags", base, token=toks["self1"],
             json={"wecom_userid": "lisi", "add_tag": ["etTAG2"]})
    assert r.status_code == 403, "SELF 用域外成员打标应 403"
    # 3.8 不可见客户 → 404 防探测
    r = call("POST", f"{CUST_BASE}/wmW5d4dddd/tags", base, token=toks["self1"],
             json={"wecom_userid": "wangwu", "add_tag": ["etTAG2"]})
    assert r.status_code == 404, "不可见客户打标应 404 防探测"
    # 3.9 viewer 无 mark 权限 → 403
    r = call("POST", f"{CUST_BASE}/wmW5c1aaaa/tags", base, token=toks["viewer1"],
             json={"wecom_userid": "zhangsan", "add_tag": ["etTAG2"]})
    assert r.status_code == 403, "viewer 打标应 403"

    # 3.10 auth_error（40029）：不重试，全失败 502 + 结构化结果
    with mock.lock:
        mock.mark_fail_queue.append((40029, "invalid secret"))
    calls_before = mock.count_mark_calls()
    r = call("POST", f"{CUST_BASE}/wmW5c1aaaa/tags", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "add_tag": ["etTAG5"]})
    assert r.status_code == 502, f"auth_error 全失败应 502: {r.status_code}"
    body = r.json()
    assert body["failed_count"] == 1 and body["results"][0]["errcode"] == 40029, body
    assert mock.count_mark_calls() == calls_before + 1, "auth_error 不应重试"

    # 3.11 rate_limit（45009）→ 退避重试一次后成功
    with mock.lock:
        mock.mark_fail_queue.append((45009, "api freq out of limit"))
    r = call("POST", f"{CUST_BASE}/wmW5c1aaaa/tags", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "add_tag": ["etTAG5"]})
    body = r.json()
    assert body["success_count"] == 1 and body["failed_count"] == 0, body
    r = call("GET", f"{CUST_BASE}/wmW5c1aaaa", base, token=toks["self1"])
    assert "etTAG5" in {t["tag_id"] for t in r.json()["tags"]}, "重试成功后本地应刷新"

    # 3.12 SUB 档（sub1 宝悦子树）经域内成员给 c2 打标 → 允许
    r = call("POST", f"{CUST_BASE}/wmW5c2bbbb/tags", base, token=toks["sub1"],
             json={"wecom_userid": "lisi", "add_tag": ["etTAG2"]})
    assert r.status_code == 200 and r.json()["success_count"] == 1, f"SUB 域内成员打标应成功: {r.text[:200]}"

    # ---------------- E2E-4：客户本地备注 ----------------
    r = call("PUT", f"{CUST_BASE}/wmW5c1aaaa/remark", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "remark": "VIP 客户，重点跟进"})
    assert r.status_code == 200, f"备注保存失败: {r.text[:150]}"
    r = call("GET", f"{CUST_BASE}/wmW5c1aaaa", base, token=toks["self1"])
    assert r.json()["local_remark"] == "VIP 客户，重点跟进"
    # 列表关键字检索备注
    r = call("GET", f"{CUST_BASE}?keyword=VIP", base, token=admin_token)
    assert r.json()["total"] == 1, "备注应参与关键字筛选"
    # 清空
    r = call("PUT", f"{CUST_BASE}/wmW5c1aaaa/remark", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "remark": ""})
    assert r.status_code == 200 and r.json()["remark"] is None
    r = call("GET", f"{CUST_BASE}/wmW5c1aaaa", base, token=toks["self1"])
    assert r.json()["local_remark"] is None, "清空后应为 None"
    # 越权：self1 改 c4 → 404
    r = call("PUT", f"{CUST_BASE}/wmW5d4dddd/remark", base, token=toks["self1"],
             json={"wecom_userid": "wangwu", "remark": "越权备注"})
    assert r.status_code == 404, "不可见客户备注应 404"
    # 域外成员 → 403
    r = call("PUT", f"{CUST_BASE}/wmW5c2bbbb/remark", base, token=toks["self1"],
             json={"wecom_userid": "lisi", "remark": "域外成员"})
    assert r.status_code == 403, "域外成员备注应 403"
    # viewer → 403
    r = call("PUT", f"{CUST_BASE}/wmW5c1aaaa/remark", base, token=toks["viewer1"],
             json={"wecom_userid": "lisi", "remark": "只读账号"})
    assert r.status_code == 403, "viewer 备注应 403"
    # 超长 → 422
    r = call("PUT", f"{CUST_BASE}/wmW5c1aaaa/remark", base, token=toks["self1"],
             json={"wecom_userid": "zhangsan", "remark": "超" * 501})
    assert r.status_code == 422, "超长备注应 422"

    # ---------------- E2E-1d：同步快照软删（企微侧删 etTAG2）----------------
    with mock.lock:
        for g in mock.taglib["taglist"]:
            g["tag"] = [t for t in g.get("tag", []) if t.get("tag_id") != "etTAG2"]
        # taglist 直挂形态的项没有 "tag" 键——跳过即可
    r = call("POST", f"{SYNC_BASE}/tags", base, token=admin_token, json={})
    detail = _wait_task(base, r.json()["task_id"], admin_token)
    assert detail["status"] == "success", detail.get("remark")
    r = call("GET", f"{TAG_BASE}?status=0&keyword=待跟进", base, token=admin_token)
    assert r.json()["total"] == 1, "企微删除的标签本地应软删"

    # ---------------- E2E-6：审计 ----------------
    # ---------------- E2E-6：审计 ----------------
    from tests._qa_db_hook import qa_query
    rows = qa_query(
        "SELECT action, COUNT(*) FROM system_auth_log WHERE action IN "
        "('tag_create','tag_delete','customer_mark_tag','customer_remark_edit') GROUP BY action"
    )
    actions = {a: n for a, n in rows}
    assert actions.get("tag_create", 0) >= 2, f"新增标签审计缺失: {actions}"
    assert actions.get("tag_delete", 0) >= 1, f"删除标签审计缺失: {actions}"
    assert actions.get("customer_mark_tag", 0) >= 4, f"打标签审计缺失: {actions}"
    assert actions.get("customer_remark_edit", 0) >= 2, f"备注审计缺失: {actions}"

    return {"mark_calls": mock.count_mark_calls()}


def run_frontend_checks(base: str):
    r = call("GET", "/static/index.html", base)
    assert r.status_code == 200
    html = r.text
    for key in ('id="page-tags"', 'id="tb-taglib"', 'id="taglib-kw"', 'id="taglib-type"',
                'id="m-tag"', 'id="m-remark"', 'id="m-newtag"', 'id="tag-mark-body"',
                'id="tag-mark-member"', 'id="remark-text"', 'id="newtag-name"',
                'id="btn-taglib-sync"', 'id="btn-taglib-new"', 'data-page="tags"'):
        assert key in html, f"管理壳缺少标签库元素: {key}"
    # 客户筛选标签选择器（不再是文本框）
    assert '<select class="sel w160" id="cust-tag">' in html, "客户标签筛选应为选择器"
    js = call("GET", "/static/js/admin.js", base).text
    for key in ('TAG_API = "/api/v1/wecom/tags"', 'wecom:tag:read', 'wecom:tag:write',
                'wecom:customer:mark', "loadTagLib", "openTagMarkModal", "openRemarkModal",
                "loadCustFilterOptions", "canMark", "btn-tag-mark-ok", "btn-remark-save",
                "btn-newtag-ok", "/tags", "/remark"):
        assert key in js, f"admin.js 缺少标签逻辑: {key}"


def run_sec_checks(log_path: Path):
    log = log_path.read_text(encoding="utf-8")
    for secret in ALL_PLAINTEXTS:
        assert secret not in log, f"服务日志泄漏 secret 明文: {secret}"
    assert "mock-w5-token" not in log, "服务日志泄漏 access_token"
    for text in resp_bodies:
        for secret in ALL_PLAINTEXTS:
            assert secret not in text, f"API 响应泄漏 secret 明文: {secret}"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    print("QA（W5 标签库 + 打标签 + 备注）开始")
    if TEST_DB.exists():
        TEST_DB.unlink()

    # 确保父进程 DATABASE_URL 已设置（供抽象层直查断言；MySQL 模式下 hook 已注入）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    print("\n== UNIT-A 防腐层 CorpTagClient ==")
    try:
        unit_corptag_client()
        record("PASS", "标签防腐层：get_corp_tag_list/add/del/mark 请求体与约束/重放/错误分类")
    except AssertionError as exc:
        record("FAIL", "标签防腐层：get_corp_tag_list/add/del/mark 请求体与约束/重放/错误分类", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "标签防腐层：get_corp_tag_list/add/del/mark 请求体与约束/重放/错误分类",
               f"非预期异常 {type(exc).__name__}: {exc}")

    print("\n== UNIT-B 标签同步引擎（mock 客户端）==")
    try:
        unit_tags_sync()
        record("PASS", "标签同步：分组/规则组/未分组 upsert/幂等/软删/恢复/拉取失败")
    except AssertionError as exc:
        record("FAIL", "标签同步：分组/规则组/未分组 upsert/幂等/软删/恢复/拉取失败", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "标签同步：分组/规则组/未分组 upsert/幂等/软删/恢复/拉取失败",
               f"非预期异常 {type(exc).__name__}: {exc}")

    # E2E：mock 企微 + 独立库服务子进程
    mock = MockWeCom().start()
    proc, base, log_path = None, None, None
    try:
        proc, base, log_path = start_server(mock.base)
        print(f"\n== E2E 标签库/打标签/备注（服务 {base}，mock 企微 {mock.base}，独立测试库）==")
        try:
            run_e2e(base, mock)
            record("PASS", "E2E 全组：同步/管理/名称解析/打标签/备注/权限矩阵/审计")
        except AssertionError as exc:
            record("FAIL", "E2E 全组：同步/管理/名称解析/打标签/备注/权限矩阵/审计", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "E2E 全组：同步/管理/名称解析/打标签/备注/权限矩阵/审计",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== FE 前端（标签库/打标签/备注）==")
        try:
            run_frontend_checks(base)
            record("PASS", "标签库页/打标签弹窗/备注弹窗/标签选择器/权限点菜单显隐")
        except AssertionError as exc:
            record("FAIL", "标签库页/打标签弹窗/备注弹窗/标签选择器/权限点菜单显隐", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "标签库页/打标签弹窗/备注弹窗/标签选择器/权限点菜单显隐",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== SEC 安全验证 ==")
        try:
            run_sec_checks(log_path)
            record("PASS", "响应/日志无 secret 与 token 明文")
        except AssertionError as exc:
            record("FAIL", "响应/日志无 secret 与 token 明文", str(exc))
    finally:
        if proc is not None:
            stop_server(proc)
        mock.stop()

    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    lines = ["", "=" * 72, f"QA（W5）测试报告 | 通过 {n_pass} | 失败 {n_fail}", "=" * 72]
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
