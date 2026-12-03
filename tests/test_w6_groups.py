# -*- coding: utf-8 -*-
"""QA 验证脚本：W6 客户群同步 + 群列表/详情。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w6_groups.py

覆盖：
  UNIT-A 防腐层 GroupChatClient（mock httpx）：groupchat_list 请求体
        （owner_filter ≤100 前置强制 / status_filter / cursor 分页）/
        groupchat_get / 81017 错误透传 / token 失效重放
  UNIT-B 群同步引擎（mock 客户端 + 内存库）：150 群主 → 2 批分批调用断言
        （owner_filter 每次 ≤100）、多页翻页、外部成员 unionid 加密+盲索引、
        成员增减软失效、解散快照、幂等重跑全 skip、单批失败 partial
        （失败批次不误判解散）、白名单失败任务 failed、空名单 success
  E2E（本地 mock 企微 HTTP 服务 + 独立库 + 空闲端口）：
        E2E-1 群同步（成功/幂等/成员退群/解散快照）+ 81017 规避
              （mock 对无 owner_filter 的 list 直接报 81017）
        E2E-2 群列表筛选（keyword/owner/member_count 区间/create_time 范围/status）
        E2E-3 群详情（成员身份标注/名称解析/unionid 脱敏/404 防探测逐字节一致）
        E2E-4 行级矩阵（SELF/DEPT/SUB/ALL/wecom_member）
        E2E-5 万级压测（1 万群 + 5 万成员，三档 + admin 均 ≤2s）
        E2E-6 触发权限（无 sync:trigger → 403）
  FE    群管理页/群详情弹窗关键元素与权限点
  SEC   服务日志无 secret/token 明文；响应无 unionid 明文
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
TEST_DB = PROJECT_DIR / "data" / "qa_w6_groups.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w6_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ["SCRM_SYNC_RETRY_BASE"] = "0.05"
os.environ["SCRM_SYNC_RETRY_MAX"] = "2"

import httpx  # noqa: E402

results = []
resp_bodies = []

ADMIN_PASSWORD = "W6AdminPass_Qa123"
SECRET_CONTACT = "QAW6ContactSecret_9mN2xR5"
SECRET_APP = "QAW6AppSecret_K7pQ4T8"
ALL_PLAINTEXTS = [SECRET_CONTACT, SECRET_APP]
# 外部成员 unionid 明文（响应/日志绝不出现）
UNIONID_PLAINTEXTS = ["oW6UnionAaa1111", "oW6UnionBbb2222", "oW6UnionCcc3333"]
MOCK_TOKEN = "mock-w6-token"

PWD_SELF1 = "W6SelfOne_456"
PWD_SUB1 = "W6SubOne_012"
PWD_LEADER1 = "W6LeaderOne_678"
PWD_VIEWER1 = "W6ViewerOne_789"
PWD_WMEM1 = "W6WmemOne_345"

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
SYNC_BASE = "/api/v1/wecom/sync"
GROUP_BASE = "/api/v1/wecom/groups"
CONFIG_BASE = "/api/v1/wecom/config"

CORP_ID = "wwW6CorpId000006"

# ---------------------------------------------------------------------------
# 组织数据（与 W4/W5 一致）：部门 local id 1..5；成员 local id 1..4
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
# 外部客户（群成员名称解析用）
SEED_CUSTOMERS = [
    ("wmW6E1aaaa", "客户陈一"),
    ("wmW6E2bbbb", "客户孙二"),
    ("wmW6E3cccc", "客户王三"),
]

# mock 企微客户群数据（groupchat/get 返回 group_chat；list 按 owner 过滤）
TS_G1 = int(datetime(2026, 11, 1, 10, 0, 0).timestamp())
TS_G2 = int(datetime(2026, 11, 5, 10, 0, 0).timestamp())
TS_G3 = int(datetime(2026, 11, 10, 10, 0, 0).timestamp())
TS_JOIN = int(datetime(2026, 11, 6, 9, 0, 0).timestamp())

MOCK_GROUPS = {
    "wrG6G1": {
        "chat_id": "wrG6G1", "name": "宝悦VIP客户群", "owner": "zhangsan",
        "create_time": TS_G1, "notice": "到店试驾请提前群内预约",
        "member_list": [
            {"userid": "zhangsan", "type": 1, "join_time": TS_JOIN},
            {"userid": "lisi", "type": 1, "join_time": TS_JOIN},
            {"userid": "wmW6E1aaaa", "type": 2, "join_time": TS_JOIN, "unionid": "oW6UnionAaa1111"},
            {"userid": "wmW6E2bbbb", "type": 2, "join_time": TS_JOIN, "unionid": "oW6UnionBbb2222"},
        ],
    },
    "wrG6G2": {
        "chat_id": "wrG6G2", "name": "宝悦试驾意向群", "owner": "lisi",
        "create_time": TS_G2, "notice": "",
        "member_list": [
            {"userid": "lisi", "type": 1, "join_time": TS_JOIN},
            {"userid": "wmW6E2bbbb", "type": 2, "join_time": TS_JOIN, "unionid": "oW6UnionBbb2222"},
        ],
    },
    "wrG6G3": {
        "chat_id": "wrG6G3", "name": "宝创车主服务群", "owner": "wangwu",
        "create_time": TS_G3, "notice": "车主服务与保养通知群",
        "member_list": [
            {"userid": "wangwu", "type": 1, "join_time": TS_JOIN},
            {"userid": "wmW6E3cccc", "type": 2, "join_time": TS_JOIN, "unionid": "oW6UnionCcc3333"},
        ],
    },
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
# UNIT-A：GroupChatClient（mock httpx 响应）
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
        assert scope == "contact", f"客户群接口必须用 contact scope: {scope}"
        from wecom_client.token import TokenResult
        return TokenResult(success=True, errcode=0, errmsg="ok", error_type="success",
                           elapsed_ms=0, access_token="FAKE_GROUP_TOKEN")

    def invalidate(self, config_id, scope=None):
        self.invalidated.append((config_id, scope))


def _client_with(stub):
    from wecom_client.groupchat import GroupChatClient
    return GroupChatClient(1, "corp", "secret", http_client=stub, store=StubTokenStore())


def unit_groupchat_client():
    from wecom_client.contacts import WeComApiError
    from wecom_client.groupchat import GROUPCHAT_GET_PATH, GROUPCHAT_LIST_PATH
    from wecom_client.token import WECOM_API_BASE

    # groupchat_list：请求体（owner_filter / status_filter / cursor / limit）
    stub = StubHttpClient([
        StubResponse({"errcode": 0, "group_chat_list": [{"chat_id": "wrT1", "status": 0}],
                      "next_cursor": "3"}),
        StubResponse({"errcode": 0, "group_chat_list": [], "next_cursor": ""}),
    ])
    client = _client_with(stub)
    page = run_async(client.groupchat_list(owner_filter=["u1", "u2"], cursor="", status_filter=0))
    method, url, params, body = stub.requests[0]
    assert method == "POST" and url == f"{WECOM_API_BASE}{GROUPCHAT_LIST_PATH}"
    assert "access_token" in params, "请求须携带 access_token 查询参数"
    assert body["owner_filter"] == {"userid_list": ["u1", "u2"]}, body
    assert body["status_filter"] == 0 and body["cursor"] == "" and body["limit"] == 1000, body
    assert page["group_chat_list"][0]["chat_id"] == "wrT1" and page["next_cursor"] == "3"
    # 翻页：cursor 透传
    run_async(client.groupchat_list(owner_filter=["u1", "u2"], cursor="3"))
    assert stub.requests[1][3]["cursor"] == "3"

    # 不传 owner_filter → 请求体无 owner_filter 键（真实企微此时可见范围>1000 报 81017）
    stub = StubHttpClient([StubResponse({"errcode": 0, "group_chat_list": []})])
    client = _client_with(stub)
    run_async(client.groupchat_list())
    assert "owner_filter" not in stub.requests[0][3]

    # owner_filter > 100 → 本地前置抛错（81017 规避），不发起出站请求
    stub = StubHttpClient([])
    client = _client_with(stub)
    try:
        run_async(client.groupchat_list(owner_filter=[f"u{i}" for i in range(101)]))
        raise AssertionError("owner_filter 超 100 应前置抛错")
    except WeComApiError as exc:
        assert "100" in str(exc)
    assert not stub.requests, "前置失败不应发起出站请求"

    # groupchat_get：请求体 + group_chat 解析
    stub = StubHttpClient([
        StubResponse({"errcode": 0, "group_chat": {"chat_id": "wrT1", "name": "群", "owner": "u1"}}),
    ])
    client = _client_with(stub)
    gc = run_async(client.groupchat_get("wrT1"))
    method, url, params, body = stub.requests[0]
    assert method == "POST" and url == f"{WECOM_API_BASE}{GROUPCHAT_GET_PATH}"
    assert body == {"chat_id": "wrT1"}
    assert gc["chat_id"] == "wrT1" and gc["owner"] == "u1"
    # 空 chat_id → 前置抛错
    try:
        run_async(client.groupchat_get(""))
        raise AssertionError("空 chat_id 应抛错")
    except WeComApiError:
        pass

    # 81017 错误透传（不指定 owner_filter 且可见范围>1000）
    stub = StubHttpClient([StubResponse({"errcode": 81017, "errmsg": "visible to user beyond 1000, please use owner_filter"})])
    client = _client_with(stub)
    try:
        run_async(client.groupchat_list())
        raise AssertionError("81017 应抛 WeComApiError")
    except WeComApiError as exc:
        assert exc.errcode == 81017, f"81017 应原样透传: {exc.errcode}"

    # token 失效重放（40014）：失效缓存后重试一次成功
    stub = StubHttpClient([
        StubResponse({"errcode": 40014, "errmsg": "invalid access_token"}),
        StubResponse({"errcode": 0, "group_chat_list": [{"chat_id": "wrR", "status": 0}]}),
    ])
    client = _client_with(stub)
    page = run_async(client.groupchat_list(owner_filter=["u1"]))
    assert page["group_chat_list"][0]["chat_id"] == "wrR" and len(stub.requests) == 2


# ===========================================================================
# UNIT-B：群同步引擎（mock 客户端 + 内存库）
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


class FakeGroupClient:
    """mock 群客户端：可编程群库 + list 调用记录 + 分批/翻页失败注入。"""

    def __init__(self, whitelist, groups, page_size=3,
                 fail_whitelist=False, fail_list_calls=None, fail_get_chats=None,
                 fail_owners=None):
        self.whitelist = list(whitelist)
        self.groups = {g["chat_id"]: json.loads(json.dumps(g)) for g in groups.values()} \
            if isinstance(groups, dict) else {g["chat_id"]: json.loads(json.dumps(g)) for g in groups}
        self.page_size = page_size
        self.fail_whitelist = fail_whitelist
        self.fail_list_calls = set(fail_list_calls or [])
        self.fail_get_chats = set(fail_get_chats or [])
        self.fail_owners = set(fail_owners or [])
        self.list_calls = []   # [(owner_tuple, cursor)]
        self.get_calls = []    # [chat_id]

    async def get_follow_user_list(self):
        if self.fail_whitelist:
            from wecom_client.contacts import WeComApiError
            raise WeComApiError(40029, "invalid secret", "auth_error")
        return [{"userid": u} for u in self.whitelist]

    async def groupchat_list(self, owner_filter=None, cursor="", limit=1000, status_filter=0):
        from wecom_client.contacts import WeComApiError
        self.list_calls.append((tuple(owner_filter or ()), str(cursor or "")))
        owners = set(owner_filter or ())
        if len(self.list_calls) in self.fail_list_calls or (self.fail_owners & owners):
            raise WeComApiError(81017, "visible to user beyond 1000, must use owner_filter", "unknown")
        matched = sorted(
            (g for g in self.groups.values() if g["owner"] in owners),
            key=lambda g: g["chat_id"],
        )
        offset = int(cursor or 0)
        page_items = matched[offset:offset + self.page_size]
        nxt = offset + self.page_size
        return {
            "group_chat_list": [{"chat_id": g["chat_id"], "status": 0} for g in page_items],
            "next_cursor": str(nxt) if nxt < len(matched) else "",
        }

    async def groupchat_get(self, chat_id):
        from wecom_client.contacts import WeComApiError
        self.get_calls.append(chat_id)
        if chat_id in self.fail_get_chats:
            raise WeComApiError(60111, "chatid not found", "unknown")
        g = self.groups.get(chat_id)
        if g is None:
            raise WeComApiError(60111, "chatid not found", "unknown")
        return json.loads(json.dumps(g))


def _new_group_task(db):
    from app.models import WeComSyncTask
    task = WeComSyncTask(task_type="groups", trigger_type="manual", status="running",
                         creator="t", updater="t")
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


UNIT_WHITELIST = [f"owner{i:03d}" for i in range(150)]  # 150 群主 → 2 批（100 + 50）
UNIT_UNIONIDS = ["oU6UnionAaa0001", "oU6UnionBbb0002", "oU6UnionCcc0003"]
UNIT_GROUPS = {
    "wrU1": {"chat_id": "wrU1", "name": "单测群一", "owner": UNIT_WHITELIST[0],
             "create_time": 1790000000, "notice": "n1",
             "member_list": [
                 {"userid": UNIT_WHITELIST[0], "type": 1, "join_time": 1790000100},
                 {"userid": UNIT_WHITELIST[1], "type": 1, "join_time": 1790000100},
                 {"userid": "wmUX1", "type": 2, "join_time": 1790000200, "unionid": UNIT_UNIONIDS[0]},
                 {"userid": "wmUX2", "type": 2, "join_time": 1790000200, "unionid": UNIT_UNIONIDS[1]},
             ]},
    "wrU2": {"chat_id": "wrU2", "name": "单测群二", "owner": UNIT_WHITELIST[149],
             "create_time": 1790000000, "notice": None,
             "member_list": [
                 {"userid": UNIT_WHITELIST[149], "type": 1, "join_time": 1790000100},
                 {"userid": "wmUX1", "type": 2, "join_time": 1790000100, "unionid": UNIT_UNIONIDS[0]},
             ]},
    "wrU3": {"chat_id": "wrU3", "name": "单测群三", "owner": UNIT_WHITELIST[2],
             "create_time": 1790000000, "notice": None,
             "member_list": [
                 {"userid": UNIT_WHITELIST[2], "type": 1, "join_time": 1790000100},
                 {"userid": "wmUX3", "type": 2, "join_time": 1790000100, "unionid": UNIT_UNIONIDS[2]},
             ]},
    "wrU4": {"chat_id": "wrU4", "name": "单测群四", "owner": UNIT_WHITELIST[3],
             "create_time": 1790000000, "notice": None,
             "member_list": [{"userid": UNIT_WHITELIST[3], "type": 1, "join_time": 1790000100}]},
    "wrU5": {"chat_id": "wrU5", "name": "单测群五", "owner": UNIT_WHITELIST[4],
             "create_time": 1790000000, "notice": None,
             "member_list": [{"userid": UNIT_WHITELIST[4], "type": 1, "join_time": 1790000100}]},
    "wrU6": {"chat_id": "wrU6", "name": "单测群六", "owner": UNIT_WHITELIST[5],
             "create_time": 1790000000, "notice": None,
             "member_list": [{"userid": UNIT_WHITELIST[5], "type": 1, "join_time": 1790000100}]},
    "wrU7": {"chat_id": "wrU7", "name": "单测群七", "owner": UNIT_WHITELIST[6],
             "create_time": 1790000000, "notice": None,
             "member_list": [{"userid": UNIT_WHITELIST[6], "type": 1, "join_time": 1790000100}]},
    "wrU8": {"chat_id": "wrU8", "name": "单测群八", "owner": UNIT_WHITELIST[7],
             "create_time": 1790000000, "notice": None,
             "member_list": [{"userid": UNIT_WHITELIST[7], "type": 1, "join_time": 1790000100}]},
}


def unit_groups_sync():
    from sqlalchemy import select

    from app.crypto import blind_index
    from app.models import WeComGroupChat, WeComGroupMember, WeComSyncLog, WeComSyncTask
    from app.sync.groups import run_groups_sync

    db = _unit_session()
    client = FakeGroupClient(UNIT_WHITELIST, UNIT_GROUPS, page_size=3)

    # ---- 第一次同步：8 群（7 群在批 1 + 1 群在批 2），13 成员 ----
    task = _new_group_task(db)
    status = run_async(run_groups_sync(db, client, task.id))
    db.expire_all()
    task = db.get(WeComSyncTask, task.id)
    assert status == "success", f"任务状态异常: {status}"
    groups = {g.chat_id: g for g in db.execute(select(WeComGroupChat)).scalars()}
    assert len(groups) == 8, f"应 8 个群: {len(groups)}"
    assert groups["wrU1"].name == "单测群一" and groups["wrU1"].member_count == 4
    assert groups["wrU2"].owner == UNIT_WHITELIST[149]
    members = db.execute(select(WeComGroupMember).where(WeComGroupMember.chat_id == "wrU1")).scalars().all()
    assert len(members) == 4
    # 群主本地成员 id 解析（占位行机制：w0 未入库 → 自动建占位）
    assert groups["wrU1"].owner_member_id is not None
    # 81017 规避核心断言：150 群主 → 分批调用，每次 owner_filter ≤100 且必传
    assert client.list_calls, "应发起 groupchat/list 调用"
    assert all(len(c[0]) <= 100 for c in client.list_calls), \
        f"owner_filter 单次 ≤100 被违反: {[len(c[0]) for c in client.list_calls]}"
    assert all(len(c[0]) > 0 for c in client.list_calls), "owner_filter 必须显式传入"
    assert {len(c[0]) for c in client.list_calls} == {100, 50}, \
        f"150 群主应分 2 批（100+50）: {[len(c[0]) for c in client.list_calls]}"
    # 多页翻页：批 1 含 7 群 / 页 3 → 3 次 list 调用（首页空 cursor，随后 3/6）
    batch1_calls = [c for c in client.list_calls if len(c[0]) == 100]
    assert len(batch1_calls) == 3, f"批 1 应翻 3 页: {len(batch1_calls)}"
    assert [c[1] for c in batch1_calls] == ["", "3", "6"]
    # 任务统计：8 群 + 13 成员 = 21 对象
    assert task.success == 21 and task.fail == 0, f"统计异常: {task.success}/{task.fail}"

    # 外部成员 unionid：列级加密 + 盲索引（库内无明文）
    wm_x1 = db.execute(
        select(WeComGroupMember).where(
            WeComGroupMember.chat_id == "wrU1", WeComGroupMember.member_userid == "wmUX1"
        )
    ).scalar_one()
    assert wm_x1.member_type == 2
    assert wm_x1.unionid_enc and UNIT_UNIONIDS[0] not in wm_x1.unionid_enc, "unionid 明文不得落库"
    assert wm_x1.unionid_blind == blind_index(UNIT_UNIONIDS[0]), "盲索引应可确定性复算"
    wm_w0 = db.execute(
        select(WeComGroupMember).where(
            WeComGroupMember.chat_id == "wrU1", WeComGroupMember.member_userid == UNIT_WHITELIST[0]
        )
    ).scalar_one()
    assert wm_w0.member_type == 1 and wm_w0.unionid_enc is None and wm_w0.unionid_blind is None, \
        "内部成员不应有 unionid"

    # ---- 幂等重跑：全 skip，无 delete/update ----
    task2 = _new_group_task(db)
    status2 = run_async(run_groups_sync(db, client, task2.id))
    db.expire_all()
    assert status2 == "success"
    logs2 = db.execute(
        select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task2.id)
    ).scalars().all()
    assert logs2 and {l.action for l in logs2} == {"skip"}, \
        f"重跑应全 skip: { {l.action for l in logs2} }"
    groups2 = {g.chat_id: g for g in db.execute(select(WeComGroupChat)).scalars()}
    assert len(groups2) == 8 and all(g.status == 1 for g in groups2.values())

    # ---- 成员退群：wrU1 移除 wmUX2 → 软失效 + member_count 更新 ----
    client.groups["wrU1"]["member_list"] = [
        m for m in client.groups["wrU1"]["member_list"] if m["userid"] != "wmUX2"
    ]
    task3 = _new_group_task(db)
    run_async(run_groups_sync(db, client, task3.id))
    db.expire_all()
    wm_x2 = db.execute(
        select(WeComGroupMember).where(
            WeComGroupMember.chat_id == "wrU1", WeComGroupMember.member_userid == "wmUX2"
        )
    ).scalar_one()
    assert wm_x2.status == 0, "退群成员应软失效"
    g1 = db.execute(select(WeComGroupChat).where(WeComGroupChat.chat_id == "wrU1")).scalar_one()
    assert g1.member_count == 3, f"member_count 应同步刷新: {g1.member_count}"

    # ---- 解散快照：删除 wrU5（owner w4 仍在白名单）→ 群软失效 ----
    del client.groups["wrU5"]
    task4 = _new_group_task(db)
    run_async(run_groups_sync(db, client, task4.id))
    db.expire_all()
    g5 = db.execute(select(WeComGroupChat).where(WeComGroupChat.chat_id == "wrU5")).scalar_one()
    assert g5.status == 0, "企微侧解散的群应软失效"
    logs4 = db.execute(
        select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task4.id)
    ).scalars().all()
    assert any(l.action == "delete" and l.object_key == "wrU5" for l in logs4), "解散应记 delete 日志"

    # ---- 单批失败 partial：批 2（含 w149）list 失败（81017）+ 同时移除 wrU2 → 不得误判解散 ----
    del client.groups["wrU2"]
    client.fail_owners = {UNIT_WHITELIST[149]}  # 批 2 整批失败（按群主注入，鲁棒于调用序号）
    task5 = _new_group_task(db)
    status5 = run_async(run_groups_sync(db, client, task5.id))
    db.expire_all()
    task5 = db.get(WeComSyncTask, task5.id)
    assert status5 == "partial", f"单批失败应 partial: {status5}"
    assert (task5.fail or 0) >= 1
    g2 = db.execute(select(WeComGroupChat).where(WeComGroupChat.chat_id == "wrU2")).scalar_one()
    assert g2.status == 1, "失败批次的群主名下存量群不得被误判解散"
    client.fail_owners = set()
    # 恢复失败批次后再同步：wrU2 此时才按快照口径软失效
    task5b = _new_group_task(db)
    run_async(run_groups_sync(db, client, task5b.id))
    db.expire_all()
    g2 = db.execute(select(WeComGroupChat).where(WeComGroupChat.chat_id == "wrU2")).scalar_one()
    assert g2.status == 0, "批次恢复后，企微侧已消失的群应按快照软失效"

    # ---- 单群 get 失败：记失败日志、不软失效、不影响其余群 ----
    client.fail_get_chats = {"wrU3"}
    task6 = _new_group_task(db)
    status6 = run_async(run_groups_sync(db, client, task6.id))
    db.expire_all()
    assert status6 == "partial"
    g3 = db.execute(select(WeComGroupChat).where(WeComGroupChat.chat_id == "wrU3")).scalar_one()
    assert g3.status == 1, "get 失败的群不得被误判解散"
    logs6 = db.execute(
        select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task6.id, WeComSyncLog.status == 0)
    ).scalars().all()
    assert any(l.object_key == "wrU3" and l.error_code == "60111" for l in logs6)
    client.fail_get_chats = set()

    # ---- 白名单拉取失败 → 任务 failed ----
    task7 = _new_group_task(db)
    status7 = run_async(run_groups_sync(db, FakeGroupClient(UNIT_WHITELIST, UNIT_GROUPS, fail_whitelist=True), task7.id))
    db.expire_all()
    assert status7 == "failed"
    logs7 = db.execute(
        select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task7.id)
    ).scalars().all()
    assert logs7 and logs7[0].error_code == "40029"

    # ---- 空白名单 → success（非失败）----
    task8 = _new_group_task(db)
    status8 = run_async(run_groups_sync(db, FakeGroupClient([], UNIT_GROUPS), task8.id))
    db.expire_all()
    t8 = db.get(WeComSyncTask, task8.id)
    assert status8 == "success" and "白名单" in (t8.remark or "")


# ===========================================================================
# mock 企微 HTTP 服务（E2E：gettoken + get_follow_user_list + groupchat/list/get）
# ===========================================================================
class MockWeCom:
    """本地 mock 企微服务：可编程群库 + 81017 模拟 + 调用记录 + 失败注入。

    81017 模拟：groupchat/list 未携带 owner_filter（或空）时直接返回
    errcode=81017——与真实企微「可见范围 >1000 时不指定 owner_filter」行为一致，
    从而验证同步引擎全链路必然按 ≤100 群主分批。
    """

    def __init__(self, whitelist, groups, page_size=2):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.lock = threading.Lock()
        self.whitelist = list(whitelist)
        self.groups = {g["chat_id"]: json.loads(json.dumps(g)) for g in groups.values()}
        self.page_size = page_size
        self.list_calls = []          # [(owner_tuple, cursor)]
        self.get_calls = []           # [chat_id]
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
                    self._send({"errcode": 0, "errmsg": "ok", "access_token": MOCK_TOKEN})
                elif parsed.path == "/cgi-bin/externalcontact/get_follow_user_list":
                    with server.lock:
                        users = [{"userid": u} for u in server.whitelist]
                    self._send({"errcode": 0, "errmsg": "ok", "follow_user": users})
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
                if path == "/cgi-bin/externalcontact/groupchat/list":
                    owner_filter = (body.get("owner_filter") or {}).get("userid_list") or []
                    if not owner_filter:
                        # 81017 模拟：不指定 owner_filter 且可见范围 >1000 时企微报此错
                        self._send({"errcode": 81017,
                                    "errmsg": "visible to user beyond 1000, must use owner_filter"})
                        return
                    with server.lock:
                        server.list_calls.append((tuple(owner_filter), str(body.get("cursor") or "")))
                        owners = set(owner_filter)
                        matched = sorted(
                            (g for g in server.groups.values() if g["owner"] in owners),
                            key=lambda g: g["chat_id"],
                        )
                        offset = int(body.get("cursor") or 0)
                        page_items = matched[offset:offset + server.page_size]
                        nxt = offset + server.page_size
                        self._send({
                            "errcode": 0, "errmsg": "ok",
                            "group_chat_list": [{"chat_id": g["chat_id"], "status": 0} for g in page_items],
                            "next_cursor": str(nxt) if nxt < len(matched) else "",
                        })
                elif path == "/cgi-bin/externalcontact/groupchat/get":
                    chat_id = str(body.get("chat_id") or "")
                    with server.lock:
                        server.get_calls.append(chat_id)
                        g = server.groups.get(chat_id)
                    if g is None:
                        self._send({"errcode": 60111, "errmsg": "chatid not found"})
                        return
                    self._send({"errcode": 0, "errmsg": "ok", "group_chat": g})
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

    def remove_member(self, chat_id: str, member_userid: str):
        with self.lock:
            g = self.groups.get(chat_id)
            if g:
                g["member_list"] = [m for m in g["member_list"] if m["userid"] != member_userid]

    def dissolve_group(self, chat_id: str):
        with self.lock:
            self.groups.pop(chat_id, None)

    def batch_sizes(self):
        with self.lock:
            return [len(c[0]) for c in self.list_calls]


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
    log_path = LOG_DIR / "w6_groups_server.log"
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
    """直插组织 + 外部客户数据（群成员名称解析用，不触外网）。"""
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
    for euid, name in SEED_CUSTOMERS:
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,type,gender,unionid_enc,unionid_blind,"
            "corp_name,corp_full_name,add_way,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,NULL,NULL,NULL,NULL,NULL,1,1,?,'admin',?,'admin',?,0)",
            (euid, name, now, now, now))


def seed_stress_groups():
    """压测数据：1 万群（群主分布于 zhangsan 5000 / lisi 3000 / wangwu 2000）+ 5 万成员。"""
    now = "2026-11-25 12:00:00"
    created = "2026-10-01 10:00:00"
    from tests._qa_db_hook import qa_executemany
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("mysql"):
        db_url = f"sqlite:///{TEST_DB.as_posix()}"
    rows = []
    mrows = []
    owners = [("zhangsan", 1, 5000), ("lisi", 2, 3000), ("wangwu", 3, 2000)]
    seq = 0
    for owner, mid, n in owners:
        for _ in range(n):
            seq += 1
            cid = f"wrS6{seq:06d}"
            rows.append((cid, f"压测群{seq}", owner, mid, 5, None, created, 1, now,
                         "admin", now, "admin", now, 0))
            for k in range(5):
                mrows.append((cid, f"wmS6{seq:06d}_{k}", 2, None, None, created, 1, now,
                              "admin", now, "admin", now, 0))
    qa_executemany(
        "INSERT INTO wecom_group_chat (chat_id,name,owner,owner_member_id,member_count,notice,"
        "create_time,status,sync_time,creator,create_time_audit,updater,update_time,deleted)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows, db_url=db_url)
    qa_executemany(
        "INSERT INTO wecom_group_member (chat_id,member_userid,member_type,unionid_enc,unionid_blind,"
        "join_time,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", mrows, db_url=db_url)
    return len(rows), len(mrows)


def _wait_task(base: str, task_id: int, token: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = call("GET", f"{SYNC_BASE}/tasks/{task_id}", base, token=token)
        if r.status_code == 200:
            data = r.json()
            if data["status"] != "running":
                return data
        time.sleep(0.2)
    raise AssertionError(f"任务 #{task_id} 等待超时")


def _timed_get(path: str, base: str, token: str, rounds: int = 3):
    worst = 0.0
    r = None
    for _ in range(rounds):
        t0 = time.perf_counter()
        r = call("GET", path, base, token=token)
        worst = max(worst, time.perf_counter() - t0)
    return worst, r


def run_e2e(base: str, mock: MockWeCom):
    admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]

    # ---------------- 数据准备 ----------------
    seed_org_and_customers()

    # ---------------- 创建测试账号 ----------------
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
        assert r.status_code == 200, f"创建 {username} 失败: {r.status_code} {r.text[:150]}"
    toks = {}
    for username, password, _ in accounts:
        r = login(base, username, password)
        assert r.status_code == 200, f"{username} 登录失败: {r.text[:120]}"
        toks[username] = r.json()["token"]

    # ---------------- E2E-6 触发权限（先测：无 sync:trigger → 403） ----------------
    r = call("POST", f"{SYNC_BASE}/groups", base, token=toks["self1"], json={})
    assert r.status_code == 403, "无 sync:trigger 触发群同步应 403"

    # ---------------- 保存配置（指向 mock 企微）+ E2E-1 首次同步 ----------------
    r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token, json={
        "corp_id": CORP_ID, "contact_secret": SECRET_CONTACT,
        "app_secret": SECRET_APP, "agent_id": "1000002",
    })
    assert r.status_code == 200, f"配置保存失败: {r.text[:120]}"
    r = call("POST", f"{SYNC_BASE}/groups", base, token=admin_token, json={})
    assert r.status_code == 200 and r.json()["task_type"] == "groups", f"触发失败: {r.text[:150]}"
    detail = _wait_task(base, r.json()["task_id"], admin_token)
    assert detail["status"] == "success", f"群同步应 success: {detail.get('remark')}"
    # 3 群 + 8 成员 = 11 对象
    assert detail["success"] == 11 and detail["fail"] == 0, f"统计异常: {detail}"
    # 81017 规避（E2E 侧）：mock 对无 owner_filter 报 81017，同步全程未触发
    r = call("GET", f"{GROUP_BASE}?page=1&page_size=20", base, token=admin_token)
    assert r.json()["total"] == 3, f"群列表应 3 条: {r.json()['total']}"
    assert all(sz <= 100 for sz in mock.batch_sizes()), \
        f"E2E owner_filter 分批 ≤100 被违反: {mock.batch_sizes()}"
    assert all(sz > 0 for sz in mock.batch_sizes()), "E2E owner_filter 必须显式传入"
    # 群主名解析
    items = {g["chat_id"]: g for g in r.json()["items"]}
    assert items["wrG6G1"]["owner_name"] == "张三" and items["wrG6G1"]["owner"] == "zhangsan"
    assert items["wrG6G1"]["member_count"] == 4

    # 幂等重跑：全 skip（11 个对象）
    r = call("POST", f"{SYNC_BASE}/groups", base, token=admin_token, json={})
    detail = _wait_task(base, r.json()["task_id"], admin_token)
    assert detail["status"] == "success" and detail["success"] == 11 and detail["fail"] == 0, \
        f"重跑应全 skip: {detail}"

    # ---------------- E2E-3 群详情（首次） ----------------
    r = call("GET", f"{GROUP_BASE}/wrG6G1", base, token=admin_token)
    assert r.status_code == 200, f"群详情失败: {r.text[:150]}"
    d = r.json()
    assert d["name"] == "宝悦VIP客户群" and d["owner_name"] == "张三"
    assert d["notice"] == "到店试驾请提前群内预约"
    assert len(d["members"]) == 4
    by_id = {m["member_userid"]: m for m in d["members"]}
    assert by_id["zhangsan"]["member_type"] == 1 and by_id["zhangsan"]["member_name"] == "张三"
    assert by_id["wmW6E1aaaa"]["member_type"] == 2
    assert by_id["wmW6E1aaaa"]["member_name"] == "客户陈一", "外部成员名应回查客户主表"
    # unionid 脱敏：响应不含明文
    assert by_id["wmW6E1aaaa"]["unionid_masked"] == "un****1111", by_id["wmW6E1aaaa"]
    assert by_id["zhangsan"]["unionid_masked"] is None
    for uid in UNIONID_PLAINTEXTS:
        assert uid not in r.text, f"群详情响应泄漏 unionid 明文: {uid}"

    # 库内校验：unionid 列级加密 + 盲索引（外部），内部成员无
    from app.crypto import blind_index as _blind
    from tests._qa_db_hook import qa_query
    enc, blnd = qa_query(
        "SELECT unionid_enc, unionid_blind FROM wecom_group_member WHERE chat_id='wrG6G1' AND member_userid='wmW6E1aaaa'"
    )[0]
    enc_int, blnd_int = qa_query(
        "SELECT unionid_enc, unionid_blind FROM wecom_group_member WHERE chat_id='wrG6G1' AND member_userid='zhangsan'"
    )[0]
    assert enc and UNIONID_PLAINTEXTS[0] not in enc, "unionid 明文不得落库"
    assert blnd == _blind(UNIONID_PLAINTEXTS[0]), "盲索引应可确定性复算"
    assert enc_int is None and blnd_int is None, "内部成员不应有 unionid"

    # ---------------- E2E-1b 成员退群快照 ----------------
    mock.remove_member("wrG6G1", "wmW6E2bbbb")
    r = call("POST", f"{SYNC_BASE}/groups", base, token=admin_token, json={})
    detail = _wait_task(base, r.json()["task_id"], admin_token)
    assert detail["status"] == "success", detail.get("remark")
    r = call("GET", f"{GROUP_BASE}/wrG6G1", base, token=admin_token)
    d = r.json()
    assert d["member_count"] == 3, f"member_count 应刷新: {d['member_count']}"
    wm_e2 = [m for m in d["members"] if m["member_userid"] == "wmW6E2bbbb"][0]
    assert wm_e2["status"] == 0, "退群成员应软失效"
    # 同一外部成员在其它群不受影响
    r = call("GET", f"{GROUP_BASE}/wrG6G2", base, token=admin_token)
    wm_e2_g2 = [m for m in r.json()["members"] if m["member_userid"] == "wmW6E2bbbb"][0]
    assert wm_e2_g2["status"] == 1, "其它群的同名成员不应被误软失效"

    # ---------------- E2E-1c 解散快照 ----------------
    mock.dissolve_group("wrG6G2")
    r = call("POST", f"{SYNC_BASE}/groups", base, token=admin_token, json={})
    detail = _wait_task(base, r.json()["task_id"], admin_token)
    assert detail["status"] == "success", detail.get("remark")
    r = call("GET", f"{GROUP_BASE}?status=0&keyword=试驾", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["chat_id"] == "wrG6G2", \
        f"解散群应可按 status=0 检索: {r.json()}"

    # ---------------- E2E-2 列表筛选 ----------------
    # keyword（默认 status=1：g1 + g3 中带「宝悦」的只有 g1）
    r = call("GET", f"{GROUP_BASE}?keyword=宝悦", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["chat_id"] == "wrG6G1", r.json()
    # owner_userid
    r = call("GET", f"{GROUP_BASE}?owner_userid=wangwu", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["chat_id"] == "wrG6G3"
    # member_count 区间
    r = call("GET", f"{GROUP_BASE}?member_count_min=3", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["chat_id"] == "wrG6G1", r.json()
    r = call("GET", f"{GROUP_BASE}?member_count_max=2", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["chat_id"] == "wrG6G3", r.json()
    r = call("GET", f"{GROUP_BASE}?member_count_min=3&member_count_max=3", base, token=admin_token)
    assert r.json()["total"] == 1, "区间交集应命中 g1"
    # create_time 范围（g1=11-01 / g2=11-05 / g3=11-10；默认 status=1 → g1+g3）
    r = call("GET", f"{GROUP_BASE}?create_time_start=2026-11-08&create_time_end=2026-11-12",
             base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["chat_id"] == "wrG6G3", r.json()
    # 排序：create_time desc（g3 → g1）
    r = call("GET", f"{GROUP_BASE}", base, token=admin_token)
    ids = [g["chat_id"] for g in r.json()["items"]]
    assert ids == ["wrG6G3", "wrG6G1"], f"应按建群时间倒序: {ids}"

    # ---------------- E2E-4 行级矩阵 ----------------
    # self1（zhangsan，SELF）：仅群主=张三的 g1
    r = call("GET", f"{GROUP_BASE}", base, token=toks["self1"])
    assert r.json()["total"] == 1 and r.json()["items"][0]["chat_id"] == "wrG6G1", r.json()
    # sub1（ops_manager，dept 10 宝悦子树：zhangsan+lisi）：g1 + g2（解散）
    r = call("GET", f"{GROUP_BASE}?status=0", base, token=toks["sub1"])
    assert r.json()["total"] == 1 and r.json()["items"][0]["chat_id"] == "wrG6G2", r.json()
    # leader1（store_leader，DEPT=本部门 10 本身：仅 zhangsan；不含子部门 101 的 lisi）
    r = call("GET", f"{GROUP_BASE}", base, token=toks["leader1"])
    assert r.json()["total"] == 1 and r.json()["items"][0]["chat_id"] == "wrG6G1", \
        "DEPT 档应仅见本部门（非子树）群主的群"
    r = call("GET", f"{GROUP_BASE}?status=0", base, token=toks["leader1"])
    assert r.json()["total"] == 0, "DEPT 档（仅 zhangsan）不应见子部门 lisi 的解散群"
    # sub1 可见 g2 详情（解散但群主在域内）
    r = call("GET", f"{GROUP_BASE}/wrG6G2", base, token=toks["sub1"])
    assert r.status_code == 200 and r.json()["status"] == 0, "域内解散群详情应可见"
    # wmem1（wecom_member，wangwu SELF）：仅 g3 —— 六角色均有 group:read
    r = call("GET", f"{GROUP_BASE}", base, token=toks["wmem1"])
    assert r.status_code == 200 and r.json()["total"] == 1 and \
        r.json()["items"][0]["chat_id"] == "wrG6G3", "wecom_member 应可见本人为群主的群"
    # viewer1（viewer，lisi SELF）：lisi 的 g2（解散）
    r = call("GET", f"{GROUP_BASE}?status=0", base, token=toks["viewer1"])
    assert r.json()["total"] == 1 and r.json()["items"][0]["chat_id"] == "wrG6G2"
    # admin：status=1 → 2
    r = call("GET", f"{GROUP_BASE}", base, token=admin_token)
    assert r.json()["total"] == 2

    # ---------------- E2E-3b 404 防探测（不可见与不存在逐字节一致） ----------------
    r_invisible = call("GET", f"{GROUP_BASE}/wrG6G3", base, token=toks["self1"])
    r_nonexist = call("GET", f"{GROUP_BASE}/wrNOPE0001", base, token=toks["self1"])
    assert r_invisible.status_code == 404 and r_nonexist.status_code == 404
    assert r_invisible.json() == r_nonexist.json(), "不可见与不存在响应应逐字节一致"
    assert r_invisible.text == r_nonexist.text
    # 越权筛选参数自然空集（self1 用 owner=wangwu 筛选 → 0 条）
    r = call("GET", f"{GROUP_BASE}?owner_userid=wangwu", base, token=toks["self1"])
    assert r.json()["total"] == 0, "越权筛选参数应得空集"

    # ---------------- E2E-5 万级压测（1 万群 + 5 万成员，三档 + admin ≤2s） ----------------
    n_groups, n_members = seed_stress_groups()
    assert n_groups == 10000 and n_members == 50000
    stress_cases = [
        ("admin（ALL 全量）", admin_token),
        ("self1（SELF zhangsan 5000 群）", toks["self1"]),
        ("sub1（SUB 宝悦子树 8000 群）", toks["sub1"]),
        ("leader1（DEPT 宝悦本部门 5000 群）", toks["leader1"]),
        ("wmem1（SELF wangwu 2000 群）", toks["wmem1"]),
    ]
    perf = {}
    path = f"{GROUP_BASE}?page=1&page_size=20"
    for label, token in stress_cases:
        worst, r = _timed_get(path, base, token, rounds=3)
        assert r.status_code == 200, f"{label} 压测请求失败: {r.text[:150]}"
        perf[label] = (worst, r.json()["total"])
        assert worst <= 2.0, f"{label} 行级列表压测超时: {worst:.3f}s > 2s"
    # 各档可见数量正确（SELF=群主数；SUB=宝悦子树 zhangsan+lisi；DEPT=本部门 zhangsan；admin 全量）
    assert perf["admin（ALL 全量）"][1] == 10002, perf  # 10000 压测 + g1 + g3
    assert perf["self1（SELF zhangsan 5000 群）"][1] == 5001
    assert perf["sub1（SUB 宝悦子树 8000 群）"][1] == 8001
    assert perf["leader1（DEPT 宝悦本部门 5000 群）"][1] == 5001
    assert perf["wmem1（SELF wangwu 2000 群）"][1] == 2001
    # 带筛选的行级档二次验证
    worst, r = _timed_get(f"{GROUP_BASE}?keyword=压测群999", base, toks["self1"], rounds=3)
    assert worst <= 2.0, f"SELF 筛选压测超时: {worst:.3f}s"
    # 压测后详情仍正确（含成员列表）
    r = call("GET", f"{GROUP_BASE}/wrS6000001", base, token=toks["self1"])
    assert r.status_code == 200 and len(r.json()["members"]) == 5

    return {"perf": {k: (round(v[0], 3), v[1]) for k, v in perf.items()},
            "list_calls": len(mock.list_calls), "get_calls": len(mock.get_calls)}


def run_frontend_checks(base: str):
    r = call("GET", "/static/index.html", base)
    assert r.status_code == 200
    html = r.text
    for key in ('id="page-groups"', 'id="tb-group"', 'id="group-kw"', 'id="group-owner"',
                'id="group-status"', 'id="group-mc-min"', 'id="group-mc-max"',
                'id="group-date-start"', 'id="group-date-end"', 'id="m-groupdetail"',
                'id="group-detail-body"', 'id="btn-group-sync"', 'id="btn-group-search"',
                'data-page="groups"', '<option value="groups">客户群</option>'):
        assert key in html, f"管理壳缺少客户群元素: {key}"
    js = call("GET", "/static/js/admin.js", base).text
    for key in ('GROUP_API = "/api/v1/wecom/groups"', 'wecom:group:read',
                "loadGroups", "loadGroupFilterOptions", "openGroupDetail", "renderGroupDetail",
                "m-groupdetail", '"/groups"', "MEMBER_TYPE_LABEL", "member_count_min"):
        assert key in js, f"admin.js 缺少客户群逻辑: {key}"


def run_sec_checks(log_path: Path):
    log = log_path.read_text(encoding="utf-8")
    for secret in ALL_PLAINTEXTS:
        assert secret not in log, f"服务日志泄漏 secret 明文: {secret}"
    assert MOCK_TOKEN not in log, "服务日志泄漏 access_token"
    for text in resp_bodies:
        for secret in ALL_PLAINTEXTS:
            assert secret not in text, f"API 响应泄漏 secret 明文: {secret}"
        for uid in UNIONID_PLAINTEXTS:
            assert uid not in text, f"API 响应泄漏 unionid 明文: {uid}"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    print("QA（W6 客户群同步 + 群列表/详情）开始")
    if TEST_DB.exists():
        TEST_DB.unlink()

    # 确保父进程 DATABASE_URL 已设置（供抽象层直查断言；MySQL 模式下 hook 已注入）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    print("\n== UNIT-A 防腐层 GroupChatClient ==")
    try:
        unit_groupchat_client()
        record("PASS", "群防腐层：list/get 请求体与约束/81017 透传/分批前置强制/重放")
    except AssertionError as exc:
        record("FAIL", "群防腐层：list/get 请求体与约束/81017 透传/分批前置强制/重放", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "群防腐层：list/get 请求体与约束/81017 透传/分批前置强制/重放",
               f"非预期异常 {type(exc).__name__}: {exc}")

    print("\n== UNIT-B 群同步引擎（mock 客户端）==")
    try:
        unit_groups_sync()
        record("PASS", "群同步：150 群主分 2 批/翻页/unionid 加密/成员增减/解散/幂等/partial")
    except AssertionError as exc:
        record("FAIL", "群同步：150 群主分 2 批/翻页/unionid 加密/成员增减/解散/幂等/partial", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "群同步：150 群主分 2 批/翻页/unionid 加密/成员增减/解散/幂等/partial",
               f"非预期异常 {type(exc).__name__}: {exc}")

    # E2E：mock 企微 + 独立库服务子进程
    mock = MockWeCom(
        whitelist=["zhangsan", "lisi", "wangwu"],
        groups=MOCK_GROUPS,
        page_size=2,  # 3 群 → 强制多页翻页
    ).start()
    proc, base, log_path = None, None, None
    extra = {}
    try:
        proc, base, log_path = start_server(mock.base)
        print(f"\n== E2E 客户群（服务 {base}，mock 企微 {mock.base}，独立测试库）==")
        try:
            extra = run_e2e(base, mock)
            record("PASS", "E2E 全组：同步/筛选/详情/行级矩阵/404 防探测/万级压测/触发权限")
        except AssertionError as exc:
            record("FAIL", "E2E 全组：同步/筛选/详情/行级矩阵/404 防探测/万级压测/触发权限", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "E2E 全组：同步/筛选/详情/行级矩阵/404 防探测/万级压测/触发权限",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== FE 前端（客户群管理/群详情）==")
        try:
            run_frontend_checks(base)
            record("PASS", "群列表页/群详情弹窗/筛选器/同步按钮/权限点菜单显隐")
        except AssertionError as exc:
            record("FAIL", "群列表页/群详情弹窗/筛选器/同步按钮/权限点菜单显隐", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "群列表页/群详情弹窗/筛选器/同步按钮/权限点菜单显隐",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== SEC 安全验证 ==")
        try:
            run_sec_checks(log_path)
            record("PASS", "响应/日志无 secret、token、unionid 明文")
        except AssertionError as exc:
            record("FAIL", "响应/日志无 secret、token、unionid 明文", str(exc))
    finally:
        if proc is not None:
            stop_server(proc)
        mock.stop()

    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    lines = ["", "=" * 72, f"QA（W6）测试报告 | 通过 {n_pass} | 失败 {n_fail}", "=" * 72]
    for s, name, msg in results:
        lines.append(f"[{s:4}] {name}" + (f"  —— {msg}" if msg else ""))
    if extra.get("perf"):
        lines.append("")
        lines.append("行级压测数据（万级 1 万群 + 5 万成员，3 连发取最慢）：")
        for label, (worst, total) in extra["perf"].items():
            lines.append(f"  {label}: {worst:.3f}s（可见 {total} 条）")
    report = "\n".join(lines)
    print(report)
    REPORT_FILE.write_text(report + "\n", encoding="utf-8")
    print(f"\n报告: {REPORT_FILE}")

    if n_fail == 0 and TEST_DB.exists():
        TEST_DB.unlink()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
