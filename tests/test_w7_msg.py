# -*- coding: utf-8 -*-
"""QA 验证脚本：W7 批量群发任务 + 发送回执。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w7_msg.py

覆盖：
  UNIT-A 防腐层 GroupMsgClient（mock httpx）：add_msg_template 请求体
        （single 无 sender / group 必填 sender / tag_filter 结构转换 /
        text 字节·附件数·圈选互斥前置强制，超限不出站）/
        get_groupmsg_task / get_groupmsg_send_result（query 参数 + cursor 分页）/
        contact scope 断言 / 40014 失效重放 / 错误码透传
  UNIT-B 状态机纯函数：compute_status 全分支 + 轮询间隔指数拉长
        （next_interval_seconds）+ 窗口/due 判定（is_in_window / is_due）
  UNIT-C 回执拉取引擎（mock 客户端 + 内存库）：两阶段推进
        （created→confirming→done/partial）、触达明细落库、幂等重跑、
        拉取失败不推进状态机（防误判）、终态任务跳过
  E2E（本地 mock 企微 HTTP 服务 + 独立库 + 空闲端口 + 轮询加速 env）：
        E2E-1 创建（成功/行级圈选过滤/sender 在职+跟进+可见域/校验矩阵 422·400·403/
              企微失败落库 failed+errcode/频控 409 + force risk_noted）
        E2E-2 回执轮询真实运行（后台协程 30s→加速 0.2s：created→confirming→done、
              三要素统计、触达明细分页与名称解析、终态停止、24h 窗口外停止）
        E2E-3 手动刷新（立即拉取一轮，不等轮询节拍）
        E2E-4 取消语义（确认前 200/重复 400/已发送 400/非本人 403/无权限 403）
        E2E-5 行级矩阵（SELF/DEPT/SUB/ALL/viewer/wmem + 404 防探测逐字节一致）
  FE    触达运营菜单/群发列表/4 步向导/详情/风险弹窗关键元素
  SEC   服务日志无 secret/token 明文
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
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

# 环境准备：导入 app 前注入（重试加速 + 测试 KEK + 轮询加速 + 独立测试库）
KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w7_msg.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w7_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ["SCRM_SYNC_RETRY_BASE"] = "0.05"
os.environ["SCRM_SYNC_RETRY_MAX"] = "2"
# 轮询加速（生产口径 30s/10轮/1h/24h → 测试 0.2s/2轮/0.4s；E2E 服务子进程同样注入）
os.environ["SCRM_MSG_POLL_BASE_SECONDS"] = "0.2"
os.environ["SCRM_MSG_POLL_FAST_ROUNDS"] = "2"
os.environ["SCRM_MSG_POLL_MAX_SECONDS"] = "3.2"
os.environ["SCRM_MSG_POLL_WINDOW_HOURS"] = "24"
os.environ["SCRM_MSG_POLL_TICK_SECONDS"] = "0.2"

import httpx  # noqa: E402

results = []
resp_bodies = []

ADMIN_PASSWORD = "W7AdminPass_Qa123"
SECRET_CONTACT = "QAW7ContactSecret_8kL3mN6"
SECRET_APP = "QAW7AppSecret_P2qW9Z4"
ALL_PLAINTEXTS = [SECRET_CONTACT, SECRET_APP]
MOCK_TOKEN = "mock-w7-token"

PWD_SELF1 = "W7SelfOne_456"
PWD_SUB1 = "W7SubOne_012"
PWD_LEADER1 = "W7LeaderOne_678"
PWD_VIEWER1 = "W7ViewerOne_789"
PWD_WMEM1 = "W7WmemOne_345"

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
MSG_BASE = "/api/v1/wecom/msg-tasks"
CONFIG_BASE = "/api/v1/wecom/config"

CORP_ID = "wwW7CorpId000007"

# ---------------------------------------------------------------------------
# 组织数据（与 W6 一致）：部门 local id 1..5；成员 local id 1..4（zhangsan=1, lisi=2）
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
SEED_CUSTOMERS = [
    ("wmW7E1aaaa", "客户陈一"),
    ("wmW7E2bbbb", "客户孙二"),
    ("wmW7E3cccc", "客户王三"),
    ("wmW7E4dddd", "客户周四"),
]
# 跟进关系（行级圈选/跟进校验用）：zhangsan 跟进 E1/E2；lisi 跟进 E2/E3
SEED_FOLLOWS = [
    ("zhangsan", 1, "wmW7E1aaaa"),
    ("zhangsan", 1, "wmW7E2bbbb"),
    ("lisi", 2, "wmW7E2bbbb"),
    ("lisi", 2, "wmW7E3cccc"),
]
# 客户群（group 圈选用）：g1 群主 zhangsan / g2 群主 lisi（W7 直接落库不触发同步）
SEED_GROUPS = [
    ("wrW7G1", "宝悦VIP客户群", "zhangsan", 1),
    ("wrW7G2", "宝创车主服务群", "lisi", 2),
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
# UNIT-A：GroupMsgClient（mock httpx 响应）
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
        assert scope == "contact", f"群发接口必须用 contact scope: {scope}"
        from wecom_client.token import TokenResult
        return TokenResult(success=True, errcode=0, errmsg="ok", error_type="success",
                           elapsed_ms=0, access_token="FAKE_MSG_TOKEN")

    def invalidate(self, config_id, scope=None):
        self.invalidated.append((config_id, scope))


def _client_with(stub):
    from wecom_client.groupmsg import GroupMsgClient
    return GroupMsgClient(1, "corp", "secret", http_client=stub, store=StubTokenStore())


def unit_groupmsg_client():
    from wecom_client.contacts import WeComApiError
    from wecom_client.groupmsg import (
        ADD_MSG_TEMPLATE_PATH,
        GROUPMSG_SEND_RESULT_PATH,
        GROUPMSG_TASK_PATH,
    )
    from wecom_client.token import WECOM_API_BASE

    # add_msg_template（single）：请求体——无 sender、external_userid、text、附件
    stub = StubHttpClient([
        StubResponse({"errcode": 0, "msgid": "MSGW7UNIT1"}),
    ])
    client = _client_with(stub)
    resp = run_async(client.add_msg_template(
        chat_type="single", text="双十一活动上线",
        attachments=[{"msgtype": "link", "title": "活动详情", "url": "https://example.com"}],
        external_userid=["wmT1", "wmT2"], allow_select=True,
    ))
    method, url, params, body = stub.requests[0]
    assert resp["msgid"] == "MSGW7UNIT1"
    assert method == "POST" and url == f"{WECOM_API_BASE}{ADD_MSG_TEMPLATE_PATH}"
    assert "access_token" in params
    assert body["chat_type"] == "single" and "sender" not in body, body
    assert body["external_userid"] == ["wmT1", "wmT2"]
    assert body["text"] == {"content": "双十一活动上线"}
    assert body["attachments"][0]["msgtype"] == "link"
    assert body["allow_select"] is True

    # tag_filter 结构转换：本地 [[组内 OR], [组间 AND]] → 企微 {group: [{fuzzy, tag_id}]}
    stub = StubHttpClient([StubResponse({"errcode": 0, "msgid": "M2"})])
    client = _client_with(stub)
    run_async(client.add_msg_template(
        chat_type="single", text="t", tag_filter=[["etA", "etB"], ["etC"]]
    ))
    assert stub.requests[0][3]["tag_filter"] == {
        "group": [{"fuzzy": False, "tag_id": ["etA", "etB"]}, {"fuzzy": False, "tag_id": ["etC"]}]
    }, stub.requests[0][3]

    # add_msg_template（group）：sender 必填且透传；chat_id_list
    stub = StubHttpClient([StubResponse({"errcode": 0, "msgid": "M3"})])
    client = _client_with(stub)
    run_async(client.add_msg_template(
        chat_type="group", sender="lisi", text="通知", chat_id_list=["wrT1", "wrT2"],
        allow_select=False,
    ))
    body = stub.requests[0][3]
    assert body["chat_type"] == "group" and body["sender"] == "lisi"
    assert body["chat_id_list"] == ["wrT1", "wrT2"] and body["allow_select"] is False

    # 前置强制（超限不出站）：text > 4000 字节（中文每字 3 字节，1500 字 = 4500 字节）
    stub = StubHttpClient([])
    client = _client_with(stub)
    try:
        run_async(client.add_msg_template(chat_type="single", text="测" * 1500))
        raise AssertionError("文本超 4000 字节应前置抛错")
    except WeComApiError as exc:
        assert "4000" in str(exc)
    # 附件 > 9
    try:
        run_async(client.add_msg_template(
            chat_type="single", text="t",
            attachments=[{"msgtype": "image", "img_key": f"k{i}"} for i in range(10)],
        ))
        raise AssertionError("附件超 9 应前置抛错")
    except WeComApiError:
        pass
    # group 缺 sender
    try:
        run_async(client.add_msg_template(chat_type="group", text="t", chat_id_list=["wrT1"]))
        raise AssertionError("group 缺 sender 应前置抛错")
    except WeComApiError:
        pass
    # single 传 chat_id_list（圈选互斥）
    try:
        run_async(client.add_msg_template(chat_type="single", text="t", chat_id_list=["wrT1"]))
        raise AssertionError("single 传 chat_id_list 应前置抛错")
    except WeComApiError:
        pass
    assert not stub.requests, "前置失败不应发起出站请求"

    # get_groupmsg_task：query 参数 msgid + body cursor/limit + 分页
    stub = StubHttpClient([
        StubResponse({"errcode": 0, "detail_list": [
            {"sender_userid": "u1", "status": 0, "send_time": 0},
        ], "next_cursor": "7"}),
        StubResponse({"errcode": 0, "detail_list": [], "next_cursor": ""}),
    ])
    client = _client_with(stub)
    page = run_async(client.get_groupmsg_task("MSGX", cursor=""))
    method, url, params, body = stub.requests[0]
    assert method == "POST" and url == f"{WECOM_API_BASE}{GROUPMSG_TASK_PATH}"
    assert params.get("msgid") == "MSGX", "msgid 应为 query 参数"
    assert body == {"cursor": "", "limit": 1000}
    assert page["detail_list"][0]["sender_userid"] == "u1" and page["next_cursor"] == "7"
    run_async(client.get_groupmsg_task("MSGX", cursor="7"))
    assert stub.requests[1][3]["cursor"] == "7"
    # 空 msgid 前置抛错
    try:
        run_async(client.get_groupmsg_task(""))
        raise AssertionError("空 msgid 应前置抛错")
    except WeComApiError:
        pass

    # get_groupmsg_send_result：query 参数 msgid+userid
    stub = StubHttpClient([
        StubResponse({"errcode": 0, "send_list": [
            {"external_userid": "wmT1", "status": 1, "send_time": 1790000000},
        ], "next_cursor": ""}),
    ])
    client = _client_with(stub)
    page = run_async(client.get_groupmsg_send_result("MSGX", "u1"))
    method, url, params, body = stub.requests[0]
    assert method == "POST" and url == f"{WECOM_API_BASE}{GROUPMSG_SEND_RESULT_PATH}"
    assert params.get("msgid") == "MSGX" and params.get("userid") == "u1"
    assert body == {"cursor": "", "limit": 1000}
    assert page["send_list"][0]["external_userid"] == "wmT1"

    # 错误码透传（企微侧频控等）
    stub = StubHttpClient([StubResponse({"errcode": 45009, "errmsg": "api freq out of limit"})])
    client = _client_with(stub)
    try:
        run_async(client.add_msg_template(chat_type="single", text="t"))
        raise AssertionError("45009 应抛 WeComApiError")
    except WeComApiError as exc:
        assert exc.errcode == 45009

    # token 失效重放（40014）
    stub = StubHttpClient([
        StubResponse({"errcode": 40014, "errmsg": "invalid access_token"}),
        StubResponse({"errcode": 0, "msgid": "MRE"}),
    ])
    client = _client_with(stub)
    resp = run_async(client.add_msg_template(chat_type="single", text="t"))
    assert resp["msgid"] == "MRE" and len(stub.requests) == 2


# ===========================================================================
# UNIT-B：状态机 + 轮询调度纯函数
# ===========================================================================
def unit_status_machine():
    from app.sync.msg_poller import (
        POLL_BASE_SECONDS,
        POLL_FAST_ROUNDS,
        POLL_MAX_SECONDS,
        next_interval_seconds,
    )
    from app.sync.msg_receipt import compute_status

    # compute_status 全分支
    assert compute_status(3, 0, 0, "created") == "created", "全员待发保持待确认"
    assert compute_status(3, 1, 0, "created") == "confirming", "有人发送 → 确认中"
    assert compute_status(3, 1, 1, "confirming") == "confirming", "未收敛保持确认中"
    assert compute_status(3, 3, 0, "confirming") == "done", "全员已发 → 完成"
    assert compute_status(3, 1, 2, "confirming") == "partial", "无人待发有失败 → 部分完成"
    assert compute_status(3, 1, 2, "canceled") == "canceled", "终态不推进"
    assert compute_status(3, 1, 2, "failed") == "failed", "终态不推进"
    assert compute_status(0, 0, 0, "created") == "created", "无成员保持原状"
    # detail_list 出现企微侧派发的额外成员（single 无 sender 场景）
    assert compute_status(2, 3, 0, "created") == "done", "total 取 max(圈选,回执)"

    # 轮询间隔指数拉长：前 FAST_ROUNDS 轮 = BASE，之后 ×2，MAX 封顶
    assert next_interval_seconds(0) == POLL_BASE_SECONDS
    assert next_interval_seconds(POLL_FAST_ROUNDS - 1) == POLL_BASE_SECONDS
    assert next_interval_seconds(POLL_FAST_ROUNDS) == POLL_BASE_SECONDS * 2
    assert next_interval_seconds(POLL_FAST_ROUNDS + 1) == POLL_BASE_SECONDS * 4
    assert next_interval_seconds(100) == POLL_MAX_SECONDS, "间隔应封顶于 MAX"

    # 窗口 / due 判定
    from app.sync.msg_poller import is_due, is_in_window
    now = datetime.now()
    t_active = SimpleNamespace(status="created", msgid="M1", create_time=now,
                               last_poll_time=None, poll_count=0)
    assert is_in_window(t_active, now) and is_due(t_active, now), "新任务应立即可轮询"
    t_recent = SimpleNamespace(status="created", msgid="M1", create_time=now,
                               last_poll_time=now, poll_count=0)
    assert not is_due(t_recent, now), "刚轮询过不 due"
    t_old = SimpleNamespace(status="created", msgid="M1", create_time=now - timedelta(hours=25),
                            last_poll_time=None, poll_count=0)
    assert not is_in_window(t_old, now) and not is_due(t_old, now), "24h 窗口外停止"
    t_done = SimpleNamespace(status="done", msgid="M1", create_time=now,
                             last_poll_time=None, poll_count=0)
    assert not is_due(t_done, now), "终态不轮询"
    t_nomsgid = SimpleNamespace(status="created", msgid=None, create_time=now,
                                last_poll_time=None, poll_count=0)
    assert not is_due(t_nomsgid, now), "无 msgid（failed）不轮询"


# ===========================================================================
# UNIT-C：回执拉取引擎（mock 客户端 + 内存库）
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


class FakeMsgClient:
    """mock 群发回执客户端：可编程 detail/send + 调用记录 + 失败注入。"""

    def __init__(self, page_size=2):
        self.detail = []            # get_groupmsg_task 的 detail_list
        self.send = {}              # userid -> send_list
        self.page_size = page_size
        self.fail_task = False
        self.task_calls = []
        self.send_calls = []

    async def get_groupmsg_task(self, msgid, cursor="", limit=1000):
        from wecom_client.contacts import WeComApiError
        self.task_calls.append((msgid, str(cursor or "")))
        if self.fail_task:
            raise WeComApiError(81052, "invalid msgid", "unknown")
        offset = int(cursor or 0)
        page = self.detail[offset:offset + self.page_size]
        nxt = offset + self.page_size
        return {"detail_list": page, "next_cursor": str(nxt) if nxt < len(self.detail) else ""}

    async def get_groupmsg_send_result(self, msgid, userid, cursor="", limit=1000):
        from wecom_client.contacts import WeComApiError
        self.send_calls.append((msgid, userid, str(cursor or "")))
        if userid in self.fail_send_users:
            raise WeComApiError(45009, "api freq out of limit", "rate_limit")
        items = self.send.get(userid, [])
        offset = int(cursor or 0)
        page = items[offset:offset + self.page_size]
        nxt = offset + self.page_size
        return {"send_list": page, "next_cursor": str(nxt) if nxt < len(items) else ""}

    fail_send_users = set()


def _new_msg_task(db, msgid="MUNIT", status="created", senders=("u1", "u2")):
    from app.models import WeComMsgTask
    task = WeComMsgTask(
        task_name="单测任务", msgid=msgid, chat_type="single", target_type="specify",
        sender_userids=json.dumps(list(senders)), text_content="t",
        status=status, target_count=2, creator="t", updater="t",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def unit_msg_receipt():
    from sqlalchemy import select

    from app.models import WeComMsgReceipt, WeComMsgSendDetail, WeComMsgTask
    from app.sync.msg_receipt import refresh_msg_task

    db = _unit_session()
    client = FakeMsgClient()
    task = _new_msg_task(db)

    # ---- 阶段一：全 0（detail 分页 2 页）→ 保持 created ----
    client.detail = [
        {"sender_userid": "u1", "status": 0, "send_time": 0},
        {"sender_userid": "u2", "status": 0, "send_time": 0},
    ]
    r1 = run_async(refresh_msg_task(db, client, task))
    db.expire_all()
    task = db.get(WeComMsgTask, task.id)
    assert r1.error is None
    assert task.status == "created", f"阶段一应保持 created: {task.status}"
    assert task.poll_count == 1
    receipts = db.execute(select(WeComMsgReceipt)).scalars().all()
    assert len(receipts) == 2 and all(x.send_status == 0 for x in receipts)
    # 分页：2 成员 / 页 2 → 1 页；验证 task_calls 至少 1 次且 cursor 语义正确
    assert client.task_calls and client.task_calls[0][1] == ""

    # ---- 阶段二：u1 已发送 + 触达明细 → confirming ----
    client.detail = [
        {"sender_userid": "u1", "status": 1, "send_time": 1790000000},
        {"sender_userid": "u2", "status": 0, "send_time": 0},
    ]
    client.send = {"u1": [
        {"external_userid": "wmX1", "status": 1, "send_time": 1790000100},
        {"external_userid": "wmX2", "status": 2, "send_time": 0},
    ]}
    r2 = run_async(refresh_msg_task(db, client, task))
    db.expire_all()
    task = db.get(WeComMsgTask, task.id)
    assert task.status == "confirming", f"阶段二应 confirming: {task.status}"
    details = db.execute(select(WeComMsgSendDetail)).scalars().all()
    assert len(details) == 2
    assert {d.target_key for d in details} == {"wmX1", "wmX2"}
    assert ("MUNIT", "u1", "") in client.send_calls, "应为已发送成员拉取触达明细"
    assert r2.touched_customers == 1

    # ---- 阶段三：u2 失败（无人待发）→ partial ----
    client.detail = [
        {"sender_userid": "u1", "status": 1, "send_time": 1790000000},
        {"sender_userid": "u2", "status": 2, "send_time": 0},
    ]
    run_async(refresh_msg_task(db, client, task))
    db.expire_all()
    task = db.get(WeComMsgTask, task.id)
    assert task.status == "partial", f"阶段三应 partial: {task.status}"

    # ---- 幂等重跑：无新增行 ----
    n_receipts = len(db.execute(select(WeComMsgReceipt)).scalars().all())
    n_details = len(db.execute(select(WeComMsgSendDetail)).scalars().all())
    run_async(refresh_msg_task(db, client, task))
    assert len(db.execute(select(WeComMsgReceipt)).scalars().all()) == n_receipts
    assert len(db.execute(select(WeComMsgSendDetail)).scalars().all()) == n_details

    # ---- 全员发送 → done ----
    client.detail = [
        {"sender_userid": "u1", "status": 1, "send_time": 1790000000},
        {"sender_userid": "u2", "status": 1, "send_time": 1790000500},
    ]
    client.send["u2"] = [{"external_userid": "wmX3", "status": 1, "send_time": 1790000600}]
    r3 = run_async(refresh_msg_task(db, client, task))
    db.expire_all()
    task = db.get(WeComMsgTask, task.id)
    assert task.status == "done", f"全员发送应 done: {task.status}"
    assert r3.touched_customers == 2, "触达数应只计 send_state=1"

    # ---- 拉取失败：状态机不推进（防误判）+ 轮询元数据推进（防忙转） ----
    task2 = _new_msg_task(db, msgid="MFAIL")
    client.fail_task = True
    before = task2.status
    rf = run_async(refresh_msg_task(db, client, task2))
    db.expire_all()
    task2 = db.get(WeComMsgTask, task2.id)
    assert rf.error and task2.status == before, "拉取失败不得推进状态机"
    assert task2.poll_count == 1, "失败也应推进轮询元数据（防忙转）"
    client.fail_task = False

    # ---- 绝对终态任务：跳过（不出站；done/partial 可手动刷新迟到数据） ----
    task3 = _new_msg_task(db, msgid="MCANCEL", status="canceled")
    n_calls = len(client.task_calls)
    r3b = run_async(refresh_msg_task(db, client, task3))
    assert r3b.error is None and len(client.task_calls) == n_calls, "终态任务不应出站"


# ===========================================================================
# mock 企微 HTTP 服务（E2E：gettoken + add_msg_template + 回执拉取）
# ===========================================================================
class MockWeCom:
    """本地 mock 企微服务：可编程群发任务状态 + 调用记录 + 失败注入。"""

    def __init__(self, page_size=2):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.lock = threading.Lock()
        self.page_size = page_size
        self.seq = 0
        self.msg_tasks = {}        # msgid -> {"detail": [...], "send": {uid: [...]}}
        self.add_calls = []        # [body]
        self.task_calls = []       # [(msgid, cursor)]
        self.send_calls = []       # [(msgid, userid, cursor)]
        self.fail_add = None       # {"errcode":..., "errmsg":...}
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
                path = parsed.path
                if path == "/cgi-bin/externalcontact/add_msg_template":
                    with server.lock:
                        server.add_calls.append(body)
                        if server.fail_add is not None:
                            fail = dict(server.fail_add)
                            self._send({"errcode": fail["errcode"], "errmsg": fail["errmsg"]})
                            return
                        server.seq += 1
                        msgid = f"MSGW7{server.seq:04d}"
                        server.msg_tasks[msgid] = {"detail": [], "send": {}}
                    self._send({"errcode": 0, "errmsg": "ok", "msgid": msgid})
                elif path == "/cgi-bin/externalcontact/get_groupmsg_task":
                    msgid = q.get("msgid", [""])[0]
                    cursor = str(body.get("cursor") or "")
                    with server.lock:
                        server.task_calls.append((msgid, cursor))
                        state = server.msg_tasks.get(msgid)
                        detail = list(state["detail"]) if state else []
                        page_size = server.page_size
                    offset = int(cursor or 0)
                    page = detail[offset:offset + page_size]
                    nxt = offset + page_size
                    self._send({"errcode": 0, "errmsg": "ok", "detail_list": page,
                                "next_cursor": str(nxt) if nxt < len(detail) else ""})
                elif path == "/cgi-bin/externalcontact/get_groupmsg_send_result":
                    msgid = q.get("msgid", [""])[0]
                    userid = q.get("userid", [""])[0]
                    cursor = str(body.get("cursor") or "")
                    with server.lock:
                        server.send_calls.append((msgid, userid, cursor))
                        state = server.msg_tasks.get(msgid)
                        items = list((state or {}).get("send", {}).get(userid, []))
                        page_size = server.page_size
                    offset = int(cursor or 0)
                    page = items[offset:offset + page_size]
                    nxt = offset + page_size
                    self._send({"errcode": 0, "errmsg": "ok", "send_list": page,
                                "next_cursor": str(nxt) if nxt < len(items) else ""})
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

    # -- 可编程状态 --
    def set_detail(self, msgid, detail):
        with self.lock:
            if msgid in self.msg_tasks:
                self.msg_tasks[msgid]["detail"] = list(detail)

    def set_send(self, msgid, userid, send_list):
        with self.lock:
            if msgid in self.msg_tasks:
                self.msg_tasks[msgid]["send"][userid] = list(send_list)

    def task_call_count(self):
        with self.lock:
            return len(self.task_calls)

    def task_calls_for(self, msgid):
        """指定 msgid 的回执拉取次数（终态/窗口停止断言用，排除其它任务的合法轮询）。"""
        with self.lock:
            return sum(1 for m, _ in self.task_calls if m == msgid)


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
    log_path = LOG_DIR / "w7_msg_server.log"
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


def _db_url():
    """当前测试库 DSN：MySQL 注入时用之，否则 sqlite TEST_DB 文件。"""
    from tests._qa_db_hook import _get_connection  # noqa: F401
    db_url = os.environ.get("DATABASE_URL", "")
    return db_url if db_url.startswith("mysql") else f"sqlite:///{TEST_DB.as_posix()}"


def seed_org():
    """直插组织 + 客户 + 跟进关系 + 客户群（不触外网）。"""
    now = "2026-11-21 10:00:00"
    from tests._qa_db_hook import qa_execute

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=_db_url())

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
    for euid, name in SEED_CUSTOMERS:
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,type,gender,unionid_enc,unionid_blind,"
            "corp_name,corp_full_name,add_way,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,NULL,NULL,NULL,NULL,NULL,1,1,?,'admin',?,'admin',?,0)",
            (euid, name, now, now, now))
    for wecom_userid, member_id, euid in SEED_FOLLOWS:
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,wecom_userid,"
            "follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,?,?,?,1,?,NULL,"
            "NULL,NULL,1,?,'admin',?,'admin',?,0)",
            (euid, euid, member_id, wecom_userid, "正常", now, now, now, now))
    for chat_id, name, owner, owner_member_id in SEED_GROUPS:
        _ex(
            "INSERT INTO wecom_group_chat (chat_id,name,owner,owner_member_id,member_count,notice,"
            "create_time,status,sync_time,creator,create_time_audit,updater,update_time,deleted)"
            " VALUES (?,?,?,?,2,NULL,?,1,?,'admin',?,'admin',?,0)",
            (chat_id, name, owner, owner_member_id, now, now, now, now))


def seed_freq_history(month_days: int, target: str):
    """频控 seed：当月已创建 month_days 条目标含 target 的历史任务 + 1 条已取消（不计入）。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    from tests._qa_db_hook import qa_execute

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=_db_url())

    for i in range(month_days):
        _ex(
            "INSERT INTO wecom_msg_task (task_name,msgid,chat_type,target_type,tag_filter,"
            "external_userids,chat_ids,sender_userids,allow_select,text_content,attachments,"
            "status,target_count,risk_noted,poll_count,creator_userid,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,'single','specify',NULL,?,NULL,'[\"zhangsan\"]',1,'频控seed',NULL,'done',1,0,0,"
            "NULL,'hist',?,'admin',?,0)",
            (f"频控历史{i:02d}", f"MSGHIST{i:04d}", json.dumps([target]), now, now))
    _ex(
        "INSERT INTO wecom_msg_task (task_name,msgid,chat_type,target_type,tag_filter,"
        "external_userids,chat_ids,sender_userids,allow_select,text_content,attachments,"
        "status,target_count,risk_noted,poll_count,creator_userid,creator,create_time,updater,update_time,deleted)"
        " VALUES ('频控已取消','MSGHISTCANCEL','single','specify',NULL,?,NULL,'[\"zhangsan\"]',1,"
        "'频控seed',NULL,'canceled',1,0,0,NULL,'hist',?,'admin',?,0)",
        (json.dumps([target]), now, now))


def _db_exec(sql, params=()):
    from tests._qa_db_hook import qa_execute
    qa_execute(sql, params, db_url=_db_url())


def _db_one(sql, params=()):
    from tests._qa_db_hook import qa_query
    rows = qa_query(sql, params, db_url=_db_url())
    return rows[0] if rows else None


def _wait_status(base, token, task_id, expected, timeout=8.0):
    """轮询任务详情直至状态达预期（后台轮询协程异步推进）。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        r = call("GET", f"{MSG_BASE}/{task_id}", base, token=token)
        if r.status_code == 200:
            last = r.json()
            if last["status"] == expected:
                return last
        time.sleep(0.2)
    raise AssertionError(f"任务 #{task_id} 状态等待 {expected} 超时（当前 {last and last['status']}）")


def _wait_db(sql, params, expected, timeout=8.0):
    """轮询库内值直至达预期（回执落库异步于状态可见）。"""
    deadline = time.time() + timeout
    value = None
    while time.time() < deadline:
        value = _db_one(sql, params)[0]
        if value == expected:
            return value
        time.sleep(0.2)
    raise AssertionError(f"库内等待超时: {sql} 期望 {expected}，当前 {value}")


def _create(base, token, payload):
    return call("POST", f"{MSG_BASE}", base, token=token, json=payload)


def _payload_single(**kw):
    payload = {
        "task_name": kw.pop("task_name", "W7默认任务"),
        "chat_type": "single",
        "target_type": "specify",
        "external_userids": kw.pop("external_userids", ["wmW7E1aaaa"]),
        "sender_userids": kw.pop("sender_userids", ["zhangsan"]),
        "text": kw.pop("text", "双十一活动上线，点击链接了解详情"),
        "allow_select": True,
    }
    payload.update(kw)
    return payload


def run_e2e(base: str, mock: MockWeCom):
    admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]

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

    # ---------------- 权限预检：wecom_member 无 msg:read → 403；viewer 无 create → 403 ----------------
    r = call("GET", f"{MSG_BASE}", base, token=toks["wmem1"])
    assert r.status_code == 403, "wecom_member 无 wecom:msg:read 应 403"
    r = _create(base, toks["viewer1"], _payload_single(task_name="viewer尝试"))
    assert r.status_code == 403, "viewer 无 wecom:msg:create 应 403"

    # ---------------- 保存配置（指向 mock 企微） ----------------
    r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token, json={
        "corp_id": CORP_ID, "contact_secret": SECRET_CONTACT,
        "app_secret": SECRET_APP, "agent_id": "1000002",
    })
    assert r.status_code == 200, f"配置保存失败: {r.text[:120]}"

    # ---------------- E2E-1a 创建成功（single + specify：行级过滤 + 跟进校验） ----------------
    n_add_before = len(mock.add_calls)
    r = _create(base, admin_token, _payload_single(
        task_name="T1双十一客户群发",
        external_userids=["wmW7E1aaaa", "wmW7E2bbbb", "wmNOPE00001"],  # NOPE 无跟进 → 过滤
        sender_userids=["zhangsan", "lisi"],
        attachments=[{"msgtype": "link", "title": "活动详情", "url": "https://example.com"}],
    ))
    assert r.status_code == 201, f"创建失败: {r.status_code} {r.text[:300]}"
    t1 = r.json()
    assert t1["msgid"] and t1["status"] == "created" and t1["target_count"] == 2, t1
    assert t1["sender_count"] == 2 and t1["risk_noted"] is False
    assert "待" in t1["message"]
    # 企微侧请求体：过滤后目标 + 无 sender（single 按跟进派发）
    body = mock.add_calls[-1]
    assert len(mock.add_calls) == n_add_before + 1, "应恰好发起一次 add_msg_template"
    assert body["chat_type"] == "single" and "sender" not in body
    assert body["external_userid"] == ["wmW7E1aaaa", "wmW7E2bbbb"], body
    assert body["text"]["content"].startswith("双十一")
    assert body["attachments"][0]["msgtype"] == "link"
    assert body["allow_select"] is True
    # 审计
    assert _db_one("SELECT COUNT(*) FROM system_auth_log WHERE action='msg_task_create'")[0] >= 1

    # ---------------- E2E-1b 校验矩阵：422（schema 双保险） ----------------
    # text > 4000 字节（中文 1400 字 = 4200 字节）
    r = _create(base, admin_token, _payload_single(task_name="超文本", text="测" * 1400))
    assert r.status_code == 422, f"文本超 4000 字节应 422: {r.status_code}"
    # 附件 > 9
    r = _create(base, admin_token, _payload_single(
        task_name="超附件",
        attachments=[{"msgtype": "image", "img_key": f"k{i}"} for i in range(10)],
    ))
    assert r.status_code == 422
    # 圈选互斥：single 传 chat_ids
    r = _create(base, admin_token, _payload_single(task_name="互斥1", chat_ids=["wrW7G1"]))
    assert r.status_code == 422
    # group 发送成员必须 1 人
    r = _create(base, admin_token, {
        "task_name": "群发多发送者", "chat_type": "group", "target_type": "specify",
        "chat_ids": ["wrW7G1"], "sender_userids": ["zhangsan", "lisi"], "text": "通知",
    })
    assert r.status_code == 422
    # tag 圈选缺 tag_filter
    r = _create(base, admin_token, {
        "task_name": "缺标签", "chat_type": "single", "target_type": "tag",
        "sender_userids": ["zhangsan"], "text": "t",
    })
    assert r.status_code == 422
    # ---- 圈选互斥全组合矩阵（QA W7 S1-P2 修复固化）----
    # S1 复现：single + tag + external_userids 并存 → 422（曾静默忽略误派发）
    r = _create(base, admin_token, {
        "task_name": "S1复现", "chat_type": "single", "target_type": "tag",
        "tag_filter": [["tA"]], "external_userids": ["wmW7E1aaaa"],
        "sender_userids": ["zhangsan"], "text": "t",
    })
    assert r.status_code == 422, f"S1：tag+指定客户并存应 422: {r.status_code}"
    assert "圈选互斥" in r.text and "input" not in r.text, f"422 不得回显请求体: {r.text[:200]}"
    # 镜像：group + tag + chat_ids 并存 → 422
    r = _create(base, admin_token, {
        "task_name": "镜像", "chat_type": "group", "target_type": "tag",
        "tag_filter": [["tA"]], "chat_ids": ["wrW7G1"],
        "sender_userids": ["lisi"], "text": "t",
    })
    assert r.status_code == 422, "镜像：group+tag+chat_ids 并存应 422"
    # all + external_userids / all + tag_filter → 422（全部圈选不得携带圈选字段）
    r = _create(base, admin_token, _payload_single(task_name="all带客户", target_type="all"))
    assert r.status_code == 422, "all+external_userids 并存应 422"
    r = _create(base, admin_token, {
        "task_name": "all带标签", "chat_type": "single", "target_type": "all",
        "tag_filter": [["tA"]], "sender_userids": ["zhangsan"], "text": "t",
    })
    assert r.status_code == 422, "all+tag_filter 并存应 422"
    # specify + tag_filter 并存 → 422（specify 与标签过滤歧义）
    r = _create(base, admin_token, _payload_single(
        task_name="specify带标签", tag_filter=[["tA"]]))
    assert r.status_code == 422, "specify+tag_filter 并存应 422"
    # 修复不影响正路：纯 tag 圈选合法创建（detail 空任务，之后取消收尾）
    r = _create(base, admin_token, {
        "task_name": "正路tag圈选", "chat_type": "single", "target_type": "tag",
        "tag_filter": [["etW7A", "etW7B"], ["etW7C"]],
        "sender_userids": ["zhangsan"], "text": "标签圈选正文",
    })
    assert r.status_code == 201, f"纯 tag 圈选应不受影响: {r.status_code} {r.text[:200]}"
    t_tag_ok = r.json()
    assert t_tag_ok["target_count"] == 0 and t_tag_ok["status"] == "created"
    assert mock.add_calls[-1]["tag_filter"] == {
        "group": [{"fuzzy": False, "tag_id": ["etW7A", "etW7B"]},
                  {"fuzzy": False, "tag_id": ["etW7C"]}]
    }, "tag_filter 结构转换不受修复影响"
    r = call("POST", f"{MSG_BASE}/{t_tag_ok['id']}/cancel", base, token=admin_token, json={})
    assert r.status_code == 200, "收尾：正路 tag 任务取消"
    # 修复不影响正路：specify 圈选（T1 已验证 201，此处再单发一条收敛断言）
    r = _create(base, admin_token, _payload_single(
        task_name="正路specify", external_userids=["wmW7E2bbbb"]))
    assert r.status_code == 201, "纯 specify 圈选应不受影响"

    # ---------------- E2E-1c 校验矩阵：400（业务校验） ----------------
    # 发送成员不存在/离职
    r = _create(base, admin_token, _payload_single(task_name="幽灵成员", sender_userids=["ghost"]))
    assert r.status_code == 400 and "离职" in r.text, r.text[:200]
    # 圈选客户有效但发送成员无跟进关系（wmW7E3 仅被 lisi 跟进）
    r = _create(base, admin_token, _payload_single(
        task_name="无跟进", external_userids=["wmW7E3cccc"], sender_userids=["zhangsan"]))
    assert r.status_code == 400 and "跟进" in r.text, r.text[:200]
    # 圈选客户全部无效（无任何跟进记录）→ 过滤后为空
    r = _create(base, admin_token, _payload_single(task_name="空圈选", external_userids=["wmNOPE00002"]))
    assert r.status_code == 400 and "为空" in r.text, r.text[:200]

    # ---------------- E2E-1d 校验矩阵：403（sender 越权圈选） ----------------
    # self1（zhangsan SELF）指定不可见成员 wangwu 为发送者
    r = _create(base, toks["self1"], _payload_single(
        task_name="越权发送者", sender_userids=["wangwu"]))
    assert r.status_code == 403, f"越圈选发送成员应 403: {r.status_code}"
    # self1 圈选域外客户（wmW7E3 被 lisi 跟进，不在 zhangsan SELF 可见域）
    r = _create(base, toks["self1"], _payload_single(
        task_name="越权客户", external_userids=["wmW7E3cccc"], sender_userids=["zhangsan"]))
    assert r.status_code == 400, "域外客户应被过滤为空 → 400"

    # ---------------- E2E-1e 行级创建：self1/sub1 各自成功 ----------------
    r = _create(base, toks["self1"], _payload_single(task_name="行级SELF任务"))
    assert r.status_code == 201 and r.json()["creator_name"] == "self1", r.text[:200]
    t_self = r.json()
    assert mock.add_calls[-1]["external_userid"] == ["wmW7E1aaaa"], "self1 只能圈选本人跟进客户"
    # sub1（宝悦子树：zhangsan+lisi）创建 group 群发：sender 必填单一成员
    r = _create(base, toks["sub1"], {
        "task_name": "行级GROUP任务", "chat_type": "group", "target_type": "specify",
        "chat_ids": ["wrW7G2"], "sender_userids": ["lisi"], "text": "群通知",
        "allow_select": False,
    })
    assert r.status_code == 201, r.text[:300]
    t_group = r.json()
    gbody = mock.add_calls[-1]
    assert gbody["chat_type"] == "group" and gbody["sender"] == "lisi"
    assert gbody["chat_id_list"] == ["wrW7G2"] and gbody["allow_select"] is False
    # self1（zhangsan SELF）圈选群主为 lisi 的群 → 过滤为空 400
    r = _create(base, toks["self1"], {
        "task_name": "越权群", "chat_type": "group", "target_type": "specify",
        "chat_ids": ["wrW7G2"], "sender_userids": ["zhangsan"], "text": "t",
    })
    assert r.status_code == 400, "域外群主名下的群应被过滤为空"

    # ---------------- E2E-1f 企微创建失败 → 落库 failed + errcode ----------------
    mock.fail_add = {"errcode": 41051, "errmsg": "add template freq out of limit"}
    r = _create(base, admin_token, _payload_single(task_name="企微失败任务"))
    assert r.status_code == 201, f"企微失败也应落库返回: {r.status_code} {r.text[:200]}"
    t_fail = r.json()
    assert t_fail["status"] == "failed" and t_fail["fail_errcode"] == 41051, t_fail
    assert "失败" in t_fail["message"]
    mock.fail_add = None
    # failed 任务不轮询（无 msgid）
    assert t_fail["msgid"] is None

    # ---------------- E2E-1g 频控预检：409 + force ----------------
    month_days = calendar.monthrange(datetime.now().year, datetime.now().month)[1]
    seed_freq_history(month_days, "wmW7E1aaaa")
    n_add_before = len(mock.add_calls)
    r = _create(base, admin_token, _payload_single(
        task_name="频控风险任务",
        external_userids=["wmW7E1aaaa", "wmW7E2bbbb"],
        sender_userids=["zhangsan"],
    ))
    assert r.status_code == 409, f"频控超限应 409: {r.status_code} {r.text[:200]}"
    detail = r.json()["detail"]
    assert detail["limit"] == month_days, f"上限应=当月天数: {detail}"
    assert detail["over_limit_count"] == 1
    assert "wmW7E1aaaa" in detail["over_limit_samples"]
    assert len(mock.add_calls) == n_add_before, "409 拒绝时不应调企微"
    # force 重试 → 创建成功 + risk_noted
    r = _create(base, admin_token, _payload_single(
        task_name="频控风险任务",
        external_userids=["wmW7E1aaaa", "wmW7E2bbbb"],
        sender_userids=["zhangsan"],
        force=True,
    ))
    assert r.status_code == 201, r.text[:300]
    t_risk = r.json()
    assert t_risk["risk_noted"] is True and t_risk["risk_confirmed"] is True, t_risk

    # ---------------- E2E-2 回执轮询真实运行（状态机推进） ----------------
    # 阶段一：全 0 → 保持 created，成员回执落库（先等回执落库再断言）
    mock.set_detail(t1["msgid"], [
        {"sender_userid": "zhangsan", "status": 0, "send_time": 0},
        {"sender_userid": "lisi", "status": 0, "send_time": 0},
    ])
    _wait_db("SELECT COUNT(*) FROM wecom_msg_receipt WHERE msg_task_id=?", (t1["id"],), 2)
    d = call("GET", f"{MSG_BASE}/{t1['id']}", base, token=admin_token).json()
    assert d["status"] == "created", f"阶段一应保持 created: {d['status']}"
    stats = d["stats"]
    assert stats["total_members"] == 2 and stats["sent_members"] == 0 and stats["pending_members"] == 2
    members = {m["member_userid"]: m for m in d["members"]}
    assert set(members) == {"zhangsan", "lisi"}
    assert members["zhangsan"]["member_name"] == "张三", "成员名应解析"
    assert _db_one("SELECT poll_count FROM wecom_msg_task WHERE id=?", (t1["id"],))[0] >= 1, \
        "后台轮询协程应已真实运行"
    # 阶段二：zhangsan 已发送 + 触达明细 → confirming
    mock.set_detail(t1["msgid"], [
        {"sender_userid": "zhangsan", "status": 1, "send_time": int(time.time()) - 60},
        {"sender_userid": "lisi", "status": 0, "send_time": 0},
    ])
    mock.set_send(t1["msgid"], "zhangsan", [
        {"external_userid": "wmW7E1aaaa", "status": 1, "send_time": int(time.time()) - 60},
        {"external_userid": "wmW7E2bbbb", "status": 1, "send_time": int(time.time()) - 60},
    ])
    d = _wait_status(base, admin_token, t1["id"], "confirming")
    assert d["stats"]["sent_members"] == 1 and d["stats"]["pending_members"] == 1
    assert d["stats"]["touched_customers"] == 2
    member_z = [m for m in d["members"] if m["member_userid"] == "zhangsan"][0]
    assert member_z["send_status"] == 1 and member_z["touch_count"] == 2
    # 触达明细分页 + 名称解析
    r = call("GET", f"{MSG_BASE}/{t1['id']}/send-result?page=1&page_size=2", base, token=admin_token)
    assert r.status_code == 200 and r.json()["total"] == 2
    items = {i["external_userid"]: i for i in r.json()["items"]}
    assert items["wmW7E1aaaa"]["customer_name"] == "客户陈一"
    assert items["wmW7E1aaaa"]["member_name"] == "张三"
    assert items["wmW7E1aaaa"]["send_state"] == 1
    # 阶段三：全员发送 + lisi 触达 → done
    mock.set_detail(t1["msgid"], [
        {"sender_userid": "zhangsan", "status": 1, "send_time": int(time.time()) - 60},
        {"sender_userid": "lisi", "status": 1, "send_time": int(time.time()) - 30},
    ])
    mock.set_send(t1["msgid"], "lisi", [
        {"external_userid": "wmW7E2bbbb", "status": 1, "send_time": int(time.time()) - 30},
    ])
    d = _wait_status(base, admin_token, t1["id"], "done")
    assert d["stats"]["sent_members"] == 2 and d["stats"]["pending_members"] == 0
    assert d["stats"]["touched_customers"] == 3
    # 触达明细共 3 条，page_size=2 → 2 页
    r = call("GET", f"{MSG_BASE}/{t1['id']}/send-result?page=2&page_size=2", base, token=admin_token)
    assert len(r.json()["items"]) == 1
    # 幂等：receipt/detail 行数稳定（uk 约束）
    n_receipt = _db_one("SELECT COUNT(*) FROM wecom_msg_receipt WHERE msg_task_id=?", (t1["id"],))[0]
    n_detail = _db_one("SELECT COUNT(*) FROM wecom_msg_send_detail WHERE msg_task_id=?", (t1["id"],))[0]
    assert n_receipt == 2 and n_detail == 3, (n_receipt, n_detail)

    # 终态停止：done 后轮询器不再拉取该任务（按 msgid 统计，排除其它任务的合法轮询）
    calls_done = mock.task_calls_for(t1["msgid"])
    time.sleep(1.2)
    assert mock.task_calls_for(t1["msgid"]) == calls_done, \
        f"终态任务应停止轮询: {mock.task_calls_for(t1['msgid'])} > {calls_done}"

    # 24h 窗口外停止：把 created 任务 create_time/last_poll_time 挪到 25h 前
    # （该任务此前已在轮询：poll_count ≥ 1，否则该断言无意义）
    assert _db_one("SELECT poll_count FROM wecom_msg_task WHERE id=?",
                   (t_group["id"],))[0] >= 1, "窗口停止断言前提不成立（此前未被轮询）"
    old = (datetime.now() - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S")
    _db_exec("UPDATE wecom_msg_task SET create_time=?, last_poll_time=? WHERE id=?",
             (old, old, t_group["id"]))
    calls_before = mock.task_calls_for(t_group["msgid"])
    time.sleep(1.2)
    assert mock.task_calls_for(t_group["msgid"]) == calls_before, \
        f"24h 窗口外应停止轮询: {mock.task_calls_for(t_group['msgid'])} > {calls_before}"

    # ---------------- E2E-3 手动刷新（不等轮询节拍，立即拉取） ----------------
    mock.set_detail(t_risk["msgid"], [
        {"sender_userid": "zhangsan", "status": 1, "send_time": int(time.time()) - 10},
    ])
    mock.set_send(t_risk["msgid"], "zhangsan", [
        {"external_userid": "wmW7E1aaaa", "status": 1, "send_time": int(time.time()) - 10},
        {"external_userid": "wmW7E2bbbb", "status": 1, "send_time": int(time.time()) - 10},
    ])
    r = call("POST", f"{MSG_BASE}/{t_risk['id']}/refresh", base, token=admin_token, json={})
    assert r.status_code == 200, r.text[:200]
    rf = r.json()
    assert rf["status"] == "done" and "已发送成员" in rf["message"], rf
    d = call("GET", f"{MSG_BASE}/{t_risk['id']}", base, token=admin_token).json()
    assert d["stats"]["touched_customers"] == 2

    # ---------------- E2E-4 取消语义 ----------------
    # 目标选 wmW7E2bbbb（频控未超限：wmW7E1aaaa 已被 seed 打满当月额度）
    r = _create(base, admin_token, _payload_single(
        task_name="待取消任务", external_userids=["wmW7E2bbbb"]))
    assert r.status_code == 201, f"待取消任务创建失败: {r.text[:200]}"
    t_cancel = r.json()
    # 不可见任务（self1 SELF 域外）→ 404 防探测（先于 own-or-privileged 判定）
    r = call("POST", f"{MSG_BASE}/{t_cancel['id']}/cancel", base, token=toks["self1"], json={})
    assert r.status_code == 404, "不可见任务取消应 404（防探测）"
    # 可见但非创建者（sub1 SUB 域内可见 self1 的任务）→ 403 own-or-privileged
    r = call("POST", f"{MSG_BASE}/{t_self['id']}/cancel", base, token=toks["sub1"], json={})
    assert r.status_code == 403, f"非创建者取消可见任务应 403: {r.status_code}"
    # viewer（无 create 权限）→ 403
    r = call("POST", f"{MSG_BASE}/{t_cancel['id']}/cancel", base, token=toks["viewer1"], json={})
    assert r.status_code == 403, "无 msg:create 取消应 403"
    # 创建者取消 → 200（本地语义，如实说明无撤回接口）
    r = call("POST", f"{MSG_BASE}/{t_cancel['id']}/cancel", base, token=admin_token, json={})
    assert r.status_code == 200, r.text[:200]
    tc = r.json()
    assert tc["status"] == "canceled" and tc["cancel_time"], tc
    assert "撤回" in tc["message"], "取消响应应如实说明企微无撤回接口"
    # 重复取消 → 400
    r = call("POST", f"{MSG_BASE}/{t_cancel['id']}/cancel", base, token=admin_token, json={})
    assert r.status_code == 400
    # 已发送任务取消 → 400（已有成员确认/发送）
    r = call("POST", f"{MSG_BASE}/{t1['id']}/cancel", base, token=admin_token, json={})
    assert r.status_code == 400, "done 任务取消应 400"
    # 审计
    assert _db_one("SELECT COUNT(*) FROM system_auth_log WHERE action='msg_task_cancel'")[0] >= 1

    # ---------------- E2E-5 行级矩阵 + 404 防探测 ----------------
    # admin 全量（ALL 不限创建者）：admin 4（T1/企微失败/频控force/待取消）+
    # self1/sub1 2 + 正路tag/specify 矩阵回归 2 + 频控 seed（month_days + 1 canceled）
    r = call("GET", f"{MSG_BASE}?page=1&page_size=100", base, token=admin_token)
    admin_total = r.json()["total"]
    expected_admin = 8 + month_days + 1
    assert admin_total == expected_admin, f"admin 应见全部 {expected_admin}: {admin_total}"
    # self1（zhangsan SELF）：names={self1}（无他人绑定 zhangsan）→ 仅本人任务
    r = call("GET", f"{MSG_BASE}", base, token=toks["self1"])
    assert r.json()["total"] == 1 and r.json()["items"][0]["id"] == t_self["id"], r.json()
    # sub1（宝悦子树 zhangsan+lisi）：names={sub1, self1}（viewer1 绑 lisi 但未创建任务）
    r = call("GET", f"{MSG_BASE}", base, token=toks["sub1"])
    ids = {it["id"] for it in r.json()["items"]}
    assert ids == {t_self["id"], t_group["id"]}, ids
    # leader1（DEPT 宝悦本部门=zhangsan）：names={leader1, self1} → 仅 self 任务
    r = call("GET", f"{MSG_BASE}", base, token=toks["leader1"])
    assert r.json()["total"] == 1 and r.json()["items"][0]["id"] == t_self["id"]
    # viewer1（lisi SELF）：names={viewer1} → 0
    r = call("GET", f"{MSG_BASE}", base, token=toks["viewer1"])
    assert r.json()["total"] == 0, "viewer（lisi SELF）应见 0 条"
    # 404 防探测：不可见与不存在逐字节一致
    r_invisible = call("GET", f"{MSG_BASE}/{t1['id']}", base, token=toks["self1"])
    r_nonexist = call("GET", f"{MSG_BASE}/999999", base, token=toks["self1"])
    assert r_invisible.status_code == 404 and r_nonexist.status_code == 404
    assert r_invisible.text == r_nonexist.text, "不可见与不存在响应应逐字节一致"
    # 触达明细同样 404 防探测
    r_sr = call("GET", f"{MSG_BASE}/{t1['id']}/send-result", base, token=toks["self1"])
    r_sr2 = call("GET", f"{MSG_BASE}/999999/send-result", base, token=toks["self1"])
    assert r_sr.status_code == 404 and r_sr2.status_code == 404
    assert r_sr.text == r_sr2.text
    # 状态/类型筛选
    r = call("GET", f"{MSG_BASE}?status=failed&keyword=企微失败", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["fail_errcode"] == 41051
    r = call("GET", f"{MSG_BASE}?chat_type=group", base, token=admin_token)
    assert all(it["chat_type"] == "group" for it in r.json()["items"])

    return {"month_days": month_days, "admin_total": admin_total,
            "add_calls": len(mock.add_calls)}


def run_frontend_checks(base: str):
    r = call("GET", "/static/index.html", base)
    assert r.status_code == 200
    html = r.text
    for key in ('id="page-msglist"', 'id="tb-msg"', 'id="msg-kw"', 'id="msg-status"',
                'id="msg-ctype"', 'id="m-msgnew"', 'id="m-msgdetail"', 'id="m-msgrisk"',
                'id="btn-msg-new"', 'id="msgnew-p1"', 'id="msgnew-p2"', 'id="msgnew-p3"',
                'id="msgnew-p4"', 'id="msg-detail-body"', 'id="btn-msgdetail-refresh"',
                'id="btn-msgrisk-force"', 'data-mod="msg"',
                '<option value="created">待成员确认</option>', '触达运营'):
        assert key in html, f"管理壳缺少群发元素: {key}"
    js = call("GET", "/static/js/admin.js", base).text
    for key in ('MSG_API = "/api/v1/wecom/msg-tasks"', 'wecom:msg:read', 'wecom:msg:create',
                "loadMsgTasks", "openMsgDetail", "submitMsgCreate", "renderMsgRisk",
                "MSG_STATUS_TAG", "msgWizardStep", "loadMsgSendResult", "MSG_SEND_STATE_LABEL",
                "cancelMsgTask", 'page: "msglist"', 'name: "触达运营"'):
        assert key in js, f"admin.js 缺少群发逻辑: {key}"


def run_sec_checks(log_path: Path):
    log = log_path.read_text(encoding="utf-8")
    for secret in ALL_PLAINTEXTS:
        assert secret not in log, f"服务日志泄漏 secret 明文: {secret}"
    assert MOCK_TOKEN not in log, "服务日志泄漏 access_token"
    for text in resp_bodies:
        for secret in ALL_PLAINTEXTS:
            assert secret not in text, f"API 响应泄漏 secret 明文: {secret}"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    print("QA（W7 批量群发任务 + 发送回执）开始")
    if TEST_DB.exists():
        TEST_DB.unlink()

    # 确保父进程 DATABASE_URL 已设置（供抽象层直查断言；MySQL 模式下 hook 已注入）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    print("\n== UNIT-A 防腐层 GroupMsgClient ==")
    try:
        unit_groupmsg_client()
        record("PASS", "群发防腐层：add_msg_template 请求体/前置强制/回执 query 参数/重放")
    except AssertionError as exc:
        record("FAIL", "群发防腐层：add_msg_template 请求体/前置强制/回执 query 参数/重放", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "群发防腐层：add_msg_template 请求体/前置强制/回执 query 参数/重放",
               f"非预期异常 {type(exc).__name__}: {exc}")

    print("\n== UNIT-B 状态机 + 轮询调度 ==")
    try:
        unit_status_machine()
        record("PASS", "状态机纯函数/指数拉长/窗口与 due 判定")
    except AssertionError as exc:
        record("FAIL", "状态机纯函数/指数拉长/窗口与 due 判定", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "状态机纯函数/指数拉长/窗口与 due 判定",
               f"非预期异常 {type(exc).__name__}: {exc}")

    print("\n== UNIT-C 回执拉取引擎 ==")
    try:
        unit_msg_receipt()
        record("PASS", "回执引擎：两阶段推进/触达明细/幂等/失败不推进/终态跳过")
    except AssertionError as exc:
        record("FAIL", "回执引擎：两阶段推进/触达明细/幂等/失败不推进/终态跳过", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "回执引擎：两阶段推进/触达明细/幂等/失败不推进/终态跳过",
               f"非预期异常 {type(exc).__name__}: {exc}")

    mock = MockWeCom(page_size=2).start()
    proc, base, log_path = None, None, None
    extra = {}
    try:
        proc, base, log_path = start_server(mock.base)
        print(f"\n== E2E 群发（服务 {base}，mock 企微 {mock.base}，轮询加速 0.2s）==")
        try:
            extra = run_e2e(base, mock)
            record("PASS", "E2E 全组：创建校验矩阵/频控 409+force/回执轮询状态机/停止条件/取消/行级")
        except AssertionError as exc:
            record("FAIL", "E2E 全组：创建校验矩阵/频控 409+force/回执轮询状态机/停止条件/取消/行级", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "E2E 全组：创建校验矩阵/频控 409+force/回执轮询状态机/停止条件/取消/行级",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== FE 前端（触达运营/群发任务）==")
        try:
            run_frontend_checks(base)
            record("PASS", "群发列表页/4 步向导/详情/风险弹窗/权限点菜单")
        except AssertionError as exc:
            record("FAIL", "群发列表页/4 步向导/详情/风险弹窗/权限点菜单", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "群发列表页/4 步向导/详情/风险弹窗/权限点菜单",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== SEC 安全验证 ==")
        try:
            run_sec_checks(log_path)
            record("PASS", "响应/日志无 secret、token 明文")
        except AssertionError as exc:
            record("FAIL", "响应/日志无 secret、token 明文", str(exc))
    finally:
        if proc is not None:
            stop_server(proc)
        mock.stop()

    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    lines = ["", "=" * 72, f"QA（W7）测试报告 | 通过 {n_pass} | 失败 {n_fail}", "=" * 72]
    for s, name, msg in results:
        lines.append(f"[{s:4}] {name}" + (f"  —— {msg}" if msg else ""))
    if extra:
        lines.append("")
        lines.append(f"频控上限（当月天数）: {extra.get('month_days')}；"
                     f"admin 可见任务总数: {extra.get('admin_total')}；"
                     f"add_msg_template 出站次数: {extra.get('add_calls')}")
    report = "\n".join(lines)
    print(report)
    REPORT_FILE.write_text(report + "\n", encoding="utf-8")
    print(f"\n报告: {REPORT_FILE}")

    if n_fail == 0 and TEST_DB.exists():
        TEST_DB.unlink()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
