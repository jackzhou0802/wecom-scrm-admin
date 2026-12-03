# -*- coding: utf-8 -*-
"""QA 验证脚本：W8 数据统计与预警。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w8_stats.py

覆盖：
  UNIT-A 防腐层 StatisticsClient（mock httpx）：get_user_behavior_data 请求体
        （userid/start_time/end_time/partyid）与前置强制（≤100 成员、跨度 ≤30 天、
        end>start、秒级时间戳，超限不出站）/ behavior_data 归一 / contact scope
  UNIT-B 解析与纯函数：_int_field/_float_field、_mom 环比（含昨 0 今>0 → None）、
        _hit 阈值比较、_rule_window（day / n_days 滑动窗口终点=统计日）、
        _resolve_store_dept 部门树上溯（多部门取首门店、无门店 → None）
  UNIT-C 统计同步引擎（mock 客户端 + 内存库）：白名单分批（101 → 2 批 100+1）、
        六指标落库、门店归属冗余列、幂等重跑（upsert 覆盖）、批失败 partial、
        白名单失败 failed、空白名单 success
  UNIT-D 预警评估引擎（内存库）：day/n_days 窗口聚合、scope 限定、停用不评估、
        同周期去重（连续评估两次只一条）、跨周期不去重、规则快照
  E2E（本地 mock 企微 HTTP 服务 + 独立库 + 空闲端口）：
        E2E-1 触发同步（未配置 400 / 成功 / 409 防重 / 补拉历史 stat_date 幂等）
        E2E-2 五端点数值手工核算（overview/trend/store-loss/member-rank/loss-detail，
              含环比、下钻、关键字半连接、分页排序）
        E2E-3 行级矩阵（SELF/DEPT/SUB/ALL/viewer + wecom_member 403）
        E2E-4 预警全链路（规则 CRUD/422 校验/403 权限、同步 finally 钩子自动评估、
              同周期去重、跨周期新记录、n_days 滑动窗口、停用不评估、
              通知对象行级、未读数、标记处理/重置、快照可追溯）
  FE    统计看板/预警中心关键元素（MODULES/页面/趋势图/规则弹窗）
  SEC   服务日志无 secret/token 明文

数值验收口径：全部聚合值均按 seed 数据手工核算（见各断言旁注释），不许「看起来对」。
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
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

# 环境准备：导入 app 前注入（重试加速 + 测试 KEK；E2E 服务子进程同样注入）
KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w8_stats.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w8_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ["SCRM_SYNC_RETRY_BASE"] = "0.05"
os.environ["SCRM_SYNC_RETRY_MAX"] = "2"

import httpx  # noqa: E402

results = []
resp_bodies = []

ADMIN_PASSWORD = "W8AdminPass_Qa123"
SECRET_CONTACT = "QAW8ContactSecret_3kN7mZ9"
SECRET_APP = "QAW8AppSecret_R8pW5X2"
ALL_PLAINTEXTS = [SECRET_CONTACT, SECRET_APP]
MOCK_TOKEN = "mock-w8-token"

PWD_SELF1 = "W8SelfOne_456"
PWD_SUB1 = "W8SubOne_012"
PWD_LEADER1 = "W8LeaderOne_678"
PWD_VIEWER1 = "W8ViewerOne_789"
PWD_WMEM1 = "W8WmemOne_345"

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
SYNC_BASE = "/api/v1/wecom/sync"
STAT_BASE = "/api/v1/wecom/stats"
RULES_BASE = "/api/v1/wecom/alert-rules"
ALERTS_BASE = "/api/v1/wecom/alerts"
CONFIG_BASE = "/api/v1/wecom/config"

CORP_ID = "wwW8CorpId000008"

TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)

# ---------------------------------------------------------------------------
# 组织数据：部门 local id 1..5（1 总部非门店 / 2 成都宝悦门店 / 3 宝悦销售组 /
# 4 成都宝创门店 / 5 宝创销售组）；成员 zhangsan/lisi 归宝悦、wangwu 归宝创、
# zhaoliu 归总部（无门店）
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
    ("wmW8E1aaaa", "客户陈一"),
    ("wmW8E2bbbb", "客户孙二"),
    ("wmW8E3cccc", "客户王三"),
    ("wmW8E4dddd", "客户周四"),
]
# 有效跟进（客户总数口径）：zhangsan→E1/E2；lisi→E2/E3
SEED_FOLLOWS = [
    ("zhangsan", 1, "wmW8E1aaaa", 1, "2026-11-20 09:00:00"),
    ("zhangsan", 1, "wmW8E2bbbb", 1, "2026-11-20 09:10:00"),
    ("lisi", 2, "wmW8E2bbbb", 1, "2026-11-20 09:20:00"),
    ("lisi", 2, "wmW8E3cccc", 1, "2026-11-20 09:30:00"),
]
# 快照解除行（流失明细口径）：zhangsan→E3 今日解除；wangwu→E4 昨日解除
# 元组：(member, member_local, euid, add_time, 解除发现时间 sync_time)
SEED_LOSS_FOLLOWS = [
    ("zhangsan", 1, "wmW8E3cccc", "2026-11-20 10:00:00", (TODAY, "09:00:00")),
    ("wangwu", 3, "wmW8E4dddd", "2026-11-19 14:00:00", (YESTERDAY, "14:00:00")),
]

# ---------------------------------------------------------------------------
# mock 企微行为数据（数值手工核算基准）：
# 今日：zhangsan 5/2、lisi 3/1、wangwu 4/6、zhaoliu 1/0（new/neg）
#   → 今日合计 new 13 / loss 9；宝悦(2) new 8 loss 3；宝创(4) new 4 loss 6
# 昨日：zhangsan 4/1、lisi 0/0、wangwu 2/6、zhaoliu 2/0
#   → 昨日合计 new 8 / loss 7；宝悦(2) loss 1；宝创(4) loss 6
#   → 环比：new (13-8)/8=62.5%、loss (9-7)/7=28.6%；累计 loss 16
#   → 门店：宝悦 total 4 mom (3-1)/1=200.0%；宝创 total 12 mom (6-6)/6=0.0%
#   → zhangsan 个人：new (5-4)/4=25.0%、loss (2-1)/1=100.0%、累计 3
#   → sub1（zhangsan+lisi）：new (8-4)/4=100.0%、loss (3-1)/1=200.0%、累计 4
# ---------------------------------------------------------------------------
BEHAVIOR_TODAY = [
    {"userid": "zhangsan", "new_contact_cnt": 5, "negative_feedback_cnt": 2,
     "chat_cnt": 100, "message_cnt": 300, "reply_percentage": 90.5, "avg_reply_time": 60},
    {"userid": "lisi", "new_contact_cnt": 3, "negative_feedback_cnt": 1,
     "chat_cnt": 80, "message_cnt": 240, "reply_percentage": 80.0, "avg_reply_time": 90},
    {"userid": "wangwu", "new_contact_cnt": 4, "negative_feedback_cnt": 6,
     "chat_cnt": 50, "message_cnt": 150, "reply_percentage": 60.0, "avg_reply_time": 120},
    {"userid": "zhaoliu", "new_contact_cnt": 1, "negative_feedback_cnt": 0,
     "chat_cnt": 10, "message_cnt": 30},
]
BEHAVIOR_YESTERDAY = [
    {"userid": "zhangsan", "new_contact_cnt": 4, "negative_feedback_cnt": 1},
    {"userid": "lisi", "new_contact_cnt": 0, "negative_feedback_cnt": 0},
    {"userid": "wangwu", "new_contact_cnt": 2, "negative_feedback_cnt": 6},
    {"userid": "zhaoliu", "new_contact_cnt": 2, "negative_feedback_cnt": 0},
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
# UNIT-A：StatisticsClient（mock httpx 响应）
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
        assert scope == "contact", f"统计接口必须用 contact scope: {scope}"
        from wecom_client.token import TokenResult
        return TokenResult(success=True, errcode=0, errmsg="ok", error_type="success",
                           elapsed_ms=0, access_token="FAKE_STAT_TOKEN")

    def invalidate(self, config_id, scope=None):
        self.invalidated.append((config_id, scope))


def _stat_client_with(stub):
    from wecom_client.statistics import StatisticsClient
    return StatisticsClient(1, "corp", "secret", http_client=stub, store=StubTokenStore())


def unit_statistics_client():
    from wecom_client.contacts import WeComApiError
    from wecom_client.statistics import (
        STAT_SPAN_LIMIT_SECONDS,
        STAT_USERID_LIMIT,
        USER_BEHAVIOR_PATH,
    )
    from wecom_client.token import WECOM_API_BASE

    # 正常请求：请求体（userid 列表 / 秒级时间戳 / partyid 可选）
    stub = StubHttpClient([StubResponse({"errcode": 0, "behavior_data": [
        {"userid": "u1", "new_contact_cnt": 3, "negative_feedback_cnt": 1,
         "chat_cnt": 10, "message_cnt": 20, "reply_percentage": 88.8, "avg_reply_time": 45},
    ]})])
    client = _stat_client_with(stub)
    resp = run_async(client.get_user_behavior_data(
        ["u1", "u2"], 1700000000, 1700086400, partyids=[2, 3]
    ))
    method, url, params, body = stub.requests[0]
    assert method == "POST" and url == f"{WECOM_API_BASE}{USER_BEHAVIOR_PATH}"
    assert "access_token" in params
    assert body["userid"] == ["u1", "u2"] and body["start_time"] == 1700000000
    assert body["end_time"] == 1700086400 and body["partyid"] == [2, 3], body
    assert resp["behavior_data"][0]["new_contact_cnt"] == 3

    # partyid 缺省：请求体无 partyid 键
    stub = StubHttpClient([StubResponse({"errcode": 0, "behavior_data": []})])
    client = _stat_client_with(stub)
    run_async(client.get_user_behavior_data(["u1"], 1700000000, 1700086400))
    assert "partyid" not in stub.requests[0][3]

    # 前置强制：>100 成员（不出站）
    stub = StubHttpClient([])
    client = _stat_client_with(stub)
    try:
        run_async(client.get_user_behavior_data([f"u{i}" for i in range(STAT_USERID_LIMIT + 1)],
                                                1700000000, 1700086400))
        raise AssertionError(">100 成员应抛错")
    except WeComApiError as exc:
        assert str(STAT_USERID_LIMIT) in exc.errmsg, exc.errmsg
    assert not stub.requests, "超限请求不应出站"

    # 前置强制：跨度 >30 天（不出站）
    stub = StubHttpClient([])
    client = _stat_client_with(stub)
    try:
        run_async(client.get_user_behavior_data(["u1"], 1700000000,
                                                1700000000 + STAT_SPAN_LIMIT_SECONDS + 1))
        raise AssertionError("跨度超限应抛错")
    except WeComApiError as exc:
        assert "30" in exc.errmsg, exc.errmsg
    assert not stub.requests

    # 前置强制：end ≤ start / 非法时间戳
    stub = StubHttpClient([])
    client = _stat_client_with(stub)
    try:
        run_async(client.get_user_behavior_data(["u1"], 1700086400, 1700000000))
        raise AssertionError("end<=start 应抛错")
    except WeComApiError:
        pass
    try:
        run_async(client.get_user_behavior_data(["u1"], "abc", 1700000000))
        raise AssertionError("非数字时间戳应抛错")
    except WeComApiError:
        pass
    assert not stub.requests

    # 前置强制：空 userid 列表
    try:
        run_async(client.get_user_behavior_data([], 1700000000, 1700086400))
        raise AssertionError("空列表应抛错")
    except WeComApiError:
        pass

    # behavior_data 归一：非列表 → 空列表
    stub = StubHttpClient([StubResponse({"errcode": 0, "behavior_data": "bad"})])
    client = _stat_client_with(stub)
    resp2 = run_async(client.get_user_behavior_data(["u1"], 1700000000, 1700086400))
    assert resp2["behavior_data"] == [], resp2


# ===========================================================================
# UNIT-B：解析与纯函数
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


def _seed_unit_org(db):
    """内存库组织 seed（本地部门 id 依插入顺序 = 1..5，同 E2E）。"""
    from app.models import WeComDepartment, WeComMember, WeComMemberDept

    dept_rows = []
    for wecom_id, name, parent, order, is_store in SEED_DEPTS:
        row = WeComDepartment(wecom_dept_id=wecom_id, name=name, parent_id=parent,
                              wecom_parent_id=wecom_id, order_no=order, is_store=is_store,
                              store_name=(name if is_store else None), status=1)
        db.add(row)
        dept_rows.append(row)
    db.flush()
    for userid, name, dept_list in SEED_MEMBERS:
        member = WeComMember(wecom_userid=userid, name=name, department_id=dept_list[0],
                             is_leader=0, status=1)
        db.add(member)
        db.flush()
        for dep in dept_list:
            db.add(WeComMemberDept(member_id=member.id, department_id=dept_rows[dep - 1].id))
    db.commit()
    return {r.wecom_dept_id: r.id for r in dept_rows}


def unit_pure_functions():
    from app.sync.stats import _float_field, _int_field

    assert _int_field({"v": 5}, "v") == 5
    assert _int_field({}, "v") == 0
    assert _int_field({"v": None}, "v") == 0
    assert _int_field({"v": "x"}, "v") == 0
    assert _float_field({"v": 88.836}, "v") == 88.84  # round 2
    assert _float_field({}, "v") is None
    assert _float_field({"v": "x"}, "v") is None

    from app.routers.stats import _mom
    assert _mom(13, 8) == 62.5          # (13-8)/8*100
    assert _mom(9, 7) == 28.6           # round((9-7)/7*100,1)
    assert _mom(5, 0) is None           # 昨 0 今>0 → None（新增口径）
    assert _mom(0, 0) == 0.0
    assert _mom(3, 1) == 200.0
    assert _mom(2, 4) == -50.0

    from app.alerts import _hit, _rule_window
    assert _hit(5, ">=", 6) and _hit(5, ">=", 5) and not _hit(5, ">=", 4)
    assert _hit(5, "<=", 4) and _hit(5, "<=", 5) and not _hit(5, "<=", 6)

    class _R:  # 规则窗口（轻量替身）
        def __init__(self, period, n):
            self.stat_period, self.stat_period_n = period, n

    d = date(2026, 11, 21)
    assert _rule_window(_R("day", None), d) == (d, d, "day")
    start, end, key = _rule_window(_R("n_days", 3), d)
    assert (start, end, key) == (date(2026, 11, 19), d, "n_days:3"), (start, end, key)
    # n_days=1 退化为单日（max(n,1) 保护）；n=0/None 视为 day（口径同 n 未提供）
    assert _rule_window(_R("n_days", 1), d) == (d, d, "n_days:1")
    assert _rule_window(_R("n_days", 0), d) == (d, d, "day")

    # 门店归属上溯：多部门取首门店 / 链上溯 / 无门店 None / 未知成员 None
    from app.sync.stats import _resolve_store_dept, _load_dept_index

    db = _unit_session()
    _seed_unit_org(db)
    idx = _load_dept_index(db)
    cache = {}
    # zhangsan（depts 2,3）：dept2 本身是门店 → 2
    assert _resolve_store_dept(db, "zhangsan", idx, cache) == 2
    # lisi（dept3 销售组）→ 上溯 parent 2（门店）→ 2
    assert _resolve_store_dept(db, "lisi", idx, cache) == 2
    # wangwu（dept5）→ 上溯 4（门店）→ 4
    assert _resolve_store_dept(db, "wangwu", idx, cache) == 4
    # zhaoliu（dept1 总部，链上无门店）→ None
    assert _resolve_store_dept(db, "zhaoliu", idx, cache) is None
    # 未知成员 → None；缓存命中（第二次不再查库）
    assert _resolve_store_dept(db, "nobody", idx, cache) is None
    assert cache["zhangsan"] == 2 and cache["nobody"] is None


# ===========================================================================
# UNIT-C：统计同步引擎（mock 客户端 + 内存库）
# ===========================================================================
class FakeStatClient:
    """mock 统计客户端：可编程白名单 + 按「窗口起点日期」返回行为数据 + 批失败注入。"""

    def __init__(self, members, behavior_by_date=None):
        self.members = list(members)            # [{"userid": ...}]
        self.behavior = dict(behavior_by_date or {})  # date -> [items]
        self.calls = []                          # [(userids_tuple, start_ts, end_ts)]
        self.fail_userids = set()                # 命中即抛错（按首成员注入批失败）
        self.follow_fail = False

    async def get_follow_user_list(self):
        if self.follow_fail:
            from wecom_client.contacts import WeComApiError
            raise WeComApiError(60020, "server busy", "unknown")
        return list(self.members)

    async def get_user_behavior_data(self, userids, start_time, end_time):
        from wecom_client.contacts import WeComApiError
        self.calls.append((tuple(userids), start_time, end_time))
        if userids and userids[0] in self.fail_userids:
            raise WeComApiError(60020, "server busy", "unknown")
        d = datetime.fromtimestamp(start_time).date()
        items = [x for x in self.behavior.get(d, []) if x.get("userid") in set(userids)]
        return {"behavior_data": items}


def _new_sync_task(db, task_type="stats"):
    from app.models import WeComSyncTask
    task = WeComSyncTask(task_type=task_type, trigger_type="manual", status="running",
                         total=0, success=0, fail=0, start_time=datetime.now(),
                         creator="t", updater="t")
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def unit_stats_sync_engine():
    from sqlalchemy import select

    from app.models import WeComStatDaily, WeComSyncLog
    from app.sync.stats import run_stats_sync

    db = _unit_session()
    _seed_unit_org(db)
    d = date(2026, 11, 20)

    members = [{"userid": f"u{i:03d}"} for i in range(101)]
    members[0] = {"userid": "zhangsan"}   # 便于门店断言
    client = FakeStatClient(
        members,
        {d: [{"userid": "zhangsan", "new_contact_cnt": 5, "negative_feedback_cnt": 2,
              "chat_cnt": 100, "message_cnt": 300, "reply_percentage": 90.5,
              "avg_reply_time": 60}]},
    )
    task = _new_sync_task(db)
    status = run_async(run_stats_sync(db, client, task.id, stat_date=d))
    db.expire_all()
    assert status == "success", status
    # 分批：101 成员 → 2 次出站（100 + 1）
    stat_calls = [c for c in client.calls if c[1] == int(datetime.combine(d, datetime.min.time()).timestamp())]
    assert len(stat_calls) == 2, f"101 成员应分 2 批: {len(stat_calls)}"
    assert len(stat_calls[0][0]) == 100 and len(stat_calls[1][0]) == 1
    # 窗口：统计日 0 点 → 次日 0 点
    assert stat_calls[0][2] - stat_calls[0][1] == 86400
    # 落库：六指标 + 门店归属冗余列（zhangsan → 部门 2）
    row = db.execute(select(WeComStatDaily).where(
        WeComStatDaily.stat_date == d, WeComStatDaily.member_userid == "zhangsan"
    )).scalar_one()
    assert (row.new_contact_cnt, row.negative_feedback_cnt) == (5, 2)
    assert (row.chat_cnt, row.message_cnt) == (100, 300)
    assert row.store_dept_id == 2 and row.reply_percentage == 90.5 and row.avg_reply_time == 60
    assert task.total == 1 and task.success == 1

    # 幂等重跑：同数据 → 行数不变、upsert skip；变更数据 → 覆盖
    task2 = _new_sync_task(db)
    run_async(run_stats_sync(db, client, task2.id, stat_date=d))
    assert db.execute(select(WeComStatDaily).where(WeComStatDaily.stat_date == d)).scalars().all().__len__() == 1
    client.behavior[d][0]["new_contact_cnt"] = 7
    task3 = _new_sync_task(db)
    run_async(run_stats_sync(db, client, task3.id, stat_date=d))
    db.expire_all()
    row = db.execute(select(WeComStatDaily).where(
        WeComStatDaily.stat_date == d, WeComStatDaily.member_userid == "zhangsan"
    )).scalar_one()
    assert row.new_contact_cnt == 7, "重跑应覆盖当日（幂等 upsert）"

    # 批失败：首批注入失败 → partial（其余批继续）
    client2 = FakeStatClient([{"userid": f"u{i:03d}"} for i in range(101)],
                             {d: []})
    client2.fail_userids = {"u000"}
    task4 = _new_sync_task(db)
    status = run_async(run_stats_sync(db, client2, task4.id, stat_date=d))
    db.expire_all()
    task4 = db.get(__import__("app.models", fromlist=["WeComSyncTask"]).WeComSyncTask, task4.id)
    assert status == "partial", status
    assert (task4.success or 0) == 0 and (task4.fail or 0) >= 1
    skip_logs = db.execute(select(WeComSyncLog).where(
        WeComSyncLog.sync_task_id == task4.id, WeComSyncLog.status == 0
    )).scalars().all()
    assert skip_logs and skip_logs[0].object_type == "stat_member"

    # 白名单失败 → 任务 failed
    client3 = FakeStatClient([{"userid": "zhangsan"}], {d: []})
    client3.follow_fail = True
    task5 = _new_sync_task(db)
    status = run_async(run_stats_sync(db, client3, task5.id, stat_date=d))
    db.expire_all()
    task5 = db.get(__import__("app.models", fromlist=["WeComSyncTask"]).WeComSyncTask, task5.id)
    assert status == "failed" and task5.status == "failed"

    # 空白名单 → success（备注说明）
    client4 = FakeStatClient([], {})
    task6 = _new_sync_task(db)
    status = run_async(run_stats_sync(db, client4, task6.id, stat_date=d))
    db.expire_all()
    assert status == "success"
    task6 = db.get(__import__("app.models", fromlist=["WeComSyncTask"]).WeComSyncTask, task6.id)
    assert "白名单为空" in (task6.remark or "")

    # 可空指标：企微缺 avg_reply_time/reply_percentage → NULL（不得记 0 污染窗口均值）
    d2 = d + timedelta(days=1)
    client5 = FakeStatClient([{"userid": "zhangsan"}],
                             {d2: [{"userid": "zhangsan", "new_contact_cnt": 1,
                                    "negative_feedback_cnt": 0}]})
    task7 = _new_sync_task(db)
    run_async(run_stats_sync(db, client5, task7.id, stat_date=d2))
    db.expire_all()
    row2 = db.execute(select(WeComStatDaily).where(
        WeComStatDaily.stat_date == d2, WeComStatDaily.member_userid == "zhangsan"
    )).scalar_one()
    assert row2.avg_reply_time is None and row2.reply_percentage is None, \
        "缺失的均值字段应 NULL（0 会污染 avg）"
    assert row2.new_contact_cnt == 1 and row2.chat_cnt == 0


# ===========================================================================
# UNIT-D：预警评估引擎（内存库）
# ===========================================================================
def unit_alert_engine():
    from sqlalchemy import select

    from app.alerts import evaluate_alerts
    from app.models import WeComAlertRecord, WeComAlertRule, WeComStatDaily

    db = _unit_session()
    d1, d2 = date(2026, 11, 20), date(2026, 11, 21)

    def _stat(day, userid, store, new, neg):
        db.add(WeComStatDaily(stat_date=day, member_userid=userid, store_dept_id=store,
                              new_contact_cnt=new, negative_feedback_cnt=neg,
                              chat_cnt=0, message_cnt=0, creator="t", updater="t"))

    # 宝悦(2) 门店 neg：d1=1、d2=3；宝创(4) neg：d1=6、d2=6；zhangsan new d2=5
    _stat(d1, "zhangsan", 2, 4, 1)
    _stat(d1, "lisi", 2, 0, 0)
    _stat(d1, "wangwu", 4, 2, 6)
    _stat(d2, "zhangsan", 2, 5, 2)
    _stat(d2, "lisi", 2, 3, 1)
    _stat(d2, "wangwu", 4, 4, 6)

    def _rule(**kw):
        row = WeComAlertRule(
            rule_name=kw["rule_name"], metric=kw.get("metric", "negative_feedback"),
            dimension=kw.get("dimension", "store"), threshold=kw.get("threshold", 5),
            compare=kw.get("compare", ">="), stat_period=kw.get("stat_period", "day"),
            stat_period_n=kw.get("stat_period_n"),
            scope=json.dumps(kw["scope"]) if kw.get("scope") is not None else None,
            notify_targets=json.dumps(kw.get("notify_targets", ["admin"])),
            status=kw.get("status", 1), creator="t", updater="t")
        db.add(row)
        db.commit()
        db.refresh(row)
        return row

    rule_day = _rule(rule_name="门店日流失", scope=["4"])           # 宝创日 neg≥5
    rule_member = _rule(rule_name="成员日新增", metric="new_contact",
                        dimension="member", scope=["zhangsan"], threshold=5)
    rule_disabled = _rule(rule_name="停用", threshold=1, status=0)
    rule_ndays = _rule(rule_name="两日门店流失", threshold=10, stat_period="n_days",
                       stat_period_n=2)

    # 评估 d2：day 规则命中宝创(6≥5)；成员规则命中 zhangsan(5≥5)；
    # 停用规则不评估；n_days 窗口 [d1,d2] 宝创 6+6=12≥10 → 命中
    created = evaluate_alerts(db, stat_date=d2)
    db.expire_all()
    assert created == 3, created
    recs = db.execute(select(WeComAlertRecord).order_by(WeComAlertRecord.id)).scalars().all()
    assert {(r.alert_rule_id, r.hit_date.isoformat(), r.dimension_key, r.hit_value)
            for r in recs} == {
        (rule_day.id, d2.isoformat(), "4", 6),
        (rule_member.id, d2.isoformat(), "zhangsan", 5),
        (rule_ndays.id, d2.isoformat(), "4", 12),
    }
    # 快照字段完整（规则被改/删后仍可追溯）
    snap = json.loads([r for r in recs if r.alert_rule_id == rule_ndays.id][0].rule_snapshot)
    assert snap["metric"] == "negative_feedback" and snap["stat_period"] == "n_days"
    assert snap["stat_period_n"] == 2 and snap["notify_channels"] == ["inapp"]
    # n_days 记录 period_key 标识
    nd_rec = [r for r in recs if r.alert_rule_id == rule_ndays.id][0]
    assert nd_rec.period_key == "n_days:2"

    # 同周期去重：再次评估 d2 → 0 新增
    assert evaluate_alerts(db, stat_date=d2) == 0
    # 跨周期不去重：评估 d1（day 规则宝创 6≥5 命中；成员 zhangsan 4<5 不命中；
    # n_days 窗口 [d0,d1] 只有 d1 数据 → 宝创 6<10 不命中）
    created = evaluate_alerts(db, stat_date=d1)
    db.expire_all()
    assert created == 1, created
    recs = db.execute(select(WeComAlertRecord)).scalars().all()
    assert len(recs) == 4
    d1_recs = [r for r in recs if r.hit_date == d1]
    assert len(d1_recs) == 1 and d1_recs[0].alert_rule_id == rule_day.id
    assert d1_recs[0].hit_value == 6


# ===========================================================================
# mock 企微 HTTP 服务（E2E：gettoken + 白名单 + 行为统计）
# ===========================================================================
class MockWeComStat:
    """本地 mock 企微服务：可编程行为数据（按窗口起点日期）+ 调用记录。"""

    def __init__(self):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.lock = threading.Lock()
        self.follow_users = [{"userid": "zhangsan"}, {"userid": "lisi"},
                             {"userid": "wangwu"}, {"userid": "zhaoliu"}]
        self.behavior = {}       # "YYYY-MM-DD" -> [items]
        self.behavior_calls = []  # [(userids_len, start_ts, end_ts)]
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
                q = parse_qs(parsed.query)
                if parsed.path == "/cgi-bin/gettoken":
                    self._send({"errcode": 0, "errmsg": "ok", "access_token": MOCK_TOKEN})
                elif parsed.path == "/cgi-bin/externalcontact/get_follow_user_list":
                    token = q.get("access_token", [""])[0]
                    if token != MOCK_TOKEN:
                        self._send({"errcode": 40014, "errmsg": "invalid access_token"})
                        return
                    with server.lock:
                        users = list(server.follow_users)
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
                if parsed.path == "/cgi-bin/externalcontact/get_user_behavior_data":
                    start_ts = int(body.get("start_time"))
                    end_ts = int(body.get("end_time"))
                    d = datetime.fromtimestamp(start_ts).date().isoformat()
                    with server.lock:
                        server.behavior_calls.append((len(body.get("userid") or []), start_ts, end_ts))
                        items = [x for x in server.behavior.get(d, [])
                                 if x.get("userid") in set(body.get("userid") or [])]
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
    log_path = LOG_DIR / "w8_stats_server.log"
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
    """直插组织 + 客户 + 跟进（有效 + 快照解除）——不触外网。"""
    from tests._qa_db_hook import qa_execute
    db_url = _db_url()
    now = "2026-11-21 10:00:00"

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
    # 有效跟进 + 快照解除（同一 insert 语句，status 参数化；解除行的 sync_time=发现日）
    for wecom_userid, member_local, euid, status, add_time, loss_sync in [
        (f[0], f[1], f[2], f[3], f[4], None) for f in SEED_FOLLOWS
    ] + [(f[0], f[1], f[2], 0, f[3], f[4]) for f in SEED_LOSS_FOLLOWS]:
        sync_time = (f"{loss_sync[0].isoformat()} {loss_sync[1]}" if loss_sync
                     else "2026-11-21 09:00:00")
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,wecom_userid,"
            "follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,?,?,NULL,1,?,NULL,"
            "NULL,NULL,?,?,'admin',?,'admin',?,0)",
            (euid, euid, member_local, wecom_userid, add_time, status,
             sync_time, now, now))


def _db_url():
    """MySQL 模式走注入 DSN，sqlite 模式走 TEST_DB 文件。"""
    db_url = os.environ.get("DATABASE_URL", "")
    return db_url if db_url.startswith("mysql") else f"sqlite:///{TEST_DB.as_posix()}"


def _ds(d):
    """DATE 值归一化为 ISO 字符串（兼容 sqlite 字符串 / MySQL datetime.date）。"""
    return d.isoformat() if hasattr(d, "isoformat") else str(d)


def _db_exec(sql, params=()):
    from tests._qa_db_hook import qa_execute
    qa_execute(sql, params, db_url=_db_url())


def _db_one(sql, params=()):
    from tests._qa_db_hook import qa_query
    rows = qa_query(sql, params, db_url=_db_url())
    return rows[0] if rows else None


def _wait_task(base, token, task_id, timeout=20.0):
    """轮询同步任务直至终态。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        r = call("GET", f"{SYNC_BASE}/tasks/{task_id}", base, token=token)
        if r.status_code == 200:
            last = r.json()
            if last["status"] != "running":
                return last
        time.sleep(0.2)
    raise AssertionError(f"任务 #{task_id} 等待超时（当前 {last and last['status']}）")


def _wait_records(expected, timeout=10.0):
    """轮询预警记录总数（finally 钩子异步评估）。"""
    deadline = time.time() + timeout
    value = None
    while time.time() < deadline:
        value = _db_one("SELECT COUNT(*) FROM wecom_alert_record")[0]
        if value == expected:
            return value
        time.sleep(0.2)
    raise AssertionError(f"预警记录等待 {expected} 条超时（当前 {value}）")


def _rule_payload(**kw):
    payload = {
        "rule_name": kw.pop("rule_name", "W8默认规则"),
        "metric": kw.pop("metric", "negative_feedback"),
        "dimension": kw.pop("dimension", "store"),
        "threshold": kw.pop("threshold", 5),
        "compare": kw.pop("compare", ">="),
        "stat_period": kw.pop("stat_period", "day"),
        "stat_period_n": kw.pop("stat_period_n", None),
        "scope": kw.pop("scope", None),
        "notify_targets": kw.pop("notify_targets", ["admin"]),
        "status": kw.pop("status", 1),
    }
    payload.update(kw)
    return payload


def _close(a, b, tol=0.01):
    return a is not None and b is not None and abs(a - b) <= tol


def run_e2e(base: str, mock: MockWeComStat):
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

    # ---------------- 权限预检 ----------------
    r = call("GET", f"{STAT_BASE}/overview", base, token=toks["wmem1"])
    assert r.status_code == 403, "wecom_member 无 wecom:stat:read 应 403"
    r = call("GET", f"{ALERTS_BASE}", base, token=toks["wmem1"])
    assert r.status_code == 403, "wecom_member 无 wecom:alert:read 应 403"
    r = call("POST", f"{RULES_BASE}", base, token=toks["self1"], json=_rule_payload())
    assert r.status_code == 403, "ops_specialist 无 wecom:alert:config 应 403"
    r = call("GET", f"{RULES_BASE}", base, token=toks["self1"])
    assert r.status_code == 403, "规则列表仅配置权限可读"
    r = call("POST", f"{SYNC_BASE}/stats", base, token=toks["viewer1"])
    assert r.status_code == 403, "viewer 无 wecom:sync:trigger 应 403"

    # ---------------- E2E-1a 触发前置：未配置 → 400 ----------------
    r = call("POST", f"{SYNC_BASE}/stats", base, token=admin_token)
    assert r.status_code == 400, f"未配置应 400: {r.status_code} {r.text[:120]}"

    # ---------------- 保存配置（指向 mock 企微） ----------------
    r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token, json={
        "corp_id": CORP_ID, "contact_secret": SECRET_CONTACT,
        "app_secret": SECRET_APP, "agent_id": "1000002",
    })
    assert r.status_code == 200, f"配置保存失败: {r.text[:120]}"

    # ---------------- 预警规则（先建，验证 finally 钩子自动评估） ----------------
    rules = {}
    r = call("POST", f"{RULES_BASE}", base, token=admin_token, json=_rule_payload(
        rule_name="门店日流失预警", metric="negative_feedback", dimension="store",
        threshold=5, stat_period="day", scope=["4"], notify_targets=["self1"],
    ))
    assert r.status_code == 200, r.text[:200]
    rules["A"] = r.json()
    r = call("POST", f"{RULES_BASE}", base, token=admin_token, json=_rule_payload(
        rule_name="成员日新增预警", metric="new_contact", dimension="member",
        threshold=5, stat_period="day", scope=["zhangsan"], notify_targets=["*"],
    ))
    assert r.status_code == 200, r.text[:200]
    rules["B"] = r.json()
    r = call("POST", f"{RULES_BASE}", base, token=admin_token, json=_rule_payload(
        rule_name="停用规则", metric="negative_feedback", dimension="member",
        threshold=1, stat_period="day", scope=None, notify_targets=["admin"], status=0,
    ))
    assert r.status_code == 200
    rules["C"] = r.json()
    r = call("POST", f"{RULES_BASE}", base, token=admin_token, json=_rule_payload(
        rule_name="门店两日流失预警", metric="negative_feedback", dimension="store",
        threshold=10, stat_period="n_days", stat_period_n=2, scope=None,
        notify_targets=["viewer1", "leader1"],
    ))
    assert r.status_code == 200, r.text[:200]
    rules["D"] = r.json()

    # 规则校验矩阵：n_days 缺 n → 422；负阈值 → 422
    r = call("POST", f"{RULES_BASE}", base, token=admin_token, json=_rule_payload(
        rule_name="坏规则", stat_period="n_days", stat_period_n=None))
    assert r.status_code == 422, f"n_days 缺 n 应 422: {r.status_code}"
    r = call("POST", f"{RULES_BASE}", base, token=admin_token, json=_rule_payload(
        rule_name="坏规则", threshold=-1))
    assert r.status_code == 422
    # 列表：4 条
    r = call("GET", f"{RULES_BASE}", base, token=admin_token)
    assert r.status_code == 200 and r.json()["total"] == 4
    item_a = [x for x in r.json()["items"] if x["id"] == rules["A"]["id"]][0]
    assert item_a["scope"] == ["4"] and item_a["notify_targets"] == ["self1"]
    assert item_a["stat_period"] == "day" and item_a["creator_name"] == "admin"

    # ---------------- E2E-1b 触发统计同步（今日） ----------------
    mock.set_behavior(TODAY, BEHAVIOR_TODAY)
    n_calls_before = len(mock.behavior_calls)
    r = call("POST", f"{SYNC_BASE}/stats", base, token=admin_token)
    assert r.status_code == 200, f"触发失败: {r.text[:150]}"
    task1 = r.json()["task_id"]
    t = _wait_task(base, admin_token, task1)
    assert t["status"] == "success", f"今日同步应 success: {t}"
    assert t["total"] == 4 and t["success"] == 4, t
    # 出站：白名单 4 人一批，一次行为统计调用（今日窗口 86400s）
    assert len(mock.behavior_calls) == n_calls_before + 1
    _, s_ts, e_ts = mock.behavior_calls[-1]
    assert e_ts - s_ts == 86400
    assert date.fromtimestamp(s_ts) == TODAY
    # 落库：六指标 + 门店归属（宝悦 2 / 宝创 4 / 总部 NULL）
    assert _db_one(
        "SELECT new_contact_cnt,negative_feedback_cnt,chat_cnt,message_cnt,reply_percentage,"
        "avg_reply_time,store_dept_id FROM wecom_stat_daily WHERE stat_date=? AND member_userid='zhangsan'",
        (TODAY.isoformat(),)) == (5, 2, 100, 300, 90.5, 60, 2), "张三今日六指标+门店"
    assert _db_one(
        "SELECT store_dept_id FROM wecom_stat_daily WHERE stat_date=? AND member_userid='wangwu'",
        (TODAY.isoformat(),))[0] == 4
    assert _db_one(
        "SELECT store_dept_id FROM wecom_stat_daily WHERE stat_date=? AND member_userid='zhaoliu'",
        (TODAY.isoformat(),))[0] is None
    assert _db_one(
        "SELECT COUNT(*) FROM wecom_stat_daily WHERE stat_date=?", (TODAY.isoformat(),))[0] == 4

    # ---------------- finally 钩子自动评估：今日命中 2 条（A 宝创 6≥5 / B 张三 5≥5） ----------------
    # （停用 C 不评估；D n_days 窗口 [昨日,今日] 仅今日数据 → 宝创 6<10 不命中）
    _wait_records(2)
    rec_a = _db_one(
        "SELECT hit_value,hit_date,dimension_key,period_key,status FROM wecom_alert_record "
        "WHERE alert_rule_id=?", (rules["A"]["id"],))
    assert (rec_a[0], _ds(rec_a[1]), rec_a[2], rec_a[3], rec_a[4]) == \
        (6, TODAY.isoformat(), "4", "day", 0), rec_a
    rec_b = _db_one(
        "SELECT hit_value,dimension_key FROM wecom_alert_record WHERE alert_rule_id=?",
        (rules["B"]["id"],))
    assert rec_b == (5, "zhangsan"), rec_b
    # 同周期去重：同日重跑同步 → 记录仍 2 条
    r = call("POST", f"{SYNC_BASE}/stats", base, token=admin_token)
    task2 = r.json()["task_id"]
    assert _wait_task(base, admin_token, task2)["status"] == "success"
    _wait_records(2)
    assert _db_one("SELECT COUNT(*) FROM wecom_stat_daily WHERE stat_date=?",
                   (TODAY.isoformat(),))[0] == 4, "幂等重跑不重复落库"
    # 手动评估（默认今日）→ 去重后 0 新增
    r = call("POST", f"{RULES_BASE}/evaluate", base, token=admin_token, json={})
    assert r.status_code == 200 and r.json()["created"] == 0, r.text[:150]
    # 手动评估权限：ops_manager（sub1）有配置权限 → 200；ops_specialist → 403
    r = call("POST", f"{RULES_BASE}/evaluate", base, token=toks["sub1"], json={})
    assert r.status_code == 200, f"ops_manager 应有评估权限: {r.status_code}"
    r = call("POST", f"{RULES_BASE}/evaluate", base, token=toks["self1"], json={})
    assert r.status_code == 403, "ops_specialist 无评估权限应 403"

    # ---------------- E2E-2a 五端点数值（backfill 前基准） ----------------
    r = call("GET", f"{STAT_BASE}/overview?days=7", base, token=admin_token)
    ov = r.json()
    assert r.status_code == 200
    # 手工核算：客户总数 3（E1/E2/E3 有有效跟进；E4 仅解除行）；今日 13/9；累计 9
    assert ov["customer_total"] == 3, ov["customer_total"]
    assert ov["today_new"] == 13 and ov["today_loss"] == 9 and ov["total_loss"] == 9
    assert ov["mom_new"] is None and ov["mom_loss"] is None, "昨日无数据 → None"
    assert len(ov["trend_new"]) == 7 and ov["trend_new"][-1] == 13 and ov["trend_loss"][-1] == 9
    assert ov["stat_date"] == TODAY.isoformat()

    # ---------------- E2E-1c 409 防重（伪造 running 任务） ----------------
    _db_exec(
        "INSERT INTO wecom_sync_task (task_type,trigger_type,status,total,success,fail,"
        "start_time,creator,updater,create_time,update_time,deleted) VALUES "
        "('stats','manual','running',0,0,0,?,'admin','admin',?,? ,0)",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
         datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
         datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    r = call("POST", f"{SYNC_BASE}/stats", base, token=admin_token)
    assert r.status_code == 409, f"running 中应 409: {r.status_code}"
    _db_exec("DELETE FROM wecom_sync_task WHERE status='running' AND task_type='stats'")

    # ---------------- E2E-1d 补拉历史（stat_date=昨日） ----------------
    mock.set_behavior(YESTERDAY, BEHAVIOR_YESTERDAY)
    r = call("POST", f"{SYNC_BASE}/stats?stat_date={YESTERDAY.isoformat()}", base,
             token=admin_token)
    assert r.status_code == 200, r.text[:150]
    task3 = r.json()["task_id"]
    assert _wait_task(base, admin_token, task3)["status"] == "success"
    assert _db_one("SELECT COUNT(*) FROM wecom_stat_daily WHERE stat_date=?",
                   (YESTERDAY.isoformat(),))[0] == 4
    assert _db_one(
        "SELECT new_contact_cnt,negative_feedback_cnt FROM wecom_stat_daily "
        "WHERE stat_date=? AND member_userid='wangwu'",
        (YESTERDAY.isoformat(),)) == (2, 6)
    # finally 钩子以昨日口径评估：A 宝创昨日 6≥5 → 命中（跨周期新记录）；
    # B 张三昨日 4<5；D 窗口 [前日,昨日] 仅昨日 → 6<10 → 合计 3 条
    _wait_records(3)
    rec_a_y = _db_one(
        "SELECT hit_value,hit_date FROM wecom_alert_record WHERE alert_rule_id=? AND hit_date=?",
        (rules["A"]["id"], YESTERDAY.isoformat()))
    assert (rec_a_y[0], _ds(rec_a_y[1])) == (6, YESTERDAY.isoformat()), rec_a_y

    # ---------------- E2E-2b 五端点数值（backfill 后全量手工核算） ----------------
    r = call("GET", f"{STAT_BASE}/overview?days=7", base, token=admin_token)
    ov = r.json()
    # 今日 13/9、昨日 8/7 → mom 62.5 / 28.6；累计 9+7=16
    assert ov["today_new"] == 13 and ov["today_loss"] == 9
    assert _close(ov["mom_new"], 62.5) and _close(ov["mom_loss"], 28.6), (ov["mom_new"], ov["mom_loss"])
    assert ov["total_loss"] == 16, ov["total_loss"]
    assert ov["trend_new"][-1] == 13 and ov["trend_loss"][-2] == 7 and ov["trend_new"][-2] == 8

    # trend：days=7，今日点 mom 62.5/28.6；昨日点昨前无数据 → None
    r = call("GET", f"{STAT_BASE}/trend?days=7", base, token=admin_token)
    tr = r.json()
    assert len(tr["points"]) == 7
    today_pt, y_pt = tr["points"][-1], tr["points"][-2]
    assert today_pt["new_contact_cnt"] == 13 and today_pt["negative_feedback_cnt"] == 9
    assert _close(today_pt["mom_new"], 62.5) and _close(today_pt["mom_loss"], 28.6)
    assert y_pt["new_contact_cnt"] == 8 and y_pt["negative_feedback_cnt"] == 7
    assert y_pt["mom_new"] is None and y_pt["mom_loss"] is None
    # 门店下钻（宝悦=2）：今日 new 8 loss 3；昨日 new 4 loss 1
    r = call("GET", f"{STAT_BASE}/trend?days=7&store_dept_id=2", base, token=admin_token)
    tp = r.json()["points"]
    assert tp[-1]["new_contact_cnt"] == 8 and tp[-1]["negative_feedback_cnt"] == 3
    assert tp[-2]["new_contact_cnt"] == 4 and tp[-2]["negative_feedback_cnt"] == 1
    assert r.json()["store_dept_id"] == 2
    # 成员下钻 + 域外哨兵：self1 查自己 → 有数；查 wangwu → 空序列
    r = call("GET", f"{STAT_BASE}/trend?days=7&member_userid=zhangsan", base, token=toks["self1"])
    assert r.json()["points"][-1]["new_contact_cnt"] == 5
    r = call("GET", f"{STAT_BASE}/trend?days=7&member_userid=wangwu", base, token=toks["self1"])
    assert r.json()["points"][-1]["new_contact_cnt"] == 0, "域外成员下钻应空结果"
    # days 上限 422
    r = call("GET", f"{STAT_BASE}/trend?days=181", base, token=admin_token)
    assert r.status_code == 422

    # store-loss：宝悦 (8,3,4,200.0)；宝创 (4,6,12,0.0)；总部无门店不出现
    r = call("GET", f"{STAT_BASE}/store-loss", base, token=admin_token)
    items = {x["store_dept_id"]: x for x in r.json()["items"]}
    assert set(items) == {2, 4}, set(items)
    assert items[2]["store_name"] == "成都宝悦"
    assert (items[2]["today_new"], items[2]["today_loss"], items[2]["total_loss"]) == (8, 3, 4)
    assert _close(items[2]["mom_loss"], 200.0)
    assert (items[4]["today_new"], items[4]["today_loss"], items[4]["total_loss"]) == (4, 6, 12)
    assert _close(items[4]["mom_loss"], 0.0)

    # member-rank：窗口默认近 30 天（含今昨）；按新增排序
    # zhangsan 9(5+4) > wangwu 6(4+2) > lisi 3 = zhaoliu 3（同分按 userid 升序）
    r = call("GET", f"{STAT_BASE}/member-rank?page=1&page_size=2&order_by=new_contact",
             base, token=admin_token)
    mr = r.json()
    assert mr["total"] == 4
    assert [x["member_userid"] for x in mr["items"]] == ["zhangsan", "wangwu"], mr["items"]
    assert mr["items"][0]["member_name"] == "张三" and mr["items"][0]["store_name"] == "成都宝悦"
    assert (mr["items"][0]["new_contact_cnt"], mr["items"][0]["negative_feedback_cnt"]) == (9, 3)
    assert mr["items"][0]["chat_cnt"] == 100 and _close(mr["items"][0]["reply_percentage"], 90.5)
    assert mr["items"][0]["avg_reply_time"] == 60
    assert (mr["items"][1]["new_contact_cnt"], mr["items"][1]["negative_feedback_cnt"]) == (6, 12)
    # 按流失排序：wangwu 12 第一
    r = call("GET", f"{STAT_BASE}/member-rank?order_by=negative_feedback", base, token=admin_token)
    assert r.json()["items"][0]["member_userid"] == "wangwu"
    # 日期范围限定今日：zhangsan 5
    r = call("GET",
             f"{STAT_BASE}/member-rank?start_date={TODAY.isoformat()}&end_date={TODAY.isoformat()}",
             base, token=admin_token)
    first = r.json()["items"][0]
    assert first["member_userid"] == "zhangsan" and first["new_contact_cnt"] == 5

    # loss-detail：2 条（zhangsan→E3 今日解除 / wangwu→E4 昨日解除）
    r = call("GET", f"{STAT_BASE}/loss-detail", base, token=admin_token)
    ld = r.json()
    assert ld["total"] == 2
    by_member = {x["member_userid"]: x for x in ld["items"]}
    assert set(by_member) == {"zhangsan", "wangwu"}
    assert by_member["zhangsan"]["customer_name"] == "客户王三"
    assert by_member["zhangsan"]["loss_type"] == "删除/拉黑"
    # keyword 半连接：仅 E3（客户王三）
    r = call("GET", f"{STAT_BASE}/loss-detail?keyword=王三", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["member_userid"] == "zhangsan"
    # 成员筛选
    r = call("GET", f"{STAT_BASE}/loss-detail?member_userid=wangwu", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["external_userid"] == "wmW8E4dddd"
    # 日期筛选：昨日 → 仅 wangwu 行
    r = call("GET",
             f"{STAT_BASE}/loss-detail?loss_date_start={YESTERDAY.isoformat()}&loss_date_end={YESTERDAY.isoformat()}",
             base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["member_userid"] == "wangwu"

    # ---------------- E2E-3 行级矩阵（overview） ----------------
    # self1（SELF=zhangsan）：客户 2；今日 5/2；累计 3；mom 25/100
    r = call("GET", f"{STAT_BASE}/overview", base, token=toks["self1"])
    ov = r.json()
    assert ov["customer_total"] == 2 and ov["today_new"] == 5 and ov["today_loss"] == 2
    assert ov["total_loss"] == 3
    assert _close(ov["mom_new"], 25.0) and _close(ov["mom_loss"], 100.0), (ov["mom_new"], ov["mom_loss"])
    # viewer1（SELF=lisi）：客户 2；今日 3/1；mom None（昨日 0）
    r = call("GET", f"{STAT_BASE}/overview", base, token=toks["viewer1"])
    ov = r.json()
    assert ov["customer_total"] == 2 and ov["today_new"] == 3 and ov["today_loss"] == 1
    assert ov["mom_new"] is None and ov["mom_loss"] is None
    # sub1（SUB=dept10 子树=zhangsan+lisi）：客户 3；今日 8/3；累计 4；mom 100/200
    r = call("GET", f"{STAT_BASE}/overview", base, token=toks["sub1"])
    ov = r.json()
    assert ov["customer_total"] == 3 and ov["today_new"] == 8 and ov["today_loss"] == 3
    assert ov["total_loss"] == 4
    assert _close(ov["mom_new"], 100.0) and _close(ov["mom_loss"], 200.0)
    # leader1（DEPT=dept10 仅本部门直挂成员=zhangsan；lisi 挂销售子部门不计入）：
    # 客户 2；今日 5/2；累计 3
    r = call("GET", f"{STAT_BASE}/overview", base, token=toks["leader1"])
    ov = r.json()
    assert ov["today_new"] == 5 and ov["today_loss"] == 2, ov
    assert ov["customer_total"] == 2 and ov["total_loss"] == 3
    # store-loss 行级：leader1 仅宝悦；rank/loss-detail 行级
    r = call("GET", f"{STAT_BASE}/store-loss", base, token=toks["leader1"])
    assert {x["store_dept_id"] for x in r.json()["items"]} == {2}
    r = call("GET", f"{STAT_BASE}/member-rank", base, token=toks["self1"])
    mr = r.json()
    assert mr["total"] == 1 and mr["items"][0]["member_userid"] == "zhangsan"
    r = call("GET", f"{STAT_BASE}/loss-detail", base, token=toks["self1"])
    assert r.json()["total"] == 1 and r.json()["items"][0]["member_userid"] == "zhangsan"
    r = call("GET", f"{STAT_BASE}/loss-detail", base, token=toks["viewer1"])
    assert r.json()["total"] == 0, "lisi 无解除行 → 0"
    r = call("GET", f"{STAT_BASE}/loss-detail", base, token=toks["sub1"])
    assert r.json()["total"] == 1, "SUB 可见 zhangsan 的解除行"

    # ---------------- E2E-4 n_days 滑动窗口命中 + 手动评估 ----------------
    # 手动评估（今日）：D 两日窗口 [昨日,今日] 宝创 6+6=12 ≥10 → 命中（1 新增 → 共 4 条）
    r = call("POST", f"{RULES_BASE}/evaluate", base, token=admin_token, json={})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text[:150]
    assert r.json()["stat_date"] == TODAY.isoformat()
    rec_d = _db_one(
        "SELECT hit_value,hit_date,dimension_key,period_key FROM wecom_alert_record "
        "WHERE alert_rule_id=?", (rules["D"]["id"],))
    assert (rec_d[0], _ds(rec_d[1]), rec_d[2], rec_d[3]) == \
        (12, TODAY.isoformat(), "4", "n_days:2"), rec_d
    # 再次手动评估 → 去重 0
    r = call("POST", f"{RULES_BASE}/evaluate", base, token=admin_token, json={})
    assert r.json()["created"] == 0
    _wait_records(4)
    # 停用规则 C 从未产生记录
    assert _db_one("SELECT COUNT(*) FROM wecom_alert_record WHERE alert_rule_id=?",
                   (rules["C"]["id"],))[0] == 0

    # ---------------- 预警记录：行级 + 未读 + 处理 ----------------
    # 记录分布：A×2（今日/昨日，通知 self1）；B×1（全员）；D×1（通知 viewer1/sub1）
    r = call("GET", f"{ALERTS_BASE}?page_size=100", base, token=admin_token)
    ar = r.json()
    assert ar["total"] == 4 and ar["unread"] == 4
    items = {x["id"]: x for x in ar["items"]}
    rec_b_item = [x for x in ar["items"] if x["alert_rule_id"] == rules["B"]["id"]][0]
    assert rec_b_item["dimension_name"] == "张三", "member 维度名解析"
    assert rec_b_item["metric"] == "new_contact" and rec_b_item["threshold"] == 5
    rec_a_today = [x for x in ar["items"]
                   if x["alert_rule_id"] == rules["A"]["id"] and x["hit_date"] == TODAY.isoformat()][0]
    assert rec_a_today["dimension_name"] == "成都宝创", "store 维度名解析"
    # 行级：admin（配置）全量 4；self1=A×2+B → 3；sub1（ops_manager 有配置权限）→ 4 全量；
    # leader1（无配置）=B+D → 2；viewer1（D 通知对象含本人）=B+D → 2
    r = call("GET", f"{ALERTS_BASE}?page_size=100", base, token=toks["self1"])
    assert r.json()["total"] == 3 and r.json()["unread"] == 3
    assert {x["rule_name"] for x in r.json()["items"]} == {"门店日流失预警", "成员日新增预警"}
    r = call("GET", f"{ALERTS_BASE}?page_size=100", base, token=toks["sub1"])
    assert r.json()["total"] == 4, "ops_manager 有配置权限 → 全量"
    r = call("GET", f"{ALERTS_BASE}?page_size=100", base, token=toks["leader1"])
    assert r.json()["total"] == 2, "leader1 仅见通知对象含本人的 B/D 记录"
    r = call("GET", f"{ALERTS_BASE}?page_size=100", base, token=toks["viewer1"])
    assert r.json()["total"] == 2, "viewer1=B（全员）+D（通知对象含本人）"
    # 状态筛选
    r = call("GET", f"{ALERTS_BASE}?status=1", base, token=admin_token)
    assert r.json()["total"] == 0
    # 处理（仅配置权限）：admin 标记 A 今日记录 → self1 未读 2
    r = call("PUT", f"{ALERTS_BASE}/{rec_a_today['id']}", base, token=admin_token,
             json={"status": 1})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == 1 and body["handle_user"] == "admin" and body["handle_time"]
    r = call("PUT", f"{ALERTS_BASE}/{rec_a_today['id']}", base, token=toks["self1"],
             json={"status": 1})
    assert r.status_code == 403, "非配置权限不可处理"
    r = call("GET", f"{ALERTS_BASE}?page_size=100", base, token=toks["self1"])
    assert r.json()["total"] == 3 and r.json()["unread"] == 2
    r = call("GET", f"{ALERTS_BASE}?status=1&page_size=100", base, token=toks["self1"])
    assert r.json()["total"] == 1
    # 重置未处理
    r = call("PUT", f"{ALERTS_BASE}/{rec_a_today['id']}", base, token=admin_token,
             json={"status": 0})
    assert r.status_code == 200 and r.json()["status"] == 0
    r = call("GET", f"{ALERTS_BASE}?page_size=100", base, token=toks["self1"])
    assert r.json()["unread"] == 3
    # 404
    r = call("PUT", f"{ALERTS_BASE}/999999", base, token=admin_token, json={"status": 1})
    assert r.status_code == 404

    # ---------------- 规则更新/删除：历史记录快照可追溯 ----------------
    r = call("PUT", f"{RULES_BASE}/{rules['B']['id']}", base, token=admin_token,
             json=_rule_payload(rule_name="成员日新增预警-改名", metric="new_contact",
                                dimension="member", threshold=9, stat_period="day",
                                scope=["zhangsan"], notify_targets=["*"]))
    assert r.status_code == 200 and r.json()["threshold"] == 9
    r = call("DELETE", f"{RULES_BASE}/{rules['B']['id']}", base, token=admin_token)
    assert r.status_code == 200
    r = call("PUT", f"{RULES_BASE}/{rules['B']['id']}", base, token=admin_token,
             json=_rule_payload())
    assert r.status_code == 404, "已删规则更新应 404"
    r = call("GET", f"{RULES_BASE}", base, token=admin_token)
    assert r.json()["total"] == 3
    # 规则删除后：记录仍保留（快照），viewer1 仍可见 B 记录（2 条不变）
    r = call("GET", f"{ALERTS_BASE}?page_size=100", base, token=toks["viewer1"])
    assert r.json()["total"] == 2, "记录不随规则删除消失"
    assert {x["rule_name"] for x in r.json()["items"]} == {"门店两日流失预警", "成员日新增预警"}
    r = call("GET", f"{ALERTS_BASE}?rule_id={rules['B']['id']}&page_size=100", base,
             token=toks["viewer1"])
    assert r.json()["total"] == 1 and r.json()["items"][0]["rule_name"] == "成员日新增预警", \
        "B 规则已删，历史记录仍按快照可读（通知对象 '*'）"
    # 删除的规则不再评估：手动评估 → 0 新增
    r = call("POST", f"{RULES_BASE}/evaluate", base, token=admin_token, json={})
    assert r.json()["created"] == 0

    # ---------------- 同步任务列表过滤 ----------------
    r = call("GET", f"{SYNC_BASE}/tasks?task_type=stats", base, token=admin_token)
    assert r.status_code == 200 and r.json()["total"] >= 3

    return toks


# ===========================================================================
# FE：管理壳关键元素
# ===========================================================================
def run_fe_checks():
    html = (PROJECT_DIR / "static" / "index.html").read_text(encoding="utf-8")
    js = (PROJECT_DIR / "static" / "js" / "admin.js").read_text(encoding="utf-8")
    css = (PROJECT_DIR / "static" / "css" / "admin.css").read_text(encoding="utf-8")
    checks = [
        ("index.html: stat 模块导航 + 两个页面", 'data-mod="stat"' in html and 'id="page-statboard"' in html and 'id="page-alert"' in html),
        ("index.html: KPI 卡片 + 趋势图容器 + 规则弹窗", 'id="stat-kpis"' in html and 'id="stat-chart"' in html and 'id="m-rule"' in html),
        ("index.html: 门店流失/成员排行/流失明细表格", 'id="tb-storeloss"' in html and 'id="tb-memberrank"' in html and 'id="tb-lossdetail"' in html),
        ("index.html: 预警规则/记录表格 + 未读数", 'id="tb-rules"' in html and 'id="tb-alerts"' in html and 'id="alert-unread"' in html),
        ("admin.js: MODULES.stat + API 常量", "statboard" in js and "STAT_API" in js and "ALERT_RULES_API" in js and "ALERTS_API" in js),
        ("admin.js: 看板加载 + SVG 双序列趋势图", "loadStatBoard" in js and "renderTrendChart" in js and "negative_feedback_cnt" in js),
        ("admin.js: 规则 CRUD + 评估 + 处理", "openRuleModal" in js and "btn-alert-eval" in js and "handleAlertRecord" in js),
        ("admin.js: 同步统计触发（stat_date 补拉）", "btn-stat-sync" in js and "stat-sync-date" in js),
        ("admin.js: onPageShown 钩子", 'page === "statboard"' in js and 'page === "alert"' in js),
        ("admin.css: KPI 网格 + 图例样式", "kpi-grid" in css and "chart-legend" in css),
    ]
    for name, ok in checks:
        record("PASS" if ok else "FAIL", f"FE {name}")
    return all(ok for _, ok in checks)


# ===========================================================================
# SEC：服务日志无 secret/token 明文
# ===========================================================================
def run_sec_checks():
    log_path = LOG_DIR / "w8_stats_server.log"
    content = log_path.read_text(encoding="utf-8", errors="ignore")
    leaks = [s for s in ALL_PLAINTEXTS if s in content]
    record("PASS" if not leaks else "FAIL", "SEC 服务日志无 secret 明文",
           "" if not leaks else f"泄漏: {leaks}")
    token_leak = MOCK_TOKEN in content
    record("PASS" if not token_leak else "FAIL", "SEC 服务日志无 token 明文")
    return not leaks and not token_leak


# ===========================================================================
# 主流程
# ===========================================================================
def main():
    print("=" * 72)
    print("W8 数据统计与预警 · QA 验证")
    print("=" * 72)

    if os.environ.get("DATABASE_URL", "").startswith("mysql"):
        from tests._qa_db_hook import reset_mysql_qa_if_needed
        reset_mysql_qa_if_needed()  # MySQL 回归模式：清空 scrm_qa 全表
        print("[mode] MySQL 回归（scrm_qa）")
    else:
        if TEST_DB.exists():
            TEST_DB.unlink()

    print("\n[UNIT-A] 防腐层 StatisticsClient")
    try:
        unit_statistics_client()
        record("PASS", "UNIT-A get_user_behavior_data 前置强制/请求体/归一/scope")
    except AssertionError as exc:
        record("FAIL", "UNIT-A 防腐层", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "UNIT-A 防腐层（异常）", f"{type(exc).__name__}: {exc}")

    print("\n[UNIT-B] 解析与纯函数")
    try:
        unit_pure_functions()
        record("PASS", "UNIT-B 指标解析/环比/阈值/窗口/门店上溯")
    except AssertionError as exc:
        record("FAIL", "UNIT-B 纯函数", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "UNIT-B 纯函数（异常）", f"{type(exc).__name__}: {exc}")

    print("\n[UNIT-C] 统计同步引擎")
    try:
        unit_stats_sync_engine()
        record("PASS", "UNIT-C 分批/落库/幂等/partial/failed/空白名单")
    except AssertionError as exc:
        record("FAIL", "UNIT-C 同步引擎", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "UNIT-C 同步引擎（异常）", f"{type(exc).__name__}: {exc}")

    print("\n[UNIT-D] 预警评估引擎")
    try:
        unit_alert_engine()
        record("PASS", "UNIT-D 窗口聚合/去重/跨周期/停用/快照")
    except AssertionError as exc:
        record("FAIL", "UNIT-D 评估引擎", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "UNIT-D 评估引擎（异常）", f"{type(exc).__name__}: {exc}")

    print("\n[E2E] 服务子进程 + mock 企微")
    mock = MockWeComStat().start()
    proc = None
    try:
        proc, base, log_path = start_server(mock.base)
        try:
            run_e2e(base, mock)
            record("PASS", "E2E 统计同步/五端点手工核算/行级矩阵/预警全链路")
        except AssertionError as exc:
            record("FAIL", "E2E 主链路", str(exc)[:400])
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "E2E 主链路（异常）", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        if proc is not None:
            stop_server(proc)
        mock.stop()

    print("\n[FE] 前端关键元素")
    run_fe_checks()

    print("\n[SEC] 日志安全")
    run_sec_checks()

    # 汇总
    passed = sum(1 for s, _, _ in results if s == "PASS")
    failed = sum(1 for s, _, _ in results if s == "FAIL")
    print("\n" + "=" * 72)
    print(f"结果：{passed} PASS / {failed} FAIL / 共 {len(results)} 项")
    print("=" * 72)

    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        for status, name, msg in results:
            f.write(f"[{status}] {name}" + (f" —— {msg}" if msg else "") + "\n")
        f.write(f"\n总计：{passed} PASS / {failed} FAIL\n")
    print(f"报告已写入 {REPORT_FILE}")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
