# -*- coding: utf-8 -*-
"""QA 验证脚本：W1 通讯录同步 + 门店映射（含 mock 单测与端到端）。

运行方式（在 wecom-admin 目录下）::

    python tests/test_wecom_sync.py

脚本自包含、可重复运行：
- 自动生成独立测试库（data/qa_sync_test.db / 单测用内存库），不污染 scrm.db 配置数据
- UNIT：wecom_client 通讯录接口（mock httpx 响应）解析与错误分类；
        同步引擎全流程（mock 客户端：多部门成员 / 快照对比 status=0 / 幂等重跑 / 重试路径）
- E2E：子进程启动服务（空闲端口，KEK 取 ../.kek_test），
        手动触发同步（假凭证）→ 优雅失败并落任务记录（验证错误处理而非崩溃）；
        门店映射维护 / 部门树 / 成员列表 / 日志查询 API 冒烟
- 安全：响应与日志无 secret/token 明文
"""
import asyncio
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

# 环境准备：在导入 app/wecom_client 前注入（重试退避加速 + 测试 KEK + 独立测试库）
KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_sync_test.db"
UNIT_DB_URL = "sqlite://"  # 内存库（StaticPool 单连接）
os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ["SCRM_SYNC_RETRY_BASE"] = "0.05"
os.environ["SCRM_SYNC_RETRY_MAX"] = "2"
# 测试进程内 app.db engine 指向独立测试库（导入期创建，之后单测自建内存库，不触碰 scrm.db）
os.environ.setdefault("DATABASE_URL", "sqlite:///" + TEST_DB.as_posix())

import httpx  # noqa: E402

results = []
resp_bodies = []

# 测试用假 secret（仅用于加密落库与泄漏检查）
SECRET_CONTACT = "QASyncContactSecret_Pq2Wm9Xk"
SECRET_APP = "QASyncAppSecret_Ld8Vn3Rt"
ALL_PLAINTEXTS = [SECRET_CONTACT, SECRET_APP]
CORP_ID = "wwSyncCorpId000002"

SYNC_BASE = "/api/v1/wecom/sync"
CONFIG_BASE = "/api/v1/wecom/config"
AUTH_BASE = "/api/v1/auth"
# W2 鉴权适配：测试服务固定 admin 密码，请求自动携带 Bearer token
ADMIN_PASSWORD = "QaSyncAdminPass_W2"
_tokens = {}  # base -> token


def _ensure_token(base: str) -> str:
    """懒登录取 token（每台测试服务首次 API 调用时登录一次）。"""
    import httpx as _hx

    if base not in _tokens:
        r = _hx.post(
            f"{base}{AUTH_BASE}/login",
            json={"username": "admin", "password": ADMIN_PASSWORD},
            timeout=30,
        )
        resp_bodies.append(r.text)
        assert r.status_code == 200, f"测试登录失败: {r.status_code} {r.text[:120]}"
        _tokens[base] = r.json()["token"]
    return _tokens[base]


def record(status: str, name: str, msg: str = "") -> None:
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def run_async(coro):
    return asyncio.run(coro)


# ===========================================================================
# UNIT-A：ContactsClient（mock httpx 响应，不依赖真实凭证/外网）
# ===========================================================================
class StubResponse:
    def __init__(self, data: dict):
        self._data = data

    def json(self) -> dict:
        return self._data


class StubHttpClient:
    """按序返回预置响应或抛预置异常的假 http client。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    async def get(self, url, params=None, timeout=None):
        self.requests.append((url, dict(params or {})))
        if not self.responses:
            raise AssertionError("StubHttpClient 响应队列已耗尽")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return StubResponse(item)


class StubTokenStore:
    """恒定返回假 token 的假 TokenStore（记录 invalidate 调用）。"""

    def __init__(self):
        self.calls = 0
        self.invalidated = []

    async def get_valid_token(self, config_id, scope, corp_id, corp_secret):
        self.calls += 1
        from wecom_client.token import TokenResult

        return TokenResult(
            success=True, errcode=0, errmsg="ok", error_type="success",
            elapsed_ms=0, access_token="FAKE_UNIT_TOKEN",
        )

    def invalidate(self, config_id, scope=None):
        self.invalidated.append((config_id, scope))

    def invalidate_all(self):
        self.invalidated.append("ALL")


def _make_client(responses):
    from wecom_client.contacts import ContactsClient

    store = StubTokenStore()
    http = StubHttpClient(responses)
    client = ContactsClient(1, CORP_ID, SECRET_APP, http_client=http, store=store)
    return client, store, http


def unit_contacts_client():
    from wecom_client.contacts import WeComApiError, sanitize_errmsg

    # 1. department/list 解析
    client, store, http = _make_client([{"errcode": 0, "department": [
        {"id": 1, "name": "总部", "parentid": 0, "order": 1},
        {"id": 10, "name": "成都宝悦", "parentid": 1, "order": 2},
    ]}])
    depts = run_async(client.list_departments())
    assert len(depts) == 2 and depts[1]["id"] == 10, "部门解析错误"
    assert store.calls == 1, "token 应只获取一次"
    assert http.requests[0][1]["access_token"] == "FAKE_UNIT_TOKEN", "请求应携带 token"

    # 2. 授权类错误（40013）→ auth_error 且不可重试
    client, _, _ = _make_client([{"errcode": 40013, "errmsg": "invalid corpid"}])
    try:
        run_async(client.list_departments())
        raise AssertionError("40013 应抛 WeComApiError")
    except WeComApiError as exc:
        assert exc.error_type == "auth_error" and not exc.retriable, f"40013 分类错误: {exc.error_type}"
        assert exc.errcode == 40013

    # 3. token 失效（40014）→ 失效缓存并重放一次成功
    client, store, http = _make_client([
        {"errcode": 40014, "errmsg": "invalid access_token"},
        {"errcode": 0, "department": [{"id": 1, "name": "总部"}]},
    ])
    depts = run_async(client.list_departments())
    assert depts and depts[0]["id"] == 1, "token 失效重放结果错误"
    assert store.invalidated == [(1, "app")], f"应失效 app scope 缓存: {store.invalidated}"
    assert len(http.requests) == 2, "应重放一次"

    # 4. 网络异常（连接失败）→ network_error 且可重试
    client, _, _ = _make_client([httpx.ConnectError("connection refused")])
    try:
        run_async(client.list_departments())
        raise AssertionError("网络异常应抛 WeComApiError")
    except WeComApiError as exc:
        assert exc.error_type == "network_error" and exc.retriable
        assert SECRET_APP not in (exc.errmsg or ""), "网络错误信息泄露 secret"

    # 5. 频控（45009）→ rate_limit 且可重试
    client, _, _ = _make_client([{"errcode": 45009, "errmsg": "api freq out of limit"}])
    try:
        run_async(client.list_departments())
        raise AssertionError("45009 应抛 WeComApiError")
    except WeComApiError as exc:
        assert exc.error_type == "rate_limit" and exc.retriable

    # 6. 错误信息脱敏
    raw = "access_token=AbCdEf123 token invalid & corpsecret=xyzSECRET"
    masked = sanitize_errmsg(raw)
    assert "AbCdEf123" not in masked and "xyzSECRET" not in masked, "脱敏未生效"
    assert "access_token=***" in masked and "corpsecret=***" in masked

    # 7. user/list 参数正确（department_id + fetch_child=0）
    client, _, http = _make_client([{"errcode": 0, "userlist": [
        {"userid": "zhangsan", "name": "张三", "department": [1, 10]},
    ]}])
    users = run_async(client.list_dept_user_detail(10))
    assert users and users[0]["userid"] == "zhangsan", "成员解析错误"
    assert http.requests[0][1]["department_id"] == 10 and http.requests[0][1]["fetch_child"] == 0

    # 8. 响应非 JSON → network_error
    class BadJsonResponse:
        def json(self):
            raise ValueError("not json")

    class BadJsonClient(StubHttpClient):
        async def get(self, url, params=None, timeout=None):
            return BadJsonResponse()

    from wecom_client.contacts import ContactsClient as CC

    client = CC(1, CORP_ID, SECRET_APP, http_client=BadJsonClient([]), store=StubTokenStore())
    try:
        run_async(client.list_departments())
        raise AssertionError("非 JSON 应抛 WeComApiError")
    except WeComApiError as exc:
        assert exc.error_type == "network_error"

    # 9. call_with_retry：可重试错误退避后成功；不可重试直接抛
    from app.sync.retry import call_with_retry
    from wecom_client.contacts import WeComApiError as E

    state = {"n": 0}

    async def flaky():
        state["n"] += 1
        if state["n"] == 1:
            raise E(45009, "api freq out of limit", "rate_limit")
        return "ok"

    assert run_async(call_with_retry(flaky, base_delay=0.01)) == "ok", "重试后应成功"
    assert state["n"] == 2

    async def always_auth_fail():
        raise E(40013, "invalid corpid", "auth_error")

    t0 = time.perf_counter()
    try:
        run_async(call_with_retry(always_auth_fail, base_delay=1.0))
        raise AssertionError("auth_error 不应重试")
    except E as exc:
        assert exc.errcode == 40013
    assert time.perf_counter() - t0 < 0.5, "不可重试错误不应产生退避等待"


# ===========================================================================
# UNIT-B：同步引擎全流程（mock 客户端 + 独立内存库）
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


class FakeContactsClient:
    """同步引擎用假通讯录客户端（可注入失败场景）。"""

    def __init__(self, depts, dept_users, fail_once_dept=None, auth_fail_dept=None):
        self.depts = depts
        self.dept_users = dept_users
        self.fail_once_dept = fail_once_dept
        self.auth_fail_dept = auth_fail_dept
        self._failed_once = set()

    async def list_departments(self):
        return self.depts

    async def list_dept_user_detail(self, dept_id):
        if self.auth_fail_dept is not None and dept_id == self.auth_fail_dept:
            from wecom_client.contacts import WeComApiError

            raise WeComApiError(40029, "invalid code", "auth_error")
        if self.fail_once_dept is not None and dept_id == self.fail_once_dept and dept_id not in self._failed_once:
            self._failed_once.add(dept_id)
            from wecom_client.contacts import WeComApiError

            raise WeComApiError(45009, "api freq out of limit", "rate_limit")
        return self.dept_users.get(dept_id, [])


FAKE_DEPTS = [
    {"id": 1, "name": "总部", "parentid": 0, "order": 1},
    {"id": 10, "name": "成都宝悦", "parentid": 1, "order": 2},
    {"id": 11, "name": "成都宝创", "parentid": 1, "order": 3},
]
FAKE_USERS = {
    1: [{"userid": "zhangsan", "name": "张三", "department": [1, 10],
         "is_leader_in_dept": [10], "position": "销售", "status": 1, "main_department": 10}],
    10: [{"userid": "zhangsan", "name": "张三", "department": [1, 10],
          "is_leader_in_dept": [10], "position": "销售", "status": 1, "main_department": 10}],
    11: [{"userid": "lisi", "name": "李四", "department": [11],
          "is_leader_in_dept": [], "position": "顾问", "status": 5, "main_department": 11}],
}


def _seed_stale(db):
    """预置本地脏数据：企微侧已删除的部门 99 与成员 wangwu（验证快照对比）。"""
    from datetime import datetime

    from app.models import WeComDepartment, WeComMember, WeComMemberDept

    stale_dept = WeComDepartment(wecom_dept_id=99, name="已删除部门", status=1,
                                 sync_time=datetime.now(), creator="t", updater="t")
    db.add(stale_dept)
    db.flush()
    stale_member = WeComMember(wecom_userid="wangwu", name="王五", status=1,
                               sync_time=datetime.now(), creator="t", updater="t")
    db.add(stale_member)
    db.flush()
    db.add(WeComMemberDept(member_id=stale_member.id, department_id=stale_dept.id))
    db.commit()


def unit_sync_engine():
    from sqlalchemy import func, select

    from app.models import (
        WeComDepartment, WeComMember, WeComMemberDept, WeComSyncLog, WeComSyncTask,
    )
    from app.sync.contacts import run_contacts_sync

    db = _unit_session()
    _seed_stale(db)

    # ---- 第一次全量：含重试路径（部门 10 首次 45009）----
    client = FakeContactsClient(FAKE_DEPTS, FAKE_USERS, fail_once_dept=10)
    task = WeComSyncTask(task_type="contact", trigger_type="manual", status="running",
                         start_time=None, creator="t", updater="t")
    db.add(task)
    db.commit()
    db.refresh(task)

    status = run_async(run_contacts_sync(db, client, task.id))
    db.expire_all()
    task = db.get(WeComSyncTask, task.id)

    # 任务统计：3 部门 + 2 成员 + 1 失效部门 + 1 失效成员 = 7，全部成功
    assert status == "success", f"任务状态异常: {status}"
    assert task.total == 7, f"total 应为 7: {task.total}"
    assert task.success == 7 and task.fail == 0, f"统计异常: {task.success}/{task.fail}"

    # 部门校验
    depts = {d.wecom_dept_id: d for d in db.execute(select(WeComDepartment)).scalars()}
    assert len(depts) == 4, f"部门行数异常（含失效 99）: {len(depts)}"
    assert depts[99].status == 0, "快照对比未标记失效部门"
    assert depts[10].parent_id == depts[1].id, "本地父 id 解析错误"
    assert depts[1].parent_id is None, "根部门 parent 应为 None"
    # 门店映射字段不被同步覆盖
    assert depts[10].is_store == 0 and depts[10].store_name is None

    # 成员校验（多部门 / 离职映射 / 主部门）
    members = {m.wecom_userid: m for m in db.execute(select(WeComMember)).scalars()}
    assert len(members) == 3, f"成员行数异常（含失效 wangwu）: {len(members)}"
    assert members["zhangsan"].is_leader == 1 and members["zhangsan"].department_id == depts[10].id
    assert members["lisi"].status == 0, "企微 status=5（退出企业）应映射为离职 0"
    assert members["wangwu"].status == 0, "快照对比未标记失效成员"
    zhang_rels = db.execute(
        select(WeComMemberDept).where(WeComMemberDept.member_id == members["zhangsan"].id)
    ).scalars().all()
    assert len(zhang_rels) == 2, f"多部门成员关系应为 2 条: {len(zhang_rels)}"
    wang_rel_cnt = db.execute(
        select(func.count()).select_from(WeComMemberDept).where(
            WeComMemberDept.member_id == members["wangwu"].id)
    ).scalar()
    assert wang_rel_cnt == 1, "失效成员的历史关系保留（软失效不删关系）"

    # 日志校验：insert/update/delete 动作与对象键
    logs = db.execute(
        select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task.id)
    ).scalars().all()
    assert len(logs) == 7, f"对象级日志应为 7 条: {len(logs)}"
    actions = {(l.object_type, str(l.object_key), l.action) for l in logs}
    assert ("department", "99", "delete") in actions, "缺少部门失效日志"
    assert ("member", "wangwu", "delete") in actions, "缺少成员失效日志"
    assert ("member", "zhangsan", "insert") in actions
    assert all(l.status == 1 for l in logs), "不应有失败日志"

    # ---- 第二次全量：幂等（无新增/重复，动作 skip）----
    client2 = FakeContactsClient(FAKE_DEPTS, FAKE_USERS)
    task2 = WeComSyncTask(task_type="contact", trigger_type="manual", status="running",
                          creator="t", updater="t")
    db.add(task2)
    db.commit()
    db.refresh(task2)
    status2 = run_async(run_contacts_sync(db, client2, task2.id))
    db.expire_all()
    task2 = db.get(WeComSyncTask, task2.id)
    assert status2 == "success"
    assert task2.total == 5 and task2.success == 5, f"第二次统计异常: {task2.total}/{task2.success}"
    dept_cnt = db.execute(select(func.count()).select_from(WeComDepartment)).scalar()
    member_cnt = db.execute(select(func.count()).select_from(WeComMember)).scalar()
    rel_cnt = db.execute(select(func.count()).select_from(WeComMemberDept)).scalar()
    assert dept_cnt == 4 and member_cnt == 3, "幂等失败：重复插入"
    logs2 = db.execute(
        select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task2.id)
    ).scalars().all()
    actions2 = {l.action for l in logs2}
    assert actions2 == {"skip"}, f"重跑动作应全部为 skip: {actions2}"
    # 关系幂等：张三 2 条 + 李四 1 条 + 王五（软失效，历史关系保留）1 条 = 4
    assert rel_cnt == 4, f"成员关系幂等失败: {rel_cnt}"

    # ---- 授权类单部门失败：不阻塞整体，任务 partial ----
    db2 = _unit_session()
    client3 = FakeContactsClient(FAKE_DEPTS, FAKE_USERS, auth_fail_dept=10)
    task3 = WeComSyncTask(task_type="contact", trigger_type="manual", status="running",
                          creator="t", updater="t")
    db2.add(task3)
    db2.commit()
    db2.refresh(task3)
    status3 = run_async(run_contacts_sync(db2, client3, task3.id))
    task3 = db2.get(WeComSyncTask, task3.id)
    assert status3 == "partial", f"单部门失败应为 partial: {status3}"
    assert task3.fail == 1, f"应有 1 个失败对象: {task3.fail}"
    fail_logs = db2.execute(
        select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task3.id, WeComSyncLog.status == 0)
    ).scalars().all()
    assert len(fail_logs) == 1 and fail_logs[0].error_code == "40029", "失败日志应含错误码"

    # ---- 部门树拉取整体失败（授权类）→ 任务直接 failed ----
    class AuthFailClient:
        async def list_departments(self):
            from wecom_client.contacts import WeComApiError

            raise WeComApiError(40013, "invalid corpid", "auth_error")

        async def list_dept_user_detail(self, dept_id):
            return []

    db3 = _unit_session()
    task4 = WeComSyncTask(task_type="contact", trigger_type="manual", status="running",
                          creator="t", updater="t")
    db3.add(task4)
    db3.commit()
    db3.refresh(task4)
    status4 = run_async(run_contacts_sync(db3, AuthFailClient(), task4.id))
    db3.expire_all()
    task4 = db3.get(WeComSyncTask, task4.id)
    assert status4 == "failed", f"授权失败应任务 failed: {status4}"
    assert task4.remark and "40013" in task4.remark, f"任务 remark 应含错误码: {task4.remark}"
    assert SECRET_APP not in (task4.remark or ""), "任务 remark 泄露 secret"


# ===========================================================================
# E2E：服务子进程冒烟（独立测试库 + 空闲端口，不影响 8300）
# ===========================================================================
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _external_ok() -> bool:
    try:
        with socket.create_connection(("qyapi.weixin.qq.com", 443), timeout=5):
            return True
    except OSError:
        return False


def call(method: str, path: str, base: str, **kw):
    headers = kw.pop("headers", {})
    # W2 鉴权适配：业务 API 自动携带 Bearer token
    if path.startswith("/api/") and not path.startswith(f"{AUTH_BASE}/login"):
        headers.setdefault("Authorization", f"Bearer {_ensure_token(base)}")
    r = httpx.request(method, f"{base}{path}", timeout=kw.pop("timeout", 30),
                      headers=headers, **kw)
    resp_bodies.append(r.text)
    return r


def _wait_task_done(base: str, task_id: int, timeout: float = 150.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = call("GET", f"{SYNC_BASE}/tasks/{task_id}", base)
        if r.status_code == 200:
            data = r.json()
            if data["status"] != "running":
                return data
        time.sleep(1.0)
    raise AssertionError(f"任务 #{task_id} 在 {timeout}s 内未结束")


def run_e2e(base: str, has_external: bool):
    # ---- E2E-1: 无配置触发 → 400 ----
    r = call("POST", f"{SYNC_BASE}/contacts", base, json={})
    assert r.status_code == 400, f"无配置触发应 400: {r.status_code} {r.text}"

    # ---- E2E-2: 保存假凭证配置（复用既有配置 API）----
    r = call("POST", f"{CONFIG_BASE}/", base, json={
        "corp_id": CORP_ID, "contact_secret": SECRET_CONTACT,
        "app_secret": SECRET_APP, "agent_id": "1000002",
    })
    assert r.status_code == 200, f"配置保存失败: {r.text}"

    # ---- E2E-3: 手动触发通讯录同步（后台执行，立即返回 task_id）----
    r = call("POST", f"{SYNC_BASE}/contacts", base, json={})
    assert r.status_code == 200, f"触发失败: {r.text}"
    trig = r.json()
    task_id = trig["task_id"]
    assert trig["status"] == "running" and trig["task_type"] == "contact"

    # ---- E2E-4: 轮询至任务结束：假凭证 → 优雅失败（非崩溃），错误码落任务 ----
    detail = _wait_task_done(base, task_id)
    assert detail["status"] == "failed", f"假凭证任务应为 failed: {detail['status']}"
    remark = detail.get("remark") or ""
    assert "[" in remark, f"remark 应含错误码标记: {remark}"
    for p in ALL_PLAINTEXTS:
        assert p not in remark, "任务 remark 泄露 secret"
    if has_external:
        assert any(code in remark for code in ("40013", "40001", "40056")), \
            f"外网可达时 remark 应含授权类 errcode: {remark}"

    # ---- E2E-5: 任务列表 / 日志 ----
    r = call("GET", f"{SYNC_BASE}/tasks?page=1&page_size=10&task_type=contact", base)
    assert r.status_code == 200
    tl = r.json()
    assert tl["total"] >= 1 and tl["items"][0]["id"] == task_id
    assert tl["items"][0]["elapsed_seconds"] is not None
    r = call("GET", f"{SYNC_BASE}/logs?task_id={task_id}", base)
    assert r.status_code == 200
    logs = r.json()
    assert logs["total"] >= 1, "失败任务应有日志"
    for lg in logs["items"]:
        for p in ALL_PLAINTEXTS:
            assert p not in (lg.get("error_msg") or ""), "日志泄露 secret"
    # 筛选：不存在的类型 → 空列表
    r = call("GET", f"{SYNC_BASE}/tasks?task_type=customer", base)
    assert r.status_code == 200 and r.json()["total"] == 0
    # 404：不存在任务
    r = call("GET", f"{SYNC_BASE}/tasks/999999", base)
    assert r.status_code == 404

    # ---- E2E-6: 空部门时映射维护 → 404 ----
    r = call("GET", f"{SYNC_BASE}/departments", base)
    assert r.status_code == 200 and r.json()["items"] == []
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": 999, "is_store": True, "store_name": "不存在"})
    assert r.status_code == 404, f"不存在部门应 404: {r.status_code}"

    # ---- E2E-7: 直插部门/成员数据（模拟一次成功同步的结果）----
    from tests._qa_db_hook import qa_execute, qa_executemany
    now = "2026-11-21 10:00:00"
    # 使用抽象层，sqlite/mysql 双兼容
    qa_execute(
        "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,order_no,"
        "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES (1,'总部',NULL,NULL,1,0,NULL,1,?, 'admin',?,'admin',?,0)", (now, now, now))
    qa_execute(
        "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,order_no,"
        "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES (10,'成都宝悦',1,1,2,0,NULL,1,?, 'admin',?,'admin',?,0)", (now, now, now))
    qa_execute(
        "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,order_no,"
        "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES (11,'成都宝创',1,1,3,0,NULL,1,?, 'admin',?,'admin',?,0)", (now, now, now))
    qa_execute(
        "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,is_leader,"
        "status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES ('zhangsan','张三','13812345678',2,'销售',1,1,?, 'admin',?,'admin',?,0)",
        (now, now, now))
    qa_execute(
        "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,is_leader,"
        "status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES ('lisi','李四',NULL,3,'顾问',0,1,?, 'admin',?,'admin',?,0)", (now, now, now))
    qa_execute(
        "INSERT INTO wecom_member_dept (member_id,department_id) VALUES (1,2),(1,1),(2,3)")

    # 部门树（含层级与成员数）
    r = call("GET", f"{SYNC_BASE}/departments", base)
    assert r.status_code == 200
    tree = r.json()["items"]
    assert len(tree) == 1 and tree[0]["wecom_dept_id"] == 1, "部门树根节点错误"
    assert len(tree[0]["children"]) == 2, "子部门层级错误"
    child10 = [c for c in tree[0]["children"] if c["wecom_dept_id"] == 10][0]
    assert child10["member_count"] == 1, "成员数统计错误"

    # 门店映射维护：开启 + 默认名
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": child10["id"], "is_store": True, "store_name": None})
    assert r.status_code == 200, f"门店映射失败: {r.text}"
    upd = r.json()
    assert upd["is_store"] == 1 and upd["store_name"] == "成都宝悦", "开启门店时名称应默认取部门名"

    # 映射列表查询
    r = call("GET", f"{SYNC_BASE}/departments/store-mapping", base)
    assert r.status_code == 200
    items = {it["wecom_dept_id"]: it for it in r.json()["items"]}
    assert items[10]["is_store"] == 1 and items[10]["store_name"] == "成都宝悦"

    # 改名
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": child10["id"], "is_store": True, "store_name": "宝悦4S店"})
    assert r.status_code == 200 and r.json()["store_name"] == "宝悦4S店"

    # 关闭 → 清空门店名
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": child10["id"], "is_store": False})
    assert r.status_code == 200
    assert r.json()["is_store"] == 0 and r.json()["store_name"] is None, "关闭门店应清空名称"

    # 参数校验：422 不回显（全局处理器生效）
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": "abc", "is_store": True})
    assert r.status_code == 422 and "input" not in r.text and '"ctx"' not in r.text

    # ---- E2E-8: 成员分页 / 筛选 / 脱敏 ----
    r = call("GET", f"{SYNC_BASE}/members?page=1&page_size=10", base)
    assert r.status_code == 200
    ml = r.json()
    assert ml["total"] == 2, f"成员总数错误: {ml['total']}"
    zhang = [m for m in ml["items"] if m["wecom_userid"] == "zhangsan"][0]
    assert zhang["mobile_masked"] == "138****5678", f"手机号脱敏错误: {zhang['mobile_masked']}"
    assert zhang["mobile_masked"] != "13812345678", "手机号明文泄露"
    assert len(zhang["department_names"]) == 2, "部门名列表错误"

    r = call("GET", f"{SYNC_BASE}/members?keyword=张", base)
    assert r.json()["total"] == 1
    r = call("GET", f"{SYNC_BASE}/members?department_id={child10['id']}", base)
    assert r.json()["total"] == 1, "部门筛选（多部门归属）错误"
    r = call("GET", f"{SYNC_BASE}/members?status=0", base)
    assert r.json()["total"] == 0

    # ---- E2E-9: 前端管理壳 ----
    r = call("GET", "/static/index.html", base)
    assert r.status_code == 200 and "utf-8" in r.headers.get("content-type", "").lower()
    html = r.text
    for key in ['id="page-dept"', 'id="page-sync"', 'id="page-config"',
                'id="tb-dept"', 'id="tb-synctask"', 'id="tb-member"',
                'id="m-storemap"', 'id="m-synclog"', 'id="iconbar"']:
        assert key in html, f"管理壳缺少关键元素: {key}"
    assert 'SYNC_API = "/api/v1/wecom/sync"' in html or "js/admin.js" in html
    for p in ALL_PLAINTEXTS:
        assert p not in html
    # 静态资源
    for asset in ("/static/css/admin.css", "/static/js/admin.js", "/static/js/config-page.js"):
        r = call("GET", asset, base)
        assert r.status_code == 200, f"静态资源缺失: {asset}"
    # 旧配置页仍可直达（向后兼容）
    r = call("GET", "/static/config.html", base)
    assert r.status_code == 200


def _sec_responses_clean():
    joined = "\n".join(resp_bodies)
    for p in ALL_PLAINTEXTS:
        assert p not in joined, f"API 响应出现明文 secret: {p[:8]}***"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    if TEST_DB.exists():
        TEST_DB.unlink()
    has_external = _external_ok()
    print(f"QA（W1 通讯录同步）开始 | 外网企微 API: {'可达' if has_external else '不可达'}")
    print(f"测试库: {TEST_DB}")

    print("\n== UNIT-A ContactsClient（mock httpx）==")
    try:
        unit_contacts_client()
        record("PASS", "通讯录客户端：解析/token失效重放/错误分类/脱敏/重试策略")
    except AssertionError as exc:
        record("FAIL", "通讯录客户端：解析/token失效重放/错误分类/脱敏/重试策略", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "通讯录客户端：解析/token失效重放/错误分类/脱敏/重试策略",
               f"非预期异常 {type(exc).__name__}: {exc}")

    print("\n== UNIT-B 同步引擎全流程（mock 客户端）==")
    try:
        unit_sync_engine()
        record("PASS", "同步引擎：部门upsert/多部门成员/快照status=0/幂等重跑/重试/单点失败partial/任务failed")
    except AssertionError as exc:
        record("FAIL", "同步引擎：部门upsert/多部门成员/快照status=0/幂等重跑/重试/单点失败partial/任务failed", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "同步引擎：部门upsert/多部门成员/快照status=0/幂等重跑/重试/单点失败partial/任务failed",
               f"非预期异常 {type(exc).__name__}: {exc}")

    # ---- E2E ----
    # MySQL 模式：启动前清空 QA 库（保证每次跑都用全新 schema）
    from tests._qa_db_hook import reset_mysql_qa_if_needed
    reset_mysql_qa_if_needed()

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update({
        "SCRM_KEK": KEK_FILE.read_text(encoding="utf-8").strip(),
        "DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{TEST_DB.as_posix()}",
        "SCRM_SYNC_RETRY_BASE": "0.05",
        "SCRM_SYNC_RETRY_MAX": "2",
        "SCRM_ADMIN_PASSWORD": ADMIN_PASSWORD,
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    log_dir = PROJECT_DIR / "tests" / "qa_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "sync_e2e_server.log"
    with open(log_path, "w", encoding="utf-8") as log_file:
        proc = subprocess.Popen([sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
                                stdout=log_file, stderr=subprocess.STDOUT)
        try:
            print(f"\n== E2E 端到端（服务 {base}，独立测试库）==")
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
                record("FAIL", "服务启动 + GET /healthz", "20s 内未就绪")
            else:
                record("PASS", "服务启动 + GET /healthz")
                try:
                    run_e2e(base, has_external)
                    record("PASS", "E2E 全组：触发/优雅失败/任务日志/映射维护/部门树/成员脱敏/管理壳")
                except AssertionError as exc:
                    record("FAIL", "E2E 全组：触发/优雅失败/任务日志/映射维护/部门树/成员脱敏/管理壳", str(exc))
                except Exception as exc:  # noqa: BLE001
                    record("FAIL", "E2E 全组：触发/优雅失败/任务日志/映射维护/部门树/成员脱敏/管理壳",
                           f"非预期异常 {type(exc).__name__}: {exc}")

                print("\n== SEC 安全验证 ==")
                try:
                    _sec_responses_clean()
                    log_text = log_path.read_text(encoding="utf-8", errors="replace")
                    for p in ALL_PLAINTEXTS:
                        assert p not in log_text, f"服务日志出现明文 secret: {p[:8]}***"
                    assert "corpsecret=" not in log_text, "日志出现 corpsecret 查询参数"
                    record("PASS", "响应/日志无 secret 明文（含同步任务 remark 与对象日志）")
                except AssertionError as exc:
                    record("FAIL", "响应/日志无 secret 明文（含同步任务 remark 与对象日志）", str(exc))
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()

    # ---- 报告 ----
    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    n_skip = sum(1 for s, _, _ in results if s == "SKIP")
    lines = ["", "=" * 72, f"QA（W1）测试报告 | 通过 {n_pass} | 失败 {n_fail} | 跳过 {n_skip}",
             "=" * 72]
    for s, name, msg in results:
        lines.append(f"[{s:4}] {name}" + (f"  —— {msg}" if msg else ""))
    report = "\n".join(lines)
    print(report)
    report_file = PROJECT_DIR / "tests" / "qa_sync_report.txt"
    report_file.write_text(report + "\n", encoding="utf-8")
    print(f"\n详细服务日志: {log_path} | 报告: {report_file}")
    if n_fail == 0 and TEST_DB.exists():
        TEST_DB.unlink()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
