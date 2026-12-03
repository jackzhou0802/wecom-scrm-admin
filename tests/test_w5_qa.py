# -*- coding: utf-8 -*-
"""独立 QA 验证脚本：W5 标签库 + 打标签 + 备注（工程师用例之外的补充面）。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w5_qa.py

与工程师 test_w5_tags.py 的差异定位（不做橡皮图章，全部自建场景/自建数据/
自建 mock 企微 HTTP 服务）：

  UNIT-A _flatten_taglist 展平边界：未分组标签直挂 taglist（无 "tag" 键）、
        缺 name 回退 tag_id、非 dict 条目/缺 tag_id 跳过、超长截断（工程师未测）
  UNIT-B 标签同步引擎多幕（内存库 + 可编程 Fake）：改名/消失软删/再现恢复/
        幂等重跑全 skip + **拉取调用计数逐幕核验**；失败路径任务级收敛
  UNIT-C 拉取失败（毒化 errmsg 注入）：任务 failed、remark 脱敏、错误码落库
  E2E-1 未同步回退 + 同步（真 HTTP mock）：列表/类型/分组/关键字筛选、
        规则组 type=3 落库标注、tag_name 解析生效、拉取计数=任务数
  E2E-2 同步多幕语义（mock taglist 编程变更）：改名换组/消失软删/再现恢复/
        幂等重跑（对象日志全 skip + 拉取计数）
  E2E-3 拉取 500 → 任务 failed + remark 含错误码且毒化 secret 被脱敏
  E2E-4 标签管理写回：add/del 调用参数记录断言（group_id/tag_name）、
        非法分组 400、非法 tag_name 422 无回显、规则组删除 400、权限矩阵
        （viewer GET 200/POST 403、wecom_member GET 403、ops_specialist 403）
  E2E-5 打标签核心（攻击面自构）：幂等 0 调用（mock 计数）、三重校验
        顺序（404 防探测→400 无跟进→403 成员越域）、SELF 给自己 200/
        给别人 403、部分失败（未知 id/规则组/已软删 逐项 failed 且不调企微）、
        invalid_tags 逐项失败、错误路由（45009 重试 2 次/40029 不重试 1 次/
        40014 客户端重放 2 次）、3000 上限 400、双空 422 无回显、
        跨任务幂等 0 调用、本地刷新一致、写审计
  E2E-6 备注：500 字边界/501 422、清空、keyword 命中、越权口径同打标
  E2E-7 审计四类写操作落库（操作者=登录用户）
  SEC   SCRM_WECOM_API_BASE 默认值为官方地址、mock 地址/token/secret
        不出现在服务日志、422 无回显、响应无 secret
  FE    标签库页/三弹窗/选择器关键元素与 JS 函数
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
TEST_DB = PROJECT_DIR / "data" / "qa_w5_indep.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w5_indep_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())

import httpx  # noqa: E402

results = []
resp_bodies = []  # (text, is_sensitive_ok) —— is_sensitive_ok=True 的不参与明文扫描

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
SYNC_BASE = "/api/v1/wecom/sync"
CONFIG_BASE = "/api/v1/wecom/config"
CUST_BASE = "/api/v1/wecom/customers"
TAG_BASE = "/api/v1/wecom/tags"

ADMIN_PASSWORD = "QaW5IndepAdmin_Pw"
SECRET_CONTACT = "QaW5IndepContactSecret_9f"
SECRET_APP = "QaW5IndepAppSecret_8e"
CORP_ID = "qa_corp_w5"
MOCK_TOKEN = "mock-qa-w5-token"

# 组织种子（与工程师 W5 用例独立）：部门 local id 1..5
# 1 集团总部 / 20 鹭岛旗舰店(is_store) / 201 鹭岛一组 / 21 鹭岛二店(is_store) / 211 二店一组
SEED_DEPTS = [
    (1, "集团总部", None, 1, 0),
    (20, "鹭岛旗舰店", 1, 2, 1),
    (201, "鹭岛一组", 2, 3, 0),
    (21, "鹭岛二店", 1, 4, 1),
    (211, "二店一组", 4, 5, 0),
]
SEED_MEMBERS = [
    ("qa_lin", "林成员", [201]),
    ("qa_wan", "万成员", [211]),
    ("qa_boss", "总成员", [1]),
]
# (external_userid, name, wecom_userid 跟进)
SEED_CUSTOMERS = [
    ("wmW5A", "鹭客甲", "qa_lin"),      # 已打 qT1
    ("wmW5B", "鹭客乙", "qa_wan"),
    ("wmW5C", "鹭客丙", "qa_lin"),      # + qa_boss 双跟进
    ("wmW5D", "鹭客丁", "qa_wan"),      # 3000 上限专用
]
SEED_FOLLOWS = [
    ("wmW5A", "qa_lin"),
    ("wmW5B", "qa_wan"),
    ("wmW5C", "qa_lin"),
    ("wmW5C", "qa_boss"),
    ("wmW5D", "qa_wan"),
]

# 我方 mock 标签库形态：两分组 + 未分组标签直挂 taglist（工程师 mock 未构造该形态）
TAGLIB_BASE = {
    "errcode": 0,
    "taglist": [
        {"groupid": "qg1", "group_name": "星级", "tag": [
            {"type": 1, "name": "金卡", "tag_id": "qT1"},
            {"type": 1, "name": "银卡", "tag_id": "qT2"},
            {"type": 3, "name": "规则R", "tag_id": "qT9"},
        ]},
        {"groupid": "qg2", "group_name": "来源", "tag": [
            {"type": 1, "name": "门店", "tag_id": "qT3"},
        ]},
        # 未分组标签：无 "tag" 键，自身即标签对象（真实企微形态）
        {"type": 1, "name": "散客", "tag_id": "qT5"},
    ],
}

PWD_SELF = "QaW5IndepSelf_1"
PWD_SUB = "QaW5IndepSub_2"
PWD_VIEWER = "QaW5IndepViewer_4"
PWD_WMEM = "QaW5IndepWmem_5"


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
    resp_bodies.append((r.text, False))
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
# 自建 mock 企微 HTTP 服务（gettoken + 标签四接口，全部可编程）
# ===========================================================================
class MockWeCom5:
    """本地 mock 企微：可编程标签库 + 各接口调用记录 + 失败序列。

    与工程师 mock 的差异：taglist 支持运行时变更（多幕同步）、
    get_corp_tag_list 失败序列、add/del 调用参数记录、invalid_tags 可编程。
    """

    def __init__(self):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.lock = threading.Lock()
        self.taglib = json.loads(json.dumps(TAGLIB_BASE))
        self.next_seq = 500
        # 计数与调用记录
        self.list_calls = 0            # get_corp_tag_list 次数
        self.add_calls = []            # [{group_id, tag_name, order}]
        self.del_calls = []            # [tag_id or group_id]
        self.mark_calls = []           # [(userid, external_userid, add, remove)]
        self.token_requests = 0
        # 可编程失败/注入
        self.list_fail_queue = []      # [(errcode, errmsg)]
        self.add_fail_queue = []
        self.mark_fail_queue = []
        self.mark_invalid = []         # 下一次成功 mark 返回的 invalid_tags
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

            def _body(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(length) or b"{}")

            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path == "/cgi-bin/gettoken":
                    with server.lock:
                        server.token_requests += 1
                    self._send({"errcode": 0, "errmsg": "ok", "access_token": MOCK_TOKEN})
                else:
                    self._send({"errcode": 404, "errmsg": "no such api"})

            def do_POST(self):
                parsed = urlparse(self.path)
                q = parse_qs(parsed.query)
                if q.get("access_token", [""])[0] != MOCK_TOKEN:
                    self._send({"errcode": 40014, "errmsg": "invalid access_token"})
                    return
                body = self._body()
                path = parsed.path
                if path == "/cgi-bin/externalcontact/get_corp_tag_list":
                    with server.lock:
                        server.list_calls += 1
                        if server.list_fail_queue:
                            errcode, errmsg = server.list_fail_queue.pop(0)
                            self._send({"errcode": errcode, "errmsg": errmsg})
                        else:
                            self._send(json.loads(json.dumps(server.taglib)))
                elif path == "/cgi-bin/externalcontact/add_corp_tag":
                    with server.lock:
                        server.add_calls.append({
                            "group_id": body.get("group_id"),
                            "tag_name": body.get("tag_name"),
                            "order": body.get("order"),
                        })
                        if server.add_fail_queue:
                            errcode, errmsg = server.add_fail_queue.pop(0)
                            self._send({"errcode": errcode, "errmsg": errmsg})
                            return
                        server.next_seq += 1
                        new_id = f"qNEW{server.next_seq}"
                        group_id = body.get("group_id")
                        group_name = None
                        for g in server.taglib["taglist"]:
                            if g.get("groupid") == group_id and g.get("tag"):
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
                        target = (tag_ids or group_ids or [None])[0]
                        server.del_calls.append(target)
                        removed = set(tag_ids) | set(group_ids)
                        for g in server.taglib["taglist"]:
                            if g.get("tag"):
                                g["tag"] = [t for t in g["tag"] if t.get("tag_id") not in removed]
                        server.taglib["taglist"] = [
                            t for t in server.taglib["taglist"]
                            if t.get("tag_id") not in removed and t.get("groupid") not in removed
                        ]
                    self._send({"errcode": 0, "errmsg": "deleted"})
                elif path == "/cgi-bin/externalcontact/mark_tag":
                    with server.lock:
                        server.mark_calls.append((
                            body.get("userid"), body.get("external_userid"),
                            tuple(body.get("add_tag") or []), tuple(body.get("remove_tag") or []),
                        ))
                        if server.mark_fail_queue:
                            errcode, errmsg = server.mark_fail_queue.pop(0)
                            self._send({"errcode": errcode, "errmsg": errmsg})
                        elif server.mark_invalid:
                            self._send({"errcode": 0, "errmsg": "ok",
                                        "invalid_tags": list(server.mark_invalid)})
                            server.mark_invalid = []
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

    # ---- 编程接口 ----
    def set_taglist(self, taglist):
        with self.lock:
            self.taglib = {"errcode": 0, "taglist": taglist}

    def n_mark(self):
        with self.lock:
            return len(self.mark_calls)

    def n_list(self):
        with self.lock:
            return self.list_calls


# ===========================================================================
# UNIT-A：_flatten_taglist 展平边界
# ===========================================================================
def unit_flatten_edges():
    from app.sync.tags import _flatten_taglist

    data = {
        "taglist": [
            {"groupid": "g1", "group_name": "组一", "tag": [
                {"type": 1, "name": "甲", "tag_id": "t1"},
                {"type": 3, "name": "规则", "tag_id": "t2"},
                {"name": "缺类型", "tag_id": "t3"},          # type 缺省 → 1
                {"name": "无id", "tag_id": None},            # 缺 tag_id → 跳过
                "not-a-dict",                                  # 非 dict → 跳过
            ]},
            {"type": 1, "name": "未分组直挂", "tag_id": "t4"},  # 未分组形态
            {"type": 1, "tag_id": "t5"},                       # 缺 name → 回退 tag_id
            {"type": 1, "name": "超长" * 40, "tag_id": "t6"},  # 名字超长 → 截断 64
            "junk-string",                                     # taglist 顶层非 dict → 跳过
        ]
    }
    rows = {r["tag_id"]: r for r in _flatten_taglist(data)}
    assert set(rows) == {"t1", "t2", "t3", "t4", "t5", "t6"}, f"展平结果异常: {set(rows)}"
    assert rows["t1"]["group_id"] == "g1" and rows["t1"]["group_name"] == "组一"
    assert rows["t2"]["tag_type"] == 3
    assert rows["t3"]["tag_type"] == 1, "缺省 type 应为 1"
    assert rows["t4"]["group_id"] is None, "未分组直挂应无分组"
    assert rows["t5"]["tag_name"] == "t5", "缺 name 应回退 tag_id"
    assert len(rows["t6"]["tag_name"]) == 64, "超长标签名应截断 64"
    # 空响应不炸
    assert _flatten_taglist({}) == [] and _flatten_taglist({"taglist": None}) == []


# ===========================================================================
# UNIT-B/C：同步引擎多幕 + 失败（内存库 + 可编程 Fake）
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

    task = WeComSyncTask(task_type="tags", trigger_type="manual", status="running",
                         creator="qa", updater="qa")
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


class FakeTagClient:
    def __init__(self, data=None, exc=None):
        self.data = data
        self.exc = exc
        self.calls = 0

    async def get_corp_tag_list(self):
        self.calls += 1
        if self.exc:
            raise self.exc
        return self.data


def _tags(db):
    from sqlalchemy import select

    from app.models import WeComCorpTag

    return {t.tag_id: t for t in db.execute(select(WeComCorpTag)).scalars()}


def _sync_logs(db, task_id):
    from sqlalchemy import select

    from app.models import WeComSyncLog

    return db.execute(
        select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task_id)
    ).scalars().all()


def unit_engine_multi_act():
    from app.sync.tags import run_tags_sync

    db = _unit_session()
    base_list = [
        {"groupid": "ug1", "group_name": "独立组", "tag": [
            {"type": 1, "name": "U1", "tag_id": "qU1"},
            {"type": 1, "name": "U2", "tag_id": "qU2"},
        ]},
        {"type": 1, "name": "U3", "tag_id": "qU3"},
    ]
    client = FakeTagClient({"taglist": base_list})

    # 幕一：初始同步 → 3 insert，拉取 1 次
    t1 = _new_task(db)
    assert run_async(run_tags_sync(db, client, t1.id)) == "success"
    tags = _tags(db)
    assert len(tags) == 3 and all(t.status == 1 for t in tags.values())
    assert client.calls == 1

    # 幕二：qU1 改名、qU2 消失、qU4 新增（换组到 ug1）
    client.data = {"taglist": [
        {"groupid": "ug1", "group_name": "独立组", "tag": [
            {"type": 1, "name": "U1改名", "tag_id": "qU1"},
            {"type": 1, "name": "U4", "tag_id": "qU4"},
        ]},
        {"type": 1, "name": "U3", "tag_id": "qU3"},
    ]}
    t2 = _new_task(db)
    assert run_async(run_tags_sync(db, client, t2.id)) == "success"
    tags = _tags(db)
    assert tags["qU1"].tag_name == "U1改名", "改名未生效"
    assert tags["qU2"].status == 0, "消失标签应软删"
    assert tags["qU4"].status == 1 and tags["qU4"].group_id == "ug1"
    assert tags["qU3"].status == 1
    assert client.calls == 2, "每幕应恰好拉取一次"

    # 幕三：qU2 再现 → 恢复 status=1
    client.data = {"taglist": [
        {"groupid": "ug1", "group_name": "独立组", "tag": [
            {"type": 1, "name": "U1改名", "tag_id": "qU1"},
            {"type": 1, "name": "U2", "tag_id": "qU2"},
            {"type": 1, "name": "U4", "tag_id": "qU4"},
        ]},
        {"type": 1, "name": "U3", "tag_id": "qU3"},
    ]}
    t3 = _new_task(db)
    assert run_async(run_tags_sync(db, client, t3.id)) == "success"
    assert _tags(db)["qU2"].status == 1, "再现标签应恢复 status=1"
    assert client.calls == 3

    # 幕四：幂等重跑 → 对象日志全 skip、拉取 1 次
    t4 = _new_task(db)
    assert run_async(run_tags_sync(db, client, t4.id)) == "success"
    logs = _sync_logs(db, t4.id)
    assert logs and all(lg.action == "skip" and lg.status == 1 for lg in logs), \
        f"幂等重跑应全 skip: {[(lg.object_key, lg.action) for lg in logs]}"
    assert client.calls == 4


def unit_engine_pull_failed():
    from wecom_client.contacts import WeComApiError

    from app.models import WeComSyncTask
    from app.sync.tags import run_tags_sync

    db = _unit_session()
    # 先放一条正常数据，验证失败路径不破坏已有数据
    client_ok = FakeTagClient({"taglist": [{"type": 1, "name": "K1", "tag_id": "qK1"}]})
    t0 = _new_task(db)
    assert run_async(run_tags_sync(db, client_ok, t0.id)) == "success"

    poisoned = "system error, hint: corpsecret=POISONSECRETXYZ access_token=POISONTOKEN"
    client = FakeTagClient(exc=WeComApiError(500, poisoned, "unknown"))
    t1 = _new_task(db)
    assert run_async(run_tags_sync(db, client, t1.id)) == "failed"
    task = db.get(WeComSyncTask, t1.id)
    db.expire_all()
    task = db.get(WeComSyncTask, t1.id)
    assert task.status == "failed"
    assert task.remark and "[500]" in task.remark, f"remark 应含错误码: {task.remark}"
    assert "corpsecret=***" in task.remark and "access_token=***" in task.remark, \
        f"remark 毒化 secret 未脱敏: {task.remark}"
    assert "POISONSECRETXYZ" not in task.remark and "POISONTOKEN" not in task.remark
    # 失败不破坏既有数据
    assert _tags(db)["qK1"].status == 1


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
    log_path = LOG_DIR / "w5_indep_server.log"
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
    for euid, wecom_userid in SEED_FOLLOWS:
        add_time = datetime(2026, 11, 20, 10, 0, 0).strftime("%Y-%m-%d %H:%M:%S")
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,wecom_userid,"
            "follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,"
            "(SELECT id FROM wecom_member WHERE wecom_userid=?),?,'0',1,?,NULL,'qa_op','[]',1,?,"
            "'qa',?,'qa',?,0)",
            (euid, euid, wecom_userid, wecom_userid, add_time, now, now, now))
    # wmW5A 已打 qT1（幂等基准；标签库未同步 → tag_name 解析回退）
    _ex(
        "INSERT INTO wecom_customer_tag (customer_id,tag_id,sync_time) VALUES "
        "((SELECT id FROM wecom_customer WHERE external_userid=?), 'qT1', ?)", ("wmW5A", now))


def _wait_task(base: str, task_id: int, token: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = call("GET", f"{SYNC_BASE}/tasks/{task_id}", base, token=token)
        if r.status_code == 200 and r.json()["status"] != "running":
            return r.json()
        time.sleep(0.2)
    raise AssertionError(f"任务 #{task_id} 等待超时")


def _mk_taglist():
    return json.loads(json.dumps(TAGLIB_BASE))["taglist"]


# ---------------------------------------------------------------------------
# E2E-1：未同步回退 + 同步 + 列表筛选 + 解析
# ---------------------------------------------------------------------------
def e2e_sync_and_list(base, mock, toks):
    admin = toks["admin"]
    # 未同步标签库 → tag_name 回退 None
    r = call("GET", f"{CUST_BASE}/wmW5A", base, token=admin)
    assert r.status_code == 200
    assert r.json()["tags"][0]["tag_id"] == "qT1" and r.json()["tags"][0]["tag_name"] is None, \
        "未同步标签库时 tag_name 应为 None（前端回退 id）"

    # 触发同步（无权限 → 403；admin → success）
    r = call("POST", f"{SYNC_BASE}/tags", base, token=toks["self_lin"], json={})
    assert r.status_code == 403, "无 sync:trigger 权限应 403"
    r = call("POST", f"{SYNC_BASE}/tags", base, token=admin, json={})
    assert r.status_code == 200 and r.json()["task_type"] == "tags", f"触发失败: {r.text[:150]}"
    detail = _wait_task(base, r.json()["task_id"], admin)
    assert detail["status"] == "success", f"标签同步应 success: {detail.get('remark')}"
    assert mock.n_list() == 1, f"同步应恰好拉取一次: {mock.n_list()}"

    # 列表：5 标签（2 分组 4 + 未分组 1）——含未分组直挂形态
    r = call("GET", f"{TAG_BASE}?page=1&page_size=50", base, token=admin)
    assert r.status_code == 200 and r.json()["total"] == 5, f"标签应 5 条: {r.json()['total']}"
    items = {t["tag_id"]: t for t in r.json()["items"]}
    assert items["qT1"]["tag_name"] == "金卡" and items["qT1"]["group_name"] == "星级"
    assert items["qT5"]["group_id"] is None and items["qT5"]["tag_name"] == "散客", \
        "未分组直挂标签解析异常"
    assert items["qT9"]["tag_type"] == 3, "规则组标签应落库且 type=3"
    # 类型/分组/关键字筛选
    r = call("GET", f"{TAG_BASE}?tag_type=3", base, token=admin)
    assert r.json()["total"] == 1 and r.json()["items"][0]["tag_id"] == "qT9"
    r = call("GET", f"{TAG_BASE}?group_id=qg2", base, token=admin)
    assert r.json()["total"] == 1 and r.json()["items"][0]["tag_id"] == "qT3"
    r = call("GET", f"{TAG_BASE}?keyword=星级", base, token=admin)
    assert r.json()["total"] == 3, f"关键字应命中分组名（qT1/qT2/qT9）: {r.json()['total']}"
    r = call("GET", f"{TAG_BASE}?keyword=散客", base, token=admin)
    assert r.json()["total"] == 1

    # 同步后 tag_name 解析生效
    r = call("GET", f"{CUST_BASE}/wmW5A", base, token=admin)
    assert r.json()["tags"][0]["tag_name"] == "金卡", "同步后 tag_name 应解析"


# ---------------------------------------------------------------------------
# E2E-2：同步多幕语义（mock taglist 编程变更）
# ---------------------------------------------------------------------------
def e2e_sync_multi_act(base, mock, toks):
    admin = toks["admin"]

    def sync():
        r = call("POST", f"{SYNC_BASE}/tags", base, token=admin, json={})
        assert r.status_code == 200, r.text[:150]
        return _wait_task(base, r.json()["task_id"], admin)

    # 幕二：qT1 改名、qT3 换组到 qg1、qT2/qT5 消失、qT7 新增
    tl = _mk_taglist()
    tl[0]["tag"][0]["name"] = "钻石卡"
    tl[1]["tag"] = []                       # qT3 离开 qg2
    tl[0]["tag"].append({"type": 1, "name": "门店", "tag_id": "qT3"})
    tl[0]["tag"] = [t for t in tl[0]["tag"] if t["tag_id"] != "qT2"]
    tl = [t for t in tl if t.get("tag_id") != "qT5"]
    tl.append({"type": 1, "name": "新客", "tag_id": "qT7"})
    mock.set_taglist(tl)
    d = sync()
    assert d["status"] == "success"
    rows = {r_[0]: r_ for r_ in _q("SELECT tag_id, tag_name, group_id, status FROM wecom_corp_tag")}
    assert rows["qT1"][1] == "钻石卡", "改名未生效"
    assert rows["qT3"][2] == "qg1", "换组未生效"
    assert rows["qT2"][3] == 0 and rows["qT5"][3] == 0, "消失标签应软删"
    assert rows["qT7"][3] == 1, "新增标签应落库"
    assert mock.n_list() == 2

    # 幕三：qT2 再现（恢复），qT5 仍消失
    tl = _mk_taglist()
    tl[0]["tag"][0]["name"] = "钻石卡"
    tl[0]["tag"].append({"type": 1, "name": "门店", "tag_id": "qT3"})
    tl[0]["tag"] = [t for t in tl[0]["tag"] if t["tag_id"] != "qT2"]
    tl[1]["tag"] = [{"type": 1, "name": "银卡", "tag_id": "qT2"}]  # qT2 换到 qg2 再现
    tl = [t for t in tl if t.get("tag_id") != "qT5"]
    tl.append({"type": 1, "name": "新客", "tag_id": "qT7"})
    mock.set_taglist(tl)
    d = sync()
    assert d["status"] == "success"
    rows = {r_[0]: r_ for r_ in _q("SELECT tag_id, status FROM wecom_corp_tag")}
    assert rows["qT2"][1] == 1, "再现标签应恢复 status=1"
    assert rows["qT5"][1] == 0, "仍消失的标签应保持软删"
    assert mock.n_list() == 3

    # 幕四：幂等重跑（不变更）→ 对象日志全 skip + 拉取恰好 1 次
    task_id = None
    r = call("POST", f"{SYNC_BASE}/tags", base, token=admin, json={})
    task_id = r.json()["task_id"]
    d = _wait_task(base, task_id, admin)
    assert d["status"] == "success", d.get("remark")
    logs = _q("SELECT action, status FROM wecom_sync_log WHERE sync_task_id=?", (task_id,))
    assert logs and all(a == "skip" and s == 1 for a, s in logs), \
        f"幂等重跑应全 skip: {logs}"
    assert mock.n_list() == 4


# ---------------------------------------------------------------------------
# E2E-3：拉取 500 → 任务 failed + remark 脱敏
# ---------------------------------------------------------------------------
def e2e_sync_pull_failed(base, mock, toks):
    admin = toks["admin"]
    mock.list_fail_queue = [(500, "system error, hint: corpsecret=POISONSECRETW5 access_token=XYZW5")]
    r = call("POST", f"{SYNC_BASE}/tags", base, token=admin, json={})
    assert r.status_code == 200
    d = _wait_task(base, r.json()["task_id"], admin)
    assert d["status"] == "failed", f"拉取 500 应 failed: {d}"
    assert d["remark"] and "500" in d["remark"], f"remark 应含错误码: {d.get('remark')}"
    assert "corpsecret=***" in d["remark"], f"remark 毒化 secret 未脱敏: {d['remark']}"
    assert "POISONSECRETW5" not in d["remark"]
    # 恢复 mock（清队列）——既有标签数据不受失败影响
    mock.list_fail_queue = []
    r = call("GET", f"{TAG_BASE}?tag_type=3", base, token=admin)
    assert r.json()["total"] == 1, "失败同步不应破坏既有标签数据"


# ---------------------------------------------------------------------------
# E2E-5：打标签核心（幂等 / 三重校验 / 部分失败 / 错误路由 / 上限 / 422）
# ---------------------------------------------------------------------------
def e2e_mark_tags(base, mock, toks):
    admin, self_lin = toks["admin"], toks["self_lin"]
    # 前置：幕二/三后本地有效 type=1 标签：qT1(钻石卡)/qT2/qT3/qT7；qT9 规则组；qT5 软删

    # ---- 幂等：add 已有 qT1 → 0 次企微调用 ----
    n0 = mock.n_mark()
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=admin,
             json={"wecom_userid": "qa_lin", "add_tag": ["qT1"]})
    assert r.status_code == 200 and r.json()["skipped_count"] == 1, r.text[:200]
    assert mock.n_mark() == n0, "幂等跳过不应调企微"
    # 幂等：remove 未打的 qT7 → 0 次调用
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=admin,
             json={"wecom_userid": "qa_lin", "remove_tag": ["qT7"]})
    assert r.json()["skipped_count"] == 1
    assert mock.n_mark() == n0, "remove 幂等跳过不应调企微"

    # ---- 正常打标 + mock 参数断言 + 本地刷新 ----
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=admin,
             json={"wecom_userid": "qa_lin", "add_tag": ["qT2", "qT7"]})
    assert r.status_code == 200 and r.json()["success_count"] == 2, r.text[:200]
    assert mock.n_mark() == n0 + 1
    with mock.lock:
        uid, euid, adds, removes = mock.mark_calls[-1]
    assert (uid, euid) == ("qa_lin", "wmW5A") and adds == ("qT2", "qT7") and removes == (), \
        f"mark_tag 参数异常: {mock.mark_calls[-1]}"
    r = call("GET", f"{CUST_BASE}/wmW5A", base, token=admin)
    tag_ids = {t["tag_id"] for t in r.json()["tags"]}
    assert tag_ids == {"qT1", "qT2", "qT7"}, f"本地刷新不一致: {tag_ids}"

    # ---- 跨任务幂等：同请求重发 → 全 skipped，0 次企微调用 ----
    n1 = mock.n_mark()
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=admin,
             json={"wecom_userid": "qa_lin", "add_tag": ["qT2", "qT7"]})
    assert r.json()["skipped_count"] == 2 and r.json()["success_count"] == 0
    assert mock.n_mark() == n1, "跨任务幂等不应调企微"

    # ---- remove 成功 + 本地消失 ----
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=admin,
             json={"wecom_userid": "qa_lin", "remove_tag": ["qT7"]})
    assert r.json()["success_count"] == 1
    r = call("GET", f"{CUST_BASE}/wmW5A", base, token=admin)
    assert "qT7" not in {t["tag_id"] for t in r.json()["tags"]}, "remove 后本地应消失"

    # ---- 三重校验顺序 ----
    # ① 客户不可见 → 404（防探测：与不存在 id 响应一致）
    r_inv = call("POST", f"{CUST_BASE}/wmW5B/tags", base, token=self_lin,
                 json={"wecom_userid": "qa_wan", "add_tag": ["qT2"]})
    r_nil = call("POST", f"{CUST_BASE}/wmW5NOSUCH/tags", base, token=self_lin,
                 json={"wecom_userid": "qa_wan", "add_tag": ["qT2"]})
    assert r_inv.status_code == 404 and r_nil.status_code == 404
    assert r_inv.text == r_nil.text.replace("wmW5NOSUCH", "wmW5B"), \
        f"不可见/不存在 404 可区分: {r_inv.text} vs {r_nil.text}"
    # ② 客户可见但 wecom_userid 无有效跟进 → 400
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=self_lin,
             json={"wecom_userid": "qa_wan", "add_tag": ["qT2"]})
    assert r.status_code == 400 and "有效跟进关系" in r.json()["detail"], \
        f"无跟进关系应 400: {r.status_code} {r.text[:150]}"
    # ③ 有跟进但成员不在操作者可见域 → 403（SELF 档给别人的跟进成员）
    r = call("POST", f"{CUST_BASE}/wmW5C/tags", base, token=self_lin,
             json={"wecom_userid": "qa_boss", "add_tag": ["qT2"]})
    assert r.status_code == 403 and "可见域" in r.json()["detail"], \
        f"成员越域应 403: {r.status_code} {r.text[:150]}"
    # ④ SELF 档给自己名下跟进 → 200
    r = call("POST", f"{CUST_BASE}/wmW5C/tags", base, token=self_lin,
             json={"wecom_userid": "qa_lin", "add_tag": ["qT3"]})
    assert r.status_code == 200 and r.json()["success_count"] == 1, \
        f"SELF 给自己名下客户打标应 200: {r.text[:200]}"

    # ---- 部分失败：全无效候选（未知 id / 规则组 / 软删）→ 不调企微 + 逐项 failed + 502 ----
    n2 = mock.n_mark()
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=admin,
             json={"wecom_userid": "qa_lin", "add_tag": ["qTBAD", "qT9", "qT5"]})
    assert r.status_code == 502, f"全无效候选应 502: {r.status_code} {r.text[:200]}"
    body = r.json()
    assert body["failed_count"] == 3 and body["success_count"] == 0
    failed_ids = {item["tag_id"] for item in body["results"] if item["status"] == "failed"}
    assert failed_ids == {"qTBAD", "qT9", "qT5"}, failed_ids
    assert mock.n_mark() == n2, "全无效候选不应调企微"
    # 混合：有效 + 无效 → 有效成功，企微调用只含有效项
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=admin,
             json={"wecom_userid": "qa_lin", "add_tag": ["qT3", "qTBAD2"]})
    body = r.json()
    assert r.status_code == 200 and body["success_count"] == 1 and body["failed_count"] == 1
    assert mock.n_mark() == n2 + 1
    with mock.lock:
        uid, euid, adds, removes = mock.mark_calls[-1]
    assert adds == ("qT3",), f"企微调用应只含有效项: {adds}"
    # 清理 qT3（后续场景复用）
    call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=admin,
         json={"wecom_userid": "qa_lin", "remove_tag": ["qT3"]})

    # ---- invalid_tags：企微返回无效 → 逐项 failed、本地不落 ----
    n3 = mock.n_mark()
    mock.mark_invalid = ["qT1"]
    r = call("POST", f"{CUST_BASE}/wmW5B/tags", base, token=admin,
             json={"wecom_userid": "qa_wan", "add_tag": ["qT1"]})
    body = r.json()
    assert r.status_code == 502 and body["failed_count"] == 1
    assert "invalid_tags" in (body["results"][0].get("errmsg") or "")
    assert mock.n_mark() == n3 + 1
    assert not _q("SELECT 1 FROM wecom_customer_tag ct JOIN wecom_customer c "
                  "ON ct.customer_id=c.id WHERE c.external_userid='wmW5B' AND ct.tag_id='qT1'"), \
        "invalid_tags 失败项不应落本地"

    # ---- 错误路由 45009：rate_limit → 重试一次后成功（调用计数=2）----
    n4 = mock.n_mark()
    mock.mark_fail_queue = [(45009, "api limited")]
    r = call("POST", f"{CUST_BASE}/wmW5B/tags", base, token=admin,
             json={"wecom_userid": "qa_wan", "add_tag": ["qT3"]})
    assert r.status_code == 200 and r.json()["success_count"] == 1, \
        f"45009 重试后应成功: {r.status_code} {r.text[:200]}"
    assert mock.n_mark() == n4 + 2, f"45009 应恰好调用 2 次（重试 1 次）: {mock.n_mark() - n4}"
    # 清理 qT3
    call("POST", f"{CUST_BASE}/wmW5B/tags", base, token=admin,
         json={"wecom_userid": "qa_wan", "remove_tag": ["qT3"]})

    # ---- 错误路由 40029：auth_error → 不重试（计数=1）+ 全失败 502 ----
    n5 = mock.n_mark()
    mock.mark_fail_queue = [(40029, "invalid secret")]
    r = call("POST", f"{CUST_BASE}/wmW5B/tags", base, token=admin,
             json={"wecom_userid": "qa_wan", "add_tag": ["qT2"]})
    assert r.status_code == 502, f"40029 应全失败 502: {r.status_code} {r.text[:200]}"
    body = r.json()
    assert body["failed_count"] == 1 and body["results"][0]["errcode"] == 40029
    assert mock.n_mark() == n5 + 1, f"40029 不应重试: {mock.n_mark() - n5}"
    assert not _q("SELECT 1 FROM wecom_customer_tag ct JOIN wecom_customer c "
                  "ON ct.customer_id=c.id WHERE c.external_userid='wmW5B' AND ct.tag_id='qT2'"), \
        "40029 失败不应落本地"

    # ---- 40014：token 失效 → 客户端重放一次后成功（计数=2）----
    n6 = mock.n_mark()
    mock.mark_fail_queue = [(40014, "invalid access_token")]
    r = call("POST", f"{CUST_BASE}/wmW5B/tags", base, token=admin,
             json={"wecom_userid": "qa_wan", "add_tag": ["qT2"]})
    assert r.status_code == 200 and r.json()["success_count"] == 1, \
        f"40014 重放后应成功: {r.status_code} {r.text[:200]}"
    assert mock.n_mark() == n6 + 2, f"40014 应客户端重放一次（共 2 次调用）: {mock.n_mark() - n6}"

    # ---- 3000 上限：2999 已打 + 2 新增 → 400 ----
    now = "2026-11-21 12:00:00"
    from tests._qa_db_hook import qa_executemany
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("mysql"):
        db_url = f"sqlite:///{TEST_DB.as_posix()}"
    cid = _q("SELECT id FROM wecom_customer WHERE external_userid=?", ("wmW5D",))[0][0]
    qa_executemany(
        "INSERT INTO wecom_customer_tag (customer_id,tag_id,sync_time) VALUES (?,?,?)",
        [(cid, f"qLIMIT{i:04d}", now) for i in range(2999)], db_url=db_url)
    r = call("POST", f"{CUST_BASE}/wmW5D/tags", base, token=admin,
             json={"wecom_userid": "qa_wan", "add_tag": ["qT2", "qT3"]})
    assert r.status_code == 400 and "3000" in r.json()["detail"], \
        f"超上限应 400: {r.status_code} {r.text[:150]}"
    assert mock.n_mark() == n6 + 2, "超上限被拒不应调企微"

    # ---- 双空 422 + 无回显；超长列表 422 ----
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=admin,
             json={"wecom_userid": "qa_lin", "add_tag": [], "remove_tag": []})
    assert r.status_code == 422
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=admin,
             json={"wecom_userid": "qa_lin", "add_tag": ["", "  "], "remove_tag": []})
    assert r.status_code == 422, "空串过滤后全空应 422"
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=admin,
             json={"wecom_userid": "qa_lin", "add_tag": [f"qX{i}" for i in range(101)]})
    assert r.status_code == 422
    for err in r.json()["detail"]:
        assert set(err.keys()) <= {"type", "loc", "msg"}, f"422 回显泄漏: {err.keys()}"
    assert "qX99" not in r.text, "422 回显了请求体内容"

    # ---- 权限：viewer 打标 403 ----
    r = call("POST", f"{CUST_BASE}/wmW5A/tags", base, token=toks["viewer1"],
             json={"wecom_userid": "qa_lin", "add_tag": ["qT2"]})
    assert r.status_code == 403

    # 审计：打标操作审计（成功/失败各落库）
    n_audit = _q("SELECT COUNT(*) FROM system_auth_log WHERE action='customer_mark_tag'")[0][0]
    assert n_audit >= 2, f"打标审计行过少: {n_audit}"


# ---------------------------------------------------------------------------
# E2E-6：本地备注
# ---------------------------------------------------------------------------
def e2e_remark(base, toks):
    admin, self_lin = toks["admin"], toks["self_lin"]
    kw = "鹭岛VIP回访客户"

    # 500 字边界
    r = call("PUT", f"{CUST_BASE}/wmW5A/remark", base, token=admin,
             json={"wecom_userid": "qa_lin", "remark": "备" * 500})
    assert r.status_code == 200, f"500 字应通过: {r.text[:150]}"
    r = call("GET", f"{CUST_BASE}/wmW5A", base, token=admin)
    assert r.json()["local_remark"] == "备" * 500

    # 501 字 → 422 无回显
    r = call("PUT", f"{CUST_BASE}/wmW5A/remark", base, token=admin,
             json={"wecom_userid": "qa_lin", "remark": "备" * 501})
    assert r.status_code == 422
    for err in r.json()["detail"]:
        assert set(err.keys()) <= {"type", "loc", "msg"}
    assert r.text.count("备") == 0, "422 回显了备注内容"

    # keyword 命中备注 + SELF 视角
    r = call("PUT", f"{CUST_BASE}/wmW5A/remark", base, token=self_lin,
             json={"wecom_userid": "qa_lin", "remark": kw})
    assert r.status_code == 200 and r.json()["message"].startswith("本地备注已保存")
    r = call("GET", f"{CUST_BASE}?keyword={kw}", base, token=self_lin)
    assert r.status_code == 200 and any(it["external_userid"] == "wmW5A" for it in r.json()["items"]), \
        "keyword 应命中本地备注"

    # 清空
    r = call("PUT", f"{CUST_BASE}/wmW5A/remark", base, token=self_lin,
             json={"wecom_userid": "qa_lin", "remark": ""})
    assert r.status_code == 200 and "清空" in r.json()["message"]
    r = call("GET", f"{CUST_BASE}/wmW5A", base, token=admin)
    assert r.json()["local_remark"] is None, "清空后应回 None"

    # 越权口径同打标：客户不可见 404（与不存在一致）；成员越域 403
    r_inv = call("PUT", f"{CUST_BASE}/wmW5B/remark", base, token=self_lin,
                 json={"wecom_userid": "qa_wan", "remark": "x"})
    r_nil = call("PUT", f"{CUST_BASE}/wmW5NOSUCH/remark", base, token=self_lin,
                 json={"wecom_userid": "qa_wan", "remark": "x"})
    assert r_inv.status_code == 404 and r_nil.status_code == 404
    assert r_inv.text == r_nil.text.replace("wmW5NOSUCH", "wmW5B")
    r = call("PUT", f"{CUST_BASE}/wmW5C/remark", base, token=self_lin,
             json={"wecom_userid": "qa_boss", "remark": "x"})
    assert r.status_code == 403, "成员越域备注应 403"
    # viewer 无 mark 权限
    r = call("PUT", f"{CUST_BASE}/wmW5A/remark", base, token=toks["viewer1"],
             json={"wecom_userid": "qa_lin", "remark": "x"})
    assert r.status_code == 403
    # 审计
    n = _q("SELECT COUNT(*) FROM system_auth_log WHERE action='customer_remark_edit'")[0][0]
    assert n >= 3, f"备注审计行过少: {n}"


# ---------------------------------------------------------------------------
# E2E-4：标签管理写回（放最后：qT2 删除不影响前序场景）
# ---------------------------------------------------------------------------
def e2e_tag_mgmt(base, mock, toks):
    admin = toks["admin"]
    # 权限矩阵逐格
    r = call("GET", f"{TAG_BASE}", base, token=toks["viewer1"])
    assert r.status_code == 200 and r.json()["total"] >= 5, "viewer 应可读标签库"
    r = call("GET", f"{TAG_BASE}", base, token=toks["wmem1"])
    assert r.status_code == 403, "wecom_member 读标签库应 403"
    for u in ("viewer1", "wmem1", "self_lin"):
        r = call("POST", f"{TAG_BASE}", base, token=toks[u], json={"tag_name": "越权标签"})
        assert r.status_code == 403, f"{u} 新增标签应 403"
    r = call("DELETE", f"{TAG_BASE}/qT1", base, token=toks["self_lin"])
    assert r.status_code == 403, "ops_specialist 删除标签应 403"

    # POST 写回：mock 调用参数断言 + 本地回显
    n_add = len(mock.add_calls)
    r = call("POST", f"{TAG_BASE}", base, token=admin, json={"tag_name": "质检独立标"})
    assert r.status_code == 200, f"新增失败: {r.text[:200]}"
    created = r.json()
    assert created["tag_type"] == 1 and created["tag_name"] == "质检独立标"
    assert len(mock.add_calls) == n_add + 1
    with mock.lock:
        last_add = mock.add_calls[-1]
    assert last_add["tag_name"] == "质检独立标" and last_add["group_id"] is None, \
        f"add_corp_tag 参数异常: {last_add}"
    r = call("GET", f"{TAG_BASE}?keyword=质检独立标", base, token=admin)
    assert r.json()["total"] == 1 and r.json()["items"][0]["tag_id"] == created["tag_id"]

    # 归组创建：group_id=qg2 → 回显 group_name 来源
    r = call("POST", f"{TAG_BASE}", base, token=admin,
             json={"tag_name": "归组质检标", "group_id": "qg2"})
    assert r.status_code == 200 and r.json()["group_name"] == "来源", r.text[:200]
    with mock.lock:
        assert mock.add_calls[-1]["group_id"] == "qg2"

    # 非法分组 → 400
    r = call("POST", f"{TAG_BASE}", base, token=admin,
             json={"tag_name": "无组标签", "group_id": "qgNOPE"})
    assert r.status_code == 400 and "分组不存在" in r.json()["detail"]
    # 非法 tag_name → 422 无回显（1 字 / 65 字）
    for name in ("A", "超" * 65):
        r = call("POST", f"{TAG_BASE}", base, token=admin, json={"tag_name": name})
        assert r.status_code == 422, f"非法 tag_name 应 422: {name[:5]}"
        for err in r.json()["detail"]:
            assert set(err.keys()) <= {"type", "loc", "msg"}
        assert "超" * 60 not in r.text, "422 回显了标签名"

    # DELETE：规则组 400
    r = call("DELETE", f"{TAG_BASE}/qT9", base, token=admin)
    assert r.status_code == 400 and "规则组" in r.json()["detail"]
    # DELETE：正常写回 + 软删
    n_del = len(mock.del_calls)
    r = call("DELETE", f"{TAG_BASE}/qT2", base, token=admin)
    assert r.status_code == 200, f"删除失败: {r.text[:200]}"
    assert len(mock.del_calls) == n_del + 1 and mock.del_calls[-1] == "qT2"
    r = call("GET", f"{TAG_BASE}?status=0", base, token=admin)
    assert any(t["tag_id"] == "qT2" for t in r.json()["items"]), "软删标签应可查"
    r = call("GET", f"{TAG_BASE}?status=1", base, token=admin)
    assert all(t["tag_id"] != "qT2" for t in r.json()["items"]), "有效列表不应含软删标签"
    # DELETE 不存在 → 404
    r = call("DELETE", f"{TAG_BASE}/qNOSUCH", base, token=admin)
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# E2E-7：审计四类写操作
# ---------------------------------------------------------------------------
def e2e_audit(toks):
    rows = _q("SELECT DISTINCT action FROM system_auth_log "
              "WHERE action IN ('tag_create','tag_delete','customer_mark_tag','customer_remark_edit')")
    actions = {r_[0] for r_ in rows}
    assert actions == {"tag_create", "tag_delete", "customer_mark_tag", "customer_remark_edit"}, \
        f"四类写操作审计缺失: {actions}"
    # 操作者=登录用户（self_lin 的打标/备注行）
    n = _q("SELECT COUNT(*) FROM system_auth_log WHERE username='self_lin' "
           "AND action IN ('customer_mark_tag','customer_remark_edit')")[0][0]
    assert n >= 2, f"self_lin 审计行过少: {n}"
    # mark 审计 remark：含客户与成员、不含标签名
    r_ = _q("SELECT remark FROM system_auth_log WHERE action='customer_mark_tag' "
            "AND username='admin' LIMIT 1")
    assert r_ and "wmW5" in (r_[0][0] or ""), "打标审计 remark 应含客户对象"


# ---------------------------------------------------------------------------
# SEC + FE
# ---------------------------------------------------------------------------
def run_sec_checks(log_path, mock):
    # ① SCRM_WECOM_API_BASE 默认值仍为官方地址（独立子进程验证，不带覆盖环境变量）
    code = ("import wecom_client.token as t; "
            f"assert t.WECOM_API_BASE == 'https://qyapi.weixin.qq.com', t.WECOM_API_BASE; "
            "print('OK')")
    r = subprocess.run([sys.executable, "-c", code], cwd=str(PROJECT_DIR),
                       capture_output=True, text=True, timeout=60,
                       env={k: v for k, v in os.environ.items() if k != "SCRM_WECOM_API_BASE"})
    assert "OK" in r.stdout, f"默认 API 基地址异常: {r.stdout} {r.stderr[:200]}"

    # ② mock 地址 / mock token / secret 不出现在服务日志
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    for secret in (mock.base, MOCK_TOKEN, SECRET_CONTACT, SECRET_APP):
        assert secret not in log_text, f"服务日志泄漏: {secret[:24]}"
    # ③ 响应面无 secret
    for text, _ in resp_bodies:
        for secret in (SECRET_CONTACT, SECRET_APP, MOCK_TOKEN):
            assert secret not in text, f"响应泄漏 secret: {secret[:20]}"


def run_frontend_checks(base):
    html = call("GET", "/static/index.html", base).text
    for key in ('id="btn-taglib-sync"', 'id="btn-taglib-new"', 'id="m-newtag"',
                'id="btn-newtag-ok"', 'id="cust-tag"', 'id="m-tag"',
                'id="btn-tag-mark-ok"', 'id="newtag-group"'):
        assert key in html, f"前端缺少标签元素: {key}"
    js = call("GET", "/static/js/admin.js", base).text
    for key in ("loadTagLib", "canWriteTags", "openTagMarkModal", "openRemarkModal",
                "saveRemark", "deleteTag", "fetchTagCandidates"):
        assert key in js, f"admin.js 缺少标签逻辑: {key}"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    if TEST_DB.exists():
        TEST_DB.unlink()

    # 确保父进程 DATABASE_URL 已设置（供抽象层直查断言；MySQL 模式下 hook 已注入）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    print("独立 QA（W5 标签库 + 打标签 + 备注）开始 | 独立测试库:", TEST_DB)

    print("\n== UNIT 独立单测（内存库 + 可编程 Fake）==")
    for name, fn in [
        ("U1 _flatten_taglist 展平边界（未分组直挂/回退/截断/非法跳过）", unit_flatten_edges),
        ("U2 同步引擎多幕（改名/换组/软删/恢复/幂等全 skip + 拉取计数）", unit_engine_multi_act),
        ("U3 拉取失败：任务 failed + remark 脱敏 + 数据不破坏", unit_engine_pull_failed),
    ]:
        try:
            fn()
            record("PASS", name)
        except AssertionError as exc:
            record("FAIL", name, str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

    mock = MockWeCom5().start()
    proc, base, log_path = start_server(mock.base)
    try:
        print(f"\n== E2E 独立端到端（服务 {base}，mock 企微 {mock.base}）==")
        seed_org_and_customers()
        admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]
        # 保存接入配置（指向 mock 企微）
        r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token, json={
            "corp_id": CORP_ID, "contact_secret": SECRET_CONTACT,
            "app_secret": SECRET_APP, "agent_id": "1000002",
        })
        assert r.status_code == 200, f"配置保存失败: {r.text[:150]}"
        accounts = [
            ("self_lin", PWD_SELF, {"role": "ops_specialist", "wecom_userid": "qa_lin"}),
            ("sub_mgr", PWD_SUB, {"role": "ops_manager", "dept_scope": 20}),
            ("viewer1", PWD_VIEWER, {"role": "viewer", "wecom_userid": "qa_wan"}),
            ("wmem1", PWD_WMEM, {"role": "wecom_member", "wecom_userid": "qa_lin"}),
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
            ("E1 标签同步+列表筛选+规则组标注+名称解析回退/生效（拉取计数=任务数）",
             lambda: e2e_sync_and_list(base, mock, toks)),
            ("E2 同步多幕语义（改名换组/消失软删/再现恢复/幂等全 skip）",
             lambda: e2e_sync_multi_act(base, mock, toks)),
            ("E3 拉取 500：任务 failed + remark 含错误码且毒化 secret 脱敏",
             lambda: e2e_sync_pull_failed(base, mock, toks)),
            ("E5 打标签核心（幂等0调用/三重校验/部分失败/错误路由/3000上限/422）",
             lambda: e2e_mark_tags(base, mock, toks)),
            ("E6 本地备注（500 字边界/清空/keyword 命中/越权口径同打标）",
             lambda: e2e_remark(base, toks)),
            ("E4 标签管理写回（add/del 参数断言/非法分组/规则组 400/权限矩阵）",
             lambda: e2e_tag_mgmt(base, mock, toks)),
            ("E7 审计四类写操作落库（操作者=登录用户）", lambda: e2e_audit(toks)),
        ]:
            try:
                fn()
                record("PASS", name)
            except AssertionError as exc:
                record("FAIL", name, str(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== FE 前端（标签库页/三弹窗/选择器）==")
        try:
            run_frontend_checks(base)
            record("PASS", "标签库页/新建弹窗/打标弹窗/备注弹窗/选择器关键元素")
        except AssertionError as exc:
            record("FAIL", "标签库页/新建弹窗/打标弹窗/备注弹窗/选择器关键元素", str(exc))

        print("\n== SEC 安全验证 ==")
        try:
            run_sec_checks(log_path, mock)
            record("PASS", "API base 默认官方地址/mock 地址与 token/secret 不入日志与响应")
        except AssertionError as exc:
            record("FAIL", "API base 默认官方地址/mock 地址与 token/secret 不入日志与响应", str(exc))
    finally:
        stop_server(proc)
        mock.stop()

    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    lines = ["", "=" * 72, f"独立 QA（W5）测试报告 | 通过 {n_pass} | 失败 {n_fail}", "=" * 72]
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
