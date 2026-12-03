# -*- coding: utf-8 -*-
"""独立 QA 验证脚本：W6 客户群同步 + 列表/详情（工程师用例之外的补充面）+ M2 交叉场景。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w6_qa.py

与工程师 test_w6_groups.py 的差异定位（不做橡皮图章，全部自建场景/自建数据/
自建 mock 企微 HTTP 服务）：

  UNIT-A 同步引擎 250 群主 → 3 批（100+100+50，工程师用 150）：
        每批 owner_filter ≤100 断言 + 批并集=全集 + cursor 多页翻页拉全
        （page_size=60，批内 100 群翻 2 页）
  UNIT-B 失败批次豁免（工程师修复点①，引擎级三幕）：fail 批群主的存量群
        在「消失」时仍不软失效；fail 移除后才真正软失效
  UNIT-C 成员退群软失效 + member_count 刷新 + 同一外部成员在其他群不误伤
  UNIT-D 单群 get 失败：群不被解散误判、成员不参与快照
  UNIT-E 外部成员 unionid 加密落库（盲索引可独立复算）+ 内部成员恒无
  E2E-1 同步（真 HTTP mock）：三群落库、详情身份标注（1 内部/2 外部）、
        外部成员 unionid 脱敏、内部成员恒 None、退群成员置尾
  E2E-2 多幕语义（mock 编程）：豁免三幕（fail 批+消失→仍有效；fail 移除→
        软删；重现→恢复）+ 退群软失效/member_count 刷新/他群不误伤 +
        幂等重跑全 skip（对象日志 + mock 计数）
  E2E-3 行级五档：admin 全量 / SUB（子树含子部门群主）/ DEPT（仅本部门，
        不含子部门——与 SUB 语义差异单独断言）/ SELF / wecom_member
        只见自己为群主的群；筛选越权空集
  E2E-4 404 防探测（工程师修复点②）：不可见群 vs 不存在 chat_id 响应
        **逐字节一致且不含 chat_id 回显**（常量消息）；群主越权猜 id 同口径
  E2E-5 422 参数校验无回显（page=0/负 member_count/非法日期/超长 keyword）
  E2E-6 性能复测：自建 1 万群 + 5 万成员（2 万外部加密）五档各 3 连发
        （含首跑）≤2s + 组合筛选抽测
  E2E-7 M2 交叉场景：同一 external_userid 既是 W4 客户又是 W6 群外部成员
        （两表 unionid 盲索引相等）+ W4 reveal 明文一致 + W5 标签筛选
        在群同步前后行为不变
  E2E-8 前端群页关键元素
  SEC   响应/日志零明文（unionid/secret/mock 地址）；客户端 81017 透传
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

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w6_indep.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w6_indep_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())

import httpx  # noqa: E402

results = []
resp_bodies = []

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
SYNC_BASE = "/api/v1/wecom/sync"
CONFIG_BASE = "/api/v1/wecom/config"
CUST_BASE = "/api/v1/wecom/customers"
GROUP_BASE = "/api/v1/wecom/groups"

ADMIN_PASSWORD = "QaW6IndepAdmin_Pw"
SECRET_CONTACT = "QaW6IndepContactSecret_7a"
SECRET_APP = "QaW6IndepAppSecret_6b"
MOCK_TOKEN = "mock-qa-w6-token"

# M2 交叉：同一明文 unionid 同时落 W4 客户表与 W6 群成员表
U_M2_SHARED = "oM2SharedUnion0077"
ALL_PLAINTEXT_UNIONIDS = [U_M2_SHARED, "oM6ExtUnion0001X", "oM6ExtUnion0002X"]

# 组织种子（第四套，独立）：部门 local id 1..5
# 1 集团总部 / 30 榕城旗舰店(is_store) / 301 榕一组 / 31 榕城二店(is_store) / 311 二组
SEED_DEPTS = [
    (1, "集团总部", None, 1, 0),
    (30, "榕城旗舰店", 1, 2, 1),
    (301, "榕一组", 2, 3, 0),
    (31, "榕城二店", 1, 4, 1),
    (311, "二组", 4, 5, 0),
]
SEED_MEMBERS = [
    # dept_list 为本地部门 id：qa6_a→榕一组(local 3)、qa6_b→二组(local 5)、qa6_c→总部(local 1)
    ("qa6_a", "阿六", [3]),
    ("qa6_b", "巴六", [5]),
    ("qa6_c", "西六", [1]),
]

# mock 群库：wr6A（qa6_a 群主，成员含 M2 共享外部成员）、wr6B（qa6_b）、wr6C（qa6_c）
MOCK_GROUPS = {
    "wr6A": {"chat_id": "wr6A", "name": "榕一组VIP群", "owner": "qa6_a",
             "create_time": 1790000000, "notice": "群公告A",
             "member_list": [
                 {"userid": "qa6_a", "type": 1, "join_time": 1790000100},
                 {"userid": "wmW6C1", "type": 2, "join_time": 1790000200,
                  "unionid": U_M2_SHARED},
                 {"userid": "wmW6C2", "type": 2, "join_time": 1790000300,
                  "unionid": "oM6ExtUnion0002X"},
             ]},
    "wr6B": {"chat_id": "wr6B", "name": "二组服务群", "owner": "qa6_b",
             "create_time": 1790001000, "notice": None,
             "member_list": [
                 {"userid": "qa6_b", "type": 1, "join_time": 1790001100},
                 {"userid": "wmW6C1", "type": 2, "join_time": 1790001200,
                  "unionid": U_M2_SHARED},
             ]},
    "wr6C": {"chat_id": "wr6C", "name": "总部大客户群", "owner": "qa6_c",
             "create_time": 1790002000, "notice": None,
             "member_list": [
                 {"userid": "qa6_c", "type": 1, "join_time": 1790002100},
                 {"userid": "wmW6C3", "type": 2, "join_time": 1790002200,
                  "unionid": "oM6ExtUnion0001X"},
             ]},
}

PWD_SELF = "QaW6IndepSelf_1"
PWD_SUB = "QaW6IndepSub_2"
PWD_DEPT = "QaW6IndepDept_3"
PWD_WMEM = "QaW6IndepWmem_4"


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
    r = httpx.request(method, f"{base}{path}", timeout=kw.pop("timeout", 120),
                      headers=headers, **kw)
    # reveal-unionid 成功响应合法含明文（W4 口径），不参与明文扫描
    is_reveal_ok = path.rstrip("/").endswith("/reveal-unionid") and r.status_code == 200
    resp_bodies.append((r.text, is_reveal_ok))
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


# ===========================================================================
# 自建 mock 企微 HTTP 服务（gettoken + get_follow_user_list + groupchat list/get）
# ===========================================================================
class MockWeCom6:
    """本地 mock 企微：可编程群库 + 批次失败注入 + get 失败注入 + 调用记录。

    与工程师 mock 差异：群库运行时可编程（多幕）、按群主集合注入批失败
    （fail_owners ∩ 请求 owner_filter → 500）、81017 无 owner_filter 模拟。
    """

    def __init__(self, whitelist, groups, page_size=1000):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.lock = threading.Lock()
        self.whitelist = list(whitelist)
        self.groups = {g["chat_id"]: json.loads(json.dumps(g)) for g in groups.values()}
        self.page_size = page_size
        self.list_calls = []       # [(owner_tuple, cursor)]
        self.get_calls = []        # [chat_id]
        self.fail_owners = set()   # 命中即批失败（500）
        self.fail_get_chats = set()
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
                elif parsed.path == "/cgi-bin/externalcontact/get_follow_user_list":
                    with server.lock:
                        users = [{"userid": u} for u in server.whitelist]
                    self._send({"errcode": 0, "errmsg": "ok", "follow_user": users})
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
                if path == "/cgi-bin/externalcontact/groupchat/list":
                    owner_filter = (body.get("owner_filter") or {}).get("userid_list") or []
                    if not owner_filter:
                        # 81017 模拟（真实企微：可见范围 >1000 且未指定 owner_filter）
                        self._send({"errcode": 81017,
                                    "errmsg": "visible to user beyond 1000, please use owner_filter"})
                        return
                    with server.lock:
                        server.list_calls.append((tuple(owner_filter), str(body.get("cursor") or "")))
                        owners = set(owner_filter)
                        if server.fail_owners & owners:
                            self._send({"errcode": 500,
                                        "errmsg": "system error, hint: corpsecret=POISONW6"})
                            return
                        matched = sorted(
                            (g for g in server.groups.values() if g["owner"] in owners),
                            key=lambda g: g["chat_id"])
                        offset = int(body.get("cursor") or 0)
                        page_items = matched[offset:offset + server.page_size]
                        nxt = offset + server.page_size
                        self._send({"errcode": 0, "errmsg": "ok",
                                    "group_chat_list": [{"chat_id": g["chat_id"], "status": 0}
                                                        for g in page_items],
                                    "next_cursor": str(nxt) if nxt < len(matched) else ""})
                elif path == "/cgi-bin/externalcontact/groupchat/get":
                    chat_id = str(body.get("chat_id") or "")
                    with server.lock:
                        server.get_calls.append(chat_id)
                        if chat_id in server.fail_get_chats:
                            self._send({"errcode": 60111, "errmsg": "chatid not found"})
                            return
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

    def drop_group(self, chat_id):
        with self.lock:
            self.groups.pop(chat_id, None)

    def add_group(self, g):
        with self.lock:
            self.groups[g["chat_id"]] = g


# ===========================================================================
# UNIT：内存库 + 可编程 Fake 群客户端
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

    task = WeComSyncTask(task_type="groups", trigger_type="manual", status="running",
                         creator="qa", updater="qa")
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


class FakeGroupClient6:
    """内存级 Fake：owner_filter 分批语义 + cursor 翻页 + 批/get 失败注入。"""

    def __init__(self, whitelist, groups, page_size=1000):
        self.whitelist = list(whitelist)
        self.groups = {g["chat_id"]: json.loads(json.dumps(g)) for g in groups.values()}
        self.page_size = page_size
        self.list_calls = []
        self.get_calls = []
        self.fail_owners = set()
        self.fail_get_chats = set()

    def drop_group(self, chat_id):
        self.groups.pop(chat_id, None)

    def add_group(self, g):
        self.groups[g["chat_id"]] = json.loads(json.dumps(g))

    async def get_follow_user_list(self):
        return [{"userid": u} for u in self.whitelist]

    async def groupchat_list(self, owner_filter=None, cursor="", limit=1000, status_filter=0):
        self.list_calls.append((tuple(owner_filter or ()), str(cursor or "")))
        owners = set(owner_filter or ())
        if self.fail_owners & owners:
            from wecom_client.contacts import WeComApiError

            raise WeComApiError(500, "batch fail", "unknown")
        matched = sorted((g for g in self.groups.values() if g["owner"] in owners),
                         key=lambda g: g["chat_id"])
        offset = int(cursor or 0)
        page = matched[offset:offset + self.page_size]
        nxt = offset + self.page_size
        return {"group_chat_list": [{"chat_id": g["chat_id"], "status": 0} for g in page],
                "next_cursor": str(nxt) if nxt < len(matched) else ""}

    async def groupchat_get(self, chat_id):
        from wecom_client.contacts import WeComApiError

        self.get_calls.append(chat_id)
        if chat_id in self.fail_get_chats:
            raise WeComApiError(60111, "chatid not found", "unknown")
        g = self.groups.get(chat_id)
        if g is None:
            raise WeComApiError(60111, "chatid not found", "unknown")
        return json.loads(json.dumps(g))


def _chats(db):
    from sqlalchemy import select

    from app.models import WeComGroupChat

    return {g.chat_id: g for g in db.execute(select(WeComGroupChat)).scalars()}


def _members(db, chat_id):
    from sqlalchemy import select

    from app.models import WeComGroupMember

    return {m.member_userid: m for m in db.execute(
        select(WeComGroupMember).where(WeComGroupMember.chat_id == chat_id)).scalars()}


def _sync_logs(db, task_id):
    from sqlalchemy import select

    from app.models import WeComSyncLog

    return db.execute(select(WeComSyncLog).where(
        WeComSyncLog.sync_task_id == task_id)).scalars().all()


# ---------------------------------------------------------------------------
# UNIT-A：250 群主 → 3 批（100+100+50）+ cursor 多页
# ---------------------------------------------------------------------------
def unit_250_owners_3_batches():
    from app.sync.groups import run_groups_sync

    db = _unit_session()
    n = 250
    owners = [f"own{i:03d}" for i in range(n)]
    groups = {}
    for i, o in enumerate(owners):
        groups[f"wrA{i:03d}"] = {
            "chat_id": f"wrA{i:03d}", "name": f"规模化群{i}", "owner": o,
            "create_time": 1790000000, "notice": None,
            "member_list": [{"userid": o, "type": 1, "join_time": 1790000100}],
        }
    client = FakeGroupClient6(owners, groups, page_size=60)
    t = _new_task(db)
    assert run_async(run_groups_sync(db, client, t.id)) == "success", \
        f"250 群主同步应 success: {t.id}"

    # ① 分批：3 个批（100+100+50），并集=250 群主全集，无重复
    # （list_calls 是「每次调用」含 cursor 翻页——同批多页 owner 相同，按序去重得批）
    batches = []
    for b, _ in client.list_calls:
        if not batches or batches[-1] != b:
            batches.append(b)
    batch_sizes = [len(b) for b in batches]
    assert batch_sizes == [100, 100, 50], f"分批异常: {batch_sizes}"
    union = [o for b in batches for o in b]
    assert sorted(union) == sorted(owners) and len(union) == n, "批并集不等于白名单"
    # ② cursor 多页：每批 100 群（批 3 为 50 群），页大小 60 → 2+2+1 = 5 次 list
    assert len(client.list_calls) == 5, f"翻页调用数异常: {len(client.list_calls)}"
    assert all(c in ("", "60", "120") for _, c in client.list_calls), \
        f"cursor 链异常: {client.list_calls}"
    # ③ 250 群全部落库
    assert len(_chats(db)) == n, f"群应 {n}: {len(_chats(db))}"
    # ④ 幂等重跑：对象日志全 skip；list 调用 +5（3 批 5 页）、get 250
    t2 = _new_task(db)
    n_get = len(client.get_calls)
    assert run_async(run_groups_sync(db, client, t2.id)) == "success"
    logs = _sync_logs(db, t2.id)
    assert logs and all(lg.action == "skip" and lg.status == 1 for lg in logs), \
        f"幂等重跑应全 skip: {[(lg.object_key, lg.action) for lg in logs][:6]}"
    assert len(client.list_calls) == 10, f"幂等重跑 list 调用异常: {len(client.list_calls)}"
    assert len(client.get_calls) == n_get + n, "幂等重跑仍需逐群 get（list 出现即 get）"


# ---------------------------------------------------------------------------
# UNIT-B：失败批次豁免三幕（工程师修复点①，引擎级）
# ---------------------------------------------------------------------------
def unit_failed_batch_exemption():
    from app.sync.groups import run_groups_sync

    db = _unit_session()
    owners = ["fa", "fb", "fc"]
    groups = {
        "wrF1": {"chat_id": "wrF1", "name": "豁免群一", "owner": "fa", "create_time": 1790000000,
                 "notice": None, "member_list": [{"userid": "fa", "type": 1, "join_time": 1}]},
        "wrF2": {"chat_id": "wrF2", "name": "豁免群二", "owner": "fb", "create_time": 1790000000,
                 "notice": None, "member_list": [{"userid": "fb", "type": 1, "join_time": 1}]},
    }
    client = FakeGroupClient6(owners, groups)
    t1 = _new_task(db)
    assert run_async(run_groups_sync(db, client, t1.id)) == "success"
    assert _chats(db)["wrF2"].status == 1

    # 幕二：wrF2 从 mock 消失 + fb 批拉取失败 → wrF2 豁免软删
    client.drop_group("wrF2")
    client.fail_owners = {"fb"}
    t2 = _new_task(db)
    st = run_async(run_groups_sync(db, client, t2.id))
    assert st in ("partial", "failed"), f"带批失败的任务应非 success: {st}"
    db.expire_all()
    assert _chats(db)["wrF2"].status == 1, "失败批次群主的存量群被误软失效（修复点①回归）"

    # 幕三：fail 移除（wrF2 仍消失）→ 真正解散软删
    client.fail_owners = set()
    t3 = _new_task(db)
    assert run_async(run_groups_sync(db, client, t3.id)) == "success"
    db.expire_all()
    assert _chats(db)["wrF2"].status == 0, "fail 移除后消失群应软删"
    # 幕四：重现 → 恢复
    client.add_group(groups["wrF2"])
    t4 = _new_task(db)
    assert run_async(run_groups_sync(db, client, t4.id)) == "success"
    assert _chats(db)["wrF2"].status == 1, "重现群应恢复 status=1"


# ---------------------------------------------------------------------------
# UNIT-C：成员退群软失效 + member_count 刷新 + 他群不误伤
# ---------------------------------------------------------------------------
def unit_member_leave():
    from app.sync.groups import run_groups_sync

    db = _unit_session()
    groups = {
        "wrG1": {"chat_id": "wrG1", "name": "退群群一", "owner": "ga", "create_time": 1790000000,
                 "notice": None, "member_list": [
                     {"userid": "ga", "type": 1, "join_time": 100},
                     {"userid": "wmG1", "type": 2, "join_time": 200, "unionid": "oGUnionA001"},
                     {"userid": "wmG2", "type": 2, "join_time": 300, "unionid": "oGUnionB002"},
                 ]},
        "wrG2": {"chat_id": "wrG2", "name": "退群群二", "owner": "gb", "create_time": 1790000000,
                 "notice": None, "member_list": [
                     {"userid": "gb", "type": 1, "join_time": 100},
                     {"userid": "wmG1", "type": 2, "join_time": 400, "unionid": "oGUnionA001"},
                 ]},
    }
    client = FakeGroupClient6(["ga", "gb"], groups)
    t1 = _new_task(db)
    assert run_async(run_groups_sync(db, client, t1.id)) == "success"
    assert _chats(db)["wrG1"].member_count == 3

    # wmG2 从 wrG1 退群 → wrG1 该成员软删 + member_count=2；wrG2 的 wmG1 不误伤
    groups["wrG1"]["member_list"] = [m for m in groups["wrG1"]["member_list"]
                                     if m["userid"] != "wmG2"]
    client.groups = {g["chat_id"]: json.loads(json.dumps(g)) for g in groups.values()}
    t2 = _new_task(db)
    assert run_async(run_groups_sync(db, client, t2.id)) == "success"
    db.expire_all()
    m1 = _members(db, "wrG1")
    assert m1["wmG2"].status == 0, "退群成员应软删"
    assert m1["wmG1"].status == 1 and m1["ga"].status == 1
    assert _chats(db)["wrG1"].member_count == 2, "member_count 应刷新"
    assert _members(db, "wrG2")["wmG1"].status == 1, "他群同外部成员不应误伤"


# ---------------------------------------------------------------------------
# UNIT-D：单群 get 失败 → 不解散误判、成员不参与快照
# ---------------------------------------------------------------------------
def unit_get_fail_no_softdelete():
    from app.sync.groups import run_groups_sync

    db = _unit_session()
    groups = {
        "wrH1": {"chat_id": "wrH1", "name": "get失败群", "owner": "ha", "create_time": 1790000000,
                 "notice": None, "member_list": [
                     {"userid": "ha", "type": 1, "join_time": 100},
                     {"userid": "wmH1", "type": 2, "join_time": 200, "unionid": "oHUnionA003"},
                 ]},
    }
    client = FakeGroupClient6(["ha"], groups)
    t1 = _new_task(db)
    assert run_async(run_groups_sync(db, client, t1.id)) == "success"

    # get 失败（list 正常返回该群）：群不软删、成员不被误判退群
    client.fail_get_chats = {"wrH1"}
    # 同时让成员在 mock 中消失——get 失败时不应基于旧数据误判
    groups["wrH1"]["member_list"] = [{"userid": "ha", "type": 1, "join_time": 100}]
    client.groups = {g["chat_id"]: json.loads(json.dumps(g)) for g in groups.values()}
    t2 = _new_task(db)
    st = run_async(run_groups_sync(db, client, t2.id))
    assert st in ("partial", "failed")
    db.expire_all()
    assert _chats(db)["wrH1"].status == 1, "get 失败的群被误判解散"
    assert _members(db, "wrH1")["wmH1"].status == 1, "get 失败的群成员被误判退群"


# ---------------------------------------------------------------------------
# UNIT-E：外部成员 unionid 加密 + 盲索引复算 + 内部成员恒无
# ---------------------------------------------------------------------------
def unit_unionid_crypto():
    from app.crypto import blind_index, decrypt_sensitive

    from app.sync.groups import run_groups_sync

    db = _unit_session()
    groups = {
        "wrK1": {"chat_id": "wrK1", "name": "加密群", "owner": "ka", "create_time": 1790000000,
                 "notice": None, "member_list": [
                     {"userid": "ka", "type": 1, "join_time": 100},
                     {"userid": "wmK1", "type": 2, "join_time": 200, "unionid": "oKUnionAA0055"},
                 ]},
    }
    client = FakeGroupClient6(["ka"], groups)
    t = _new_task(db)
    assert run_async(run_groups_sync(db, client, t.id)) == "success"
    m_int, m_ext = _members(db, "wrK1")["ka"], _members(db, "wrK1")["wmK1"]
    assert m_int.unionid_enc is None and m_int.unionid_blind is None, "内部成员不应有 unionid"
    assert m_ext.unionid_enc and decrypt_sensitive(m_ext.unionid_enc) == "oKUnionAA0055"
    assert m_ext.unionid_blind == blind_index("oKUnionAA0055"), "盲索引应可独立复算"


# ===========================================================================
# E2E：服务子进程（独立库 + 空闲端口 + mock 企微 base）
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
    log_path = LOG_DIR / "w6_indep_server.log"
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


def seed_all():
    """直插组织 + 客户（M2 交叉：wmW6C1 客户表 unionid 加密同 W6 mock）+ 标签种子。"""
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
    # 客户：wmW6C1 与群成员同一明文 unionid（M2 交叉）；wmW6C2/C3 普通客户
    for euid, name, unionid in [
        ("wmW6C1", "M2交叉客户", U_M2_SHARED),
        ("wmW6C2", "普通客户乙", None),
        ("wmW6C3", "普通客户丙", None),
    ]:
        enc = encrypt_sensitive(unionid) if unionid else None
        blind = blind_index(unionid) if unionid else None
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,type,gender,unionid_enc,unionid_blind,"
            "corp_name,corp_full_name,add_way,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,NULL,?,?,NULL,NULL,1,1,?,'qa',?,'qa',?,0)",
            (euid, name, enc, blind, now, now, now))
    for euid, follower in [("wmW6C1", "qa6_a"), ("wmW6C2", "qa6_a"), ("wmW6C3", "qa6_c")]:
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,wecom_userid,"
            "follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,"
            "(SELECT id FROM wecom_member WHERE wecom_userid=?),?,'0',1,?,NULL,'qa_op','[]',1,?,"
            "'qa',?,'qa',?,0)",
            (euid, euid, follower, follower, now, now, now, now))
    # W5 标签种子（群同步前后行为不变的回归基准）
    _ex(
        "INSERT INTO wecom_corp_tag (tag_id,tag_name,group_id,group_name,tag_type,status,sync_time,"
        "creator,create_time,updater,update_time,deleted) VALUES "
        "('m6T1','M2回归标签','m6g1','M2组',1,1,?,'qa',?,'qa',?,0)", (now, now, now))
    _ex(
        "INSERT INTO wecom_customer_tag (customer_id,tag_id,sync_time) VALUES "
        "((SELECT id FROM wecom_customer WHERE external_userid='wmW6C1'), 'm6T1', ?)", (now,))


def perf_seed():
    """性能数据：1 万群 + 5 万成员（2 万外部带 unionid 加密 + 3 万内部）。"""
    from app.crypto import blind_index, encrypt_sensitive

    now = "2026-11-21 11:00:00"
    from tests._qa_db_hook import qa_execute, qa_executemany
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("mysql"):
        db_url = f"sqlite:///{TEST_DB.as_posix()}"

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=db_url)

    owners = (["qa6_a"] * 5000) + (["qa6_b"] * 3000) + (["qa6_c"] * 2000)
    member_rows = []
    for i in range(10000):
        chat_id = f"wrP{i:06d}"
        _ex(
            "INSERT INTO wecom_group_chat (chat_id,name,owner,owner_member_id,member_count,notice,"
            "create_time,status,sync_time,creator,create_time_audit,updater,update_time,deleted)"
            " VALUES (?,?,?,(SELECT id FROM wecom_member WHERE wecom_userid=?),5,NULL,?,1,?,"
            "'qa',?,'qa',?,0)",
            (chat_id, f"压测群{i}", owners[i], owners[i],
             datetime(2026, 11, 1 + (i % 20), 8, 0, 0).strftime("%Y-%m-%d %H:%M:%S"),
             now, now, now))
        # 2 外部（unionid 加密）+ 3 内部（占位符：chat_id/userid/type/enc/blind/
        # join_time/sync_time/create_time/update_time 共 9 个）
        for j in range(2):
            unionid = f"oM6PerfUnion{i:06d}X{j}"
            member_rows.append((chat_id, f"wmP{i:06d}E{j}", 2,
                                encrypt_sensitive(unionid), blind_index(unionid),
                                now, now, now, now))
        for j in range(3):
            # 内部成员 userid 必须彼此不同（(chat_id, member_userid) 唯一约束）：
            # owner + 两个占位内部 id（行级过滤只看群主列，占位 id 不影响）
            member_rows.append((chat_id, f"intP{i:06d}X{j}", 1, None, None, now, now, now, now))
    qa_executemany(
        "INSERT INTO wecom_group_member (chat_id,member_userid,member_type,unionid_enc,unionid_blind,"
        "join_time,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES (?,?,?,?,?,?,1,?,'qa',?,'qa',?,0)", member_rows, db_url=db_url)


def _wait_task(base: str, task_id: int, token: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = call("GET", f"{SYNC_BASE}/tasks/{task_id}", base, token=token)
        if r.status_code == 200 and r.json()["status"] != "running":
            return r.json()
        time.sleep(0.2)
    raise AssertionError(f"任务 #{task_id} 等待超时")


# ---------------------------------------------------------------------------
# E2E-1：同步 + 详情（身份标注/脱敏/退群置尾）
# ---------------------------------------------------------------------------
def e2e_sync_and_detail(base, mock, toks):
    admin = toks["admin"]
    # 群同步前：标签筛选基准（W5 行为不变 · 前置采样）
    r = call("GET", f"{CUST_BASE}?tag_id=m6T1", base, token=admin)
    tag_before = (r.status_code, r.json()["total"])

    r = call("POST", f"{SYNC_BASE}/groups", base, token=toks["self_a"], json={})
    assert r.status_code == 403, "无 sync:trigger 权限应 403"
    r = call("POST", f"{SYNC_BASE}/groups", base, token=admin, json={})
    assert r.status_code == 200 and r.json()["task_type"] == "groups", f"触发失败: {r.text[:150]}"
    d = _wait_task(base, r.json()["task_id"], admin)
    assert d["status"] == "success", f"群同步应 success: {d.get('remark')}"

    r = call("GET", f"{GROUP_BASE}?page=1&page_size=50", base, token=admin)
    assert r.json()["total"] == 3, f"应 3 群: {r.json()['total']}"
    items = {g["chat_id"]: g for g in r.json()["items"]}
    assert items["wr6A"]["owner"] == "qa6_a" and items["wr6A"]["owner_name"] == "阿六"
    assert items["wr6A"]["member_count"] == 3

    # 详情：身份标注 + unionid 脱敏 + 内部成员恒 None
    r = call("GET", f"{GROUP_BASE}/wr6A", base, token=admin)
    assert r.status_code == 200, r.text[:200]
    g = r.json()
    mems = {m["member_userid"]: m for m in g["members"]}
    assert mems["qa6_a"]["member_type"] == 1 and mems["qa6_a"]["unionid_masked"] is None
    assert mems["wmW6C1"]["member_type"] == 2
    assert mems["wmW6C1"]["unionid_masked"] == "un****0077", \
        f"外部成员 unionid 脱敏异常: {mems['wmW6C1']['unionid_masked']}"
    # 外部成员名称经客户表解析
    assert mems["wmW6C1"]["member_name"] == "M2交叉客户", "外部成员名应经客户表解析"
    # 群同步后：W5 标签筛选行为不变（回归后采样）
    r = call("GET", f"{CUST_BASE}?tag_id=m6T1", base, token=admin)
    tag_after = (r.status_code, r.json()["total"])
    assert tag_after == tag_before, f"群同步影响 W5 标签筛选: {tag_before} -> {tag_after}"


# ---------------------------------------------------------------------------
# E2E-2：多幕语义（豁免/解散/恢复/退群/幂等）
# ---------------------------------------------------------------------------
def e2e_multi_act(base, mock, toks):
    admin = toks["admin"]

    def sync():
        r = call("POST", f"{SYNC_BASE}/groups", base, token=admin, json={})
        assert r.status_code == 200, r.text[:150]
        return _wait_task(base, r.json()["task_id"], admin), r.json()["task_id"]

    # 幕二：wr6B 消失 + qa6_b 批拉取失败（500 毒化 secret）→ wr6B 豁免软删
    orig_wr6b = json.loads(json.dumps(MOCK_GROUPS["wr6B"]))
    mock.drop_group("wr6B")
    mock.fail_owners = {"qa6_b"}
    d, tid = sync()
    assert d["status"] in ("partial", "failed"), f"批失败任务应非 success: {d['status']}"
    assert d["remark"] is None or "POISONW6" not in (d.get("remark") or ""), "remark 泄毒化 secret"
    row = _q("SELECT status FROM wecom_group_chat WHERE chat_id='wr6B'")
    assert row and row[0][0] == 1, "失败批次群主的存量群被误软失效（修复点①E2E 回归）"
    mock.fail_owners = set()

    # 幕三：fail 移除（wr6B 仍消失）→ 真正解散软删
    # 设计口径：解散软删仅作用于群行（status=0），成员行保留历史（不参与快照）
    d, tid = sync()
    assert d["status"] == "success"
    assert _q("SELECT status FROM wecom_group_chat WHERE chat_id='wr6B'")[0][0] == 0
    m = _q("SELECT status FROM wecom_group_member WHERE chat_id='wr6B' AND member_userid='wmW6C1'")
    assert m and m[0][0] == 1, "解散群成员行应保留（历史口径，不软删）"

    # 幕四：wr6B 重现恢复 + wmW6C2 从 wr6A 退群（member_count 刷新 + 他群 wmW6C1 不误伤）
    g = json.loads(json.dumps(orig_wr6b))
    mock.add_group(g)
    gA = json.loads(json.dumps(MOCK_GROUPS["wr6A"]))
    gA["member_list"] = [m for m in gA["member_list"] if m["userid"] != "wmW6C2"]
    mock.groups["wr6A"] = gA
    d, tid = sync()
    assert d["status"] == "success"
    assert _q("SELECT status FROM wecom_group_chat WHERE chat_id='wr6B'")[0][0] == 1, "重现群应恢复"
    assert _q("SELECT member_count FROM wecom_group_chat WHERE chat_id='wr6A'")[0][0] == 2, \
        "退群后 member_count 应刷新"
    assert _q("SELECT status FROM wecom_group_member WHERE chat_id='wr6A' AND "
              "member_userid='wmW6C2'")[0][0] == 0, "退群成员应软删"
    assert _q("SELECT status FROM wecom_group_member WHERE chat_id='wr6B' AND "
              "member_userid='wmW6C1'")[0][0] == 1, "他群同外部成员不应误伤"

    # 幕五：幂等重跑 → 对象日志全 skip + mock get 计数=群数
    n_get = len(mock.get_calls)
    n_list = len(mock.list_calls)
    r = call("POST", f"{SYNC_BASE}/groups", base, token=admin, json={})
    tid = r.json()["task_id"]
    d = _wait_task(base, tid, admin)
    assert d["status"] == "success", d.get("remark")
    logs = _q("SELECT action, status FROM wecom_sync_log WHERE sync_task_id=?", (tid,))
    assert logs and all(a == "skip" and s == 1 for a, s in logs), \
        f"幂等重跑应全 skip: {logs[:6]}"
    assert len(mock.get_calls) == n_get + 3, f"幂等重跑 get 计数异常: {len(mock.get_calls) - n_get}"
    assert len(mock.list_calls) == n_list + 1, f"幂等重跑 list 计数异常: {len(mock.list_calls) - n_list}"


# ---------------------------------------------------------------------------
# E2E-3：行级五档 + DEPT/SUB 语义差异 + 筛选越权
# ---------------------------------------------------------------------------
def e2e_scope_matrix(base, toks):
    def total_of(tok, **params):
        r = call("GET", GROUP_BASE, base, token=tok, params=params)
        assert r.status_code == 200, r.text[:150]
        return r.json()["total"], {g["chat_id"] for g in r.json()["items"]}

    # admin 全量（含压测前置的 3 群）
    t_admin, ids_admin = total_of(toks["admin"], page_size=50)
    assert t_admin == 3 and ids_admin == {"wr6A", "wr6B", "wr6C"}
    # SELF（qa6_a）= 只见自己为群主的 wr6A
    t, ids = total_of(toks["self_a"], page_size=50)
    assert (t, ids) == (1, {"wr6A"}), f"SELF 档异常: {t} {ids}"
    # SUB（dept_scope=30 旗舰店子树含 301 → qa6_a）= wr6A
    t, ids = total_of(toks["sub_mgr"], page_size=50)
    assert (t, ids) == (1, {"wr6A"}), f"SUB 档异常: {t} {ids}"
    # DEPT（store_leader 绑 qa6_c，本部门=总部 1，不含子部门 301/311）= 仅 wr6C
    # —— 与 SUB 语义差异的关键断言：子部门群主(qa6_a)的群对 DEPT 不可见
    t, ids = total_of(toks["dept_c"], page_size=50)
    assert (t, ids) == (1, {"wr6C"}), f"DEPT 档异常（不应含子部门群）: {t} {ids}"
    # wecom_member（qa6_b）= 只见自己为群主的群
    t, ids = total_of(toks["wmem_b"], page_size=50)
    assert (t, ids) == (1, {"wr6B"}), f"wecom_member 档异常: {t} {ids}"

    # 筛选越权：SELF 传他店群主 owner_userid → 空集（行级 AND 筛选，不报错）
    t, ids = total_of(toks["self_a"], owner_userid="qa6_b")
    assert (t, ids) == (0, set()), "owner_userid 越权应空集"
    # SELF 用 keyword 命中他店群名 → 空集
    t, ids = total_of(toks["self_a"], keyword="二组服务群")
    assert (t, ids) == (0, set()), "keyword 越权应空集"
    # admin 正常筛选：keyword 命中
    t, _ = total_of(toks["admin"], keyword="VIP")
    assert t == 1
    # admin member_count 区间 + 时间窗组合
    t, ids = total_of(toks["admin"], member_count_min=2, member_count_max=3,
                      create_time_start="2026-01-01", create_time_end="2027-01-01")
    assert t == 3, f"组合筛选异常: {t}"
    # 详情行级：self_a 看 wr6C → 404；wr6A 成功
    r = call("GET", f"{GROUP_BASE}/wr6C", base, token=toks["self_a"])
    assert r.status_code == 404
    r = call("GET", f"{GROUP_BASE}/wr6A", base, token=toks["self_a"])
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# E2E-4：404 防探测逐字节一致 + 不含 chat_id 回显（工程师修复点②）
# ---------------------------------------------------------------------------
def e2e_404_probe(base, toks):
    # self_a（只见 wr6A）请求 wr6B（存在不可见）vs 不存在 chat_id
    r_inv = call("GET", f"{GROUP_BASE}/wr6B", base, token=toks["self_a"])
    r_nil = call("GET", f"{GROUP_BASE}/wrNOSUCHzz", base, token=toks["self_a"])
    assert r_inv.status_code == 404 and r_nil.status_code == 404
    # 常量消息：两响应逐字节一致，且不含任何 chat_id 回显（修复点②）
    assert r_inv.content == r_nil.content, \
        f"404 响应可区分: {r_inv.text} vs {r_nil.text}"
    for chat_id in ("wr6B", "wrNOSUCHzz"):
        assert chat_id not in r_inv.text and chat_id not in r_nil.text, \
            f"404 消息回显了 chat_id: {r_inv.text}"
    # wecom_member（只见自己群主）同口径
    r_inv = call("GET", f"{GROUP_BASE}/wr6A", base, token=toks["wmem_b"])
    r_nil = call("GET", f"{GROUP_BASE}/wrNOSUCHzz", base, token=toks["wmem_b"])
    assert r_inv.status_code == r_nil.status_code == 404
    assert r_inv.content == r_nil.content and "wr6A" not in r_inv.text
    # 群主越权直接猜 chat_id：DEPT 档请求子部门群
    r_inv = call("GET", f"{GROUP_BASE}/wr6A", base, token=toks["dept_c"])
    r_nil = call("GET", f"{GROUP_BASE}/wrNOSUCHzz", base, token=toks["dept_c"])
    assert r_inv.content == r_nil.content and r_inv.status_code == 404


# ---------------------------------------------------------------------------
# E2E-5：422 参数校验无回显
# ---------------------------------------------------------------------------
def e2e_422_sanitized(base, toks):
    long_kw = "K" * 65
    cases = [
        {"page": "0"},
        {"page_size": "101"},
        {"member_count_min": "-1"},
        {"status": "5"},
        {"create_time_start": "2026-02-30"},
        {"keyword": long_kw},
    ]
    for params in cases:
        r = call("GET", GROUP_BASE, base, token=toks["admin"], params=params)
        assert r.status_code == 422, f"{params} 应 422: {r.status_code} {r.text[:120]}"
        for err in r.json()["detail"]:
            assert set(err.keys()) <= {"type", "loc", "msg"}, f"422 回显: {err.keys()}"
        assert long_kw not in r.text, "422 回显了超长 keyword"


# ---------------------------------------------------------------------------
# E2E-6：性能复测（1 万群 + 5 万成员，五档 3 连发含首跑）
# ---------------------------------------------------------------------------
def e2e_perf(base, toks):
    perf = {}
    perf_seed()
    toks_perf = [
        ("admin", toks["admin"], 10003),
        ("self_a", toks["self_a"], 5001),
        ("sub_mgr", toks["sub_mgr"], 5001),
        ("dept_c", toks["dept_c"], 2001),
        ("wmem_b", toks["wmem_b"], 3001),
    ]
    ok = True
    for name, tok, expected in toks_perf:
        times = []
        total = None
        for _ in range(3):
            t0 = time.perf_counter()
            r = call("GET", f"{GROUP_BASE}?page=1&page_size=20", base, token=tok)
            times.append(time.perf_counter() - t0)
            total = r.json()["total"]
        assert total == expected, f"{name} 可见群数异常: {total} != {expected}"
        perf[name] = (min(times), max(times))
        ok &= max(times) < 2.0
    # 组合筛选抽测（keyword + 成员数区间 + 时间窗）
    t0 = time.perf_counter()
    r = call("GET", f"{GROUP_BASE}?page=1&page_size=20&keyword=压测&member_count_min=4"
                    "&member_count_max=6&create_time_start=2026-11-01&create_time_end=2026-11-30",
             base, token=toks["admin"])
    t_filter = time.perf_counter() - t0
    assert r.status_code == 200 and 0 < r.json()["total"] <= 10003
    ok &= t_filter < 2.0
    perf["filter"] = (t_filter, t_filter)
    if not ok:
        raise AssertionError(f"性能超 2s: {perf}")
    return {k: f"{v[0]:.3f}s" for k, v in perf.items()}


# ---------------------------------------------------------------------------
# E2E-7：M2 交叉场景（W4 客户 × W6 群成员 unionid 一致性 + W4 reveal）
# ---------------------------------------------------------------------------
def e2e_m2_cross(base, toks):
    admin = toks["admin"]
    # 同一 external_userid wmW6C1：客户表与两个群的群成员表盲索引两两相等
    rows = _q(
        "SELECT (SELECT unionid_blind FROM wecom_customer WHERE external_userid='wmW6C1') AS c_blind,"
        " (SELECT unionid_blind FROM wecom_group_member WHERE chat_id='wr6A' AND member_userid='wmW6C1') AS a_blind,"
        " (SELECT unionid_blind FROM wecom_group_member WHERE chat_id='wr6B' AND member_userid='wmW6C1') AS b_blind,"
        " (SELECT unionid_enc FROM wecom_customer WHERE external_userid='wmW6C1') AS c_enc,"
        " (SELECT unionid_enc FROM wecom_group_member WHERE chat_id='wr6A' AND member_userid='wmW6C1') AS a_enc")
    c_blind, a_blind, b_blind, c_enc, a_enc = rows[0]
    assert c_blind and c_blind == a_blind == b_blind, \
        f"W4/W6 同一 unionid 盲索引应相等: {c_blind} {a_blind} {b_blind}"
    assert c_enc and a_enc and c_enc != a_enc, "同明文两表密文应不同（独立 DEK）"
    # W4 reveal 链路数据一致：明文 == M2 共享 unionid
    r = call("POST", f"{CUST_BASE}/wmW6C1/reveal-unionid", base, token=admin, json={})
    assert r.status_code == 200 and r.json()["unionid"] == U_M2_SHARED, \
        f"W4 reveal 与 W6 群成员 unionid 不一致: {r.text[:150]}"
    # 群详情脱敏与客户口径一致
    r = call("GET", f"{GROUP_BASE}/wr6A", base, token=admin)
    mem = [m for m in r.json()["members"] if m["member_userid"] == "wmW6C1"][0]
    r2 = call("GET", f"{CUST_BASE}/wmW6C1", base, token=admin)
    assert mem["unionid_masked"] == r2.json()["unionid_masked"] == "un****0077", \
        "W4/W6 脱敏口径应一致"


# ---------------------------------------------------------------------------
# 前端与安全
# ---------------------------------------------------------------------------
def run_frontend_checks(base):
    html = call("GET", "/static/index.html", base).text
    for key in ('id="page-groups"', 'id="tb-group"', 'id="group-kw"', 'id="group-cur"',
                'id="group-date-start"', 'id="group-date-end"', 'id="group-detail-body"'):
        assert key in html, f"前端缺少群页元素: {key}"
    js = call("GET", "/static/js/admin.js", base).text
    for key in ("loadGroups", "openGroupDetail", "renderGroupDetail", "loadGroupFilterOptions"):
        assert key in js, f"admin.js 缺少群逻辑: {key}"


def run_sec_checks(log_path, mock):
    # ① 客户端 81017 透传（子进程：env 注入 mock base，直连无 owner_filter 的 list）
    code = (
        "import asyncio, os\n"
        "from wecom_client.groupchat import GroupChatClient\n"
        "from wecom_client.contacts import WeComApiError\n"
        f"cli = GroupChatClient(1, 'qa_corp_w6', '{SECRET_CONTACT}')\n"
        "async def main():\n"
        "    try:\n"
        "        await cli.groupchat_list()\n"
        "        raise SystemExit('FAIL_NO_RAISE')\n"
        "    except WeComApiError as exc:\n"
        f"        assert exc.errcode == 81017, exc.errcode\n"
        "        assert 'owner_filter' in (exc.errmsg or ''), exc.errmsg\n"
        "        print('OK')\n"
        "asyncio.run(main())\n"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=str(PROJECT_DIR),
                       capture_output=True, text=True, timeout=60,
                       env={**{k: v for k, v in os.environ.items()
                               if k not in ("SCRM_WECOM_API_BASE",)},
                            "SCRM_WECOM_API_BASE": mock.base})
    assert "OK" in r.stdout, f"81017 透传异常: {r.stdout} {r.stderr[-300:]}"

    # ② 日志/响应零明文（unionid / secret / mock 地址 / mock token）
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    for secret in ALL_PLAINTEXT_UNIONIDS + [SECRET_CONTACT, SECRET_APP, mock.base, MOCK_TOKEN,
                                             "POISONW6"]:
        assert secret not in log_text, f"服务日志泄漏: {secret[:20]}"
    for text, is_reveal_ok in resp_bodies:
        if is_reveal_ok:
            continue
        for secret in ALL_PLAINTEXT_UNIONIDS + [SECRET_CONTACT, SECRET_APP, MOCK_TOKEN,
                                                "POISONW6"]:
            assert secret not in text, f"响应泄漏: {secret[:20]}"
    # ③ DB 文件字节级零明文（含压测外部成员 unionid 样本）
    # MySQL 模式无文件，等价改用 SQL 密文/盲索引一致性检查
    if TEST_DB.exists():
        db_bytes = TEST_DB.read_bytes()
        samples = ALL_PLAINTEXT_UNIONIDS + [f"oM6PerfUnion000042X0", "oKUnionAA0055"]
        for p in samples:
            assert p.encode() not in db_bytes, f"DB 文件含 unionid 明文: {p[:12]}"
    else:
        bad = _q("SELECT COUNT(*) FROM wecom_group_member WHERE "
                 "(unionid_enc IS NULL) <> (unionid_blind IS NULL)")[0][0]
        assert bad == 0, f"群成员密文/盲索引不一致行数: {bad}"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    if TEST_DB.exists():
        TEST_DB.unlink()

    # 确保父进程 DATABASE_URL 已设置（供抽象层直查断言；MySQL 模式下 hook 已注入）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    print("独立 QA（W6 客户群 + M2 交叉）开始 | 独立测试库:", TEST_DB)

    print("\n== UNIT 独立单测（内存库 + 可编程 Fake）==")
    for name, fn in [
        ("U1 引擎 250 群主 3 批（100+100+50 并集=全集 + cursor 多页 5 次调用）",
         unit_250_owners_3_batches),
        ("U2 失败批次豁免三幕（fail 批群主存量群不软失效→fail 移除才软删→恢复）",
         unit_failed_batch_exemption),
        ("U3 成员退群软失效 + member_count 刷新 + 他群同成员不误伤", unit_member_leave),
        ("U4 单群 get 失败：不误判解散、成员不参与快照", unit_get_fail_no_softdelete),
        ("U5 外部成员 unionid 加密 + 盲索引复算 + 内部成员恒无", unit_unionid_crypto),
    ]:
        try:
            fn()
            record("PASS", name)
        except AssertionError as exc:
            record("FAIL", name, str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

    mock = MockWeCom6(["qa6_a", "qa6_b", "qa6_c"], MOCK_GROUPS).start()
    proc, base, log_path = start_server(mock.base)
    perf_summary = {}
    try:
        print(f"\n== E2E 独立端到端（服务 {base}，mock 企微 {mock.base}）==")
        seed_all()
        admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]
        r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token, json={
            "corp_id": "qa_corp_w6", "contact_secret": SECRET_CONTACT,
            "app_secret": SECRET_APP, "agent_id": "1000002",
        })
        assert r.status_code == 200, f"配置保存失败: {r.text[:150]}"
        accounts = [
            ("self_a", PWD_SELF, {"role": "ops_specialist", "wecom_userid": "qa6_a"}),
            ("sub_mgr", PWD_SUB, {"role": "ops_manager", "dept_scope": 30}),
            ("dept_c", PWD_DEPT, {"role": "store_leader", "wecom_userid": "qa6_c"}),
            ("wmem_b", PWD_WMEM, {"role": "wecom_member", "wecom_userid": "qa6_b"}),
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
            ("E1 群同步+详情（身份标注/unionid 脱敏/外部名解析/W5 标签筛选不变）",
             lambda: e2e_sync_and_detail(base, mock, toks)),
            ("E2 多幕语义（豁免→解散→恢复→退群→幂等全 skip + mock 计数）",
             lambda: e2e_multi_act(base, mock, toks)),
            ("E3 行级五档（DEPT 不含子部门群主与 SUB 差异 + 筛选越权空集）",
             lambda: e2e_scope_matrix(base, toks)),
            ("E4 404 防探测逐字节一致且不回显 chat_id（修复点②）",
             lambda: e2e_404_probe(base, toks)),
            ("E5 422 参数校验无回显（6 类非法参数）", lambda: e2e_422_sanitized(base, toks)),
            ("E7 M2 交叉：W4 客户×W6 群成员 unionid 盲索引/reveal/脱敏一致",
             lambda: e2e_m2_cross(base, toks)),
        ]:
            try:
                fn()
                record("PASS", name)
            except AssertionError as exc:
                record("FAIL", name, str(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== PERF 性能复测（1 万群 + 5 万成员，五档各 3 连发含首跑）==")
        try:
            perf_summary = e2e_perf(base, toks)
            record("PASS", f"性能：五档列表 {perf_summary}（组合筛选同口径 ≤2s）")
        except AssertionError as exc:
            record("FAIL", f"性能：{perf_summary}", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "性能复测", f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== FE 前端（群列表/详情）==")
        try:
            run_frontend_checks(base)
            record("PASS", "群列表筛选栏/表格/详情弹窗关键元素与 JS 函数")
        except AssertionError as exc:
            record("FAIL", "群列表筛选栏/表格/详情弹窗关键元素与 JS 函数", str(exc))

        print("\n== SEC 安全验证（81017 透传 + 零明文三面扫描）==")
        try:
            run_sec_checks(log_path, mock)
            record("PASS", "81017 透传文案 / unionid/secret/mock 地址不入日志与响应 / DB 零明文")
        except AssertionError as exc:
            record("FAIL", "81017 透传文案 / unionid/secret/mock 地址不入日志与响应 / DB 零明文", str(exc))
    finally:
        stop_server(proc)
        mock.stop()

    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    lines = ["", "=" * 72, f"独立 QA（W6）测试报告 | 通过 {n_pass} | 失败 {n_fail}", "=" * 72]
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
