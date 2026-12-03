# -*- coding: utf-8 -*-
"""QA 验证脚本：W4 客户同步 + 客户列表/详情。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w4_customers.py

覆盖：
  UNIT-A 防腐层 ExternalContactClient（mock httpx）：白名单/list cursor 分页/
        单查 get/批量 batch POST 请求体（≤100 成员）/token 失效重放/错误分类
  UNIT-B 敏感字段安全：unionid 加密往返 + 盲索引等值命中 + 明文不落库
  UNIT-C 同步引擎（mock 客户端）：多成员多客户去重/快照解除/客户软失效/
        占位成员/幂等重跑/单成员失败 partial/白名单为空
  E2E-1 客户列表：字段/脱敏/门店聚合/分页 + 全部筛选组合
  E2E-2 行级四档矩阵：admin 全量 / SUB / DEPT / SELF（apply_follow_member_scope 落地）
  E2E-3 水平越权：不可见客户详情 404 防探测；非 admin 跟进明细按可见域裁剪
  E2E-4 unionid：默认脱敏；admin reveal 明文 + 审计落库；非 admin reveal 403
  E2E-5 客户同步触发：无配置 400 / 假凭证优雅失败（鉴权链路验证）
  E2E-6 性能：1 万客户 + 1 万跟进关系，列表与筛选查询 ≤ 2s（PRD C-01）
  FE    客户页关键元素与权限点菜单显隐
  SEC   响应/日志无 unionid 明文（reveal 响应自身除外）
"""
import asyncio
import os
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

# 环境准备：导入 app 前注入（重试加速 + 测试 KEK + 独立测试库）
KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w4_customers.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w4_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ["SCRM_SYNC_RETRY_BASE"] = "0.05"
os.environ["SCRM_SYNC_RETRY_MAX"] = "2"

import httpx  # noqa: E402

results = []
resp_bodies = []

ADMIN_PASSWORD = "W4AdminPass_Qa123"
SECRET_CONTACT = "QAW4ContactSecret_Xk9m2Vb"
SECRET_APP = "QAW4AppSecret_N7c4Zt1"
ALL_PLAINTEXTS = [SECRET_CONTACT, SECRET_APP]
# 明文 unionid 集合（SEC 检查：库外与日志中不得出现，reveal 响应自身除外）
UNIONIDS = ["oW4Union_c1_Abc123", "oW4Union_c2_Def456", "oW4Union_c3_Ghi789",
            "oW4Union_c4_Jkl012", "oW4Union_c5_Mno345"]
PWD_SELF1 = "W4SelfOne_456"
PWD_DEPT1 = "W4DeptOne_789"
PWD_SUB1 = "W4SubOne_012"

AUTH_BASE = "/api/v1/auth"
USERS_BASE = "/api/v1/auth/users"
SYNC_BASE = "/api/v1/wecom/sync"
CUST_BASE = "/api/v1/wecom/customers"
CONFIG_BASE = "/api/v1/wecom/config"

CORP_ID = "wwW4CorpId000004"

# 组织数据（与 W3 一致）：部门 local id 1..5；成员 local id 1..4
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

# 客户数据：c1/c2/c3（宝悦子树）、c4（宝创）、c5（总部）
# (external_userid, name, gender, unionid_idx, corp_name, add_way, tags_json)
SEED_CUSTOMERS = [
    ("wmW4c1aaaa", "客户陈一", 1, 0, "一建公司", 1, '["etTAG1","etTAG2"]'),
    ("wmW4c2bbbb", "客户孙二", 2, 1, None, 2, '["etTAG1","etTAG3"]'),
    ("wmW4c3cccc", "客户王三", 1, 2, "三合公司", 3, "[]"),
    ("wmW4d4dddd", "客户刘四", 2, 3, None, 4, "[]"),
    ("wmW4e5eeee", "客户赵五", 0, 4, None, 6, "[]"),
]
# 跟进关系：(external_userid, member_local_id, wecom_userid, follow_state, add_way, add_days_ago)
SEED_FOLLOWS = [
    ("wmW4c1aaaa", 1, "zhangsan", "0", 1, 10),
    ("wmW4c2bbbb", 1, "zhangsan", "0", 2, 8),
    ("wmW4c2bbbb", 2, "lisi", "1", 3, 6),
    ("wmW4c3cccc", 2, "lisi", "0", 3, 4),
    ("wmW4d4dddd", 3, "wangwu", "0", 4, 2),
    ("wmW4e5eeee", 4, "zhaoliu", "0", 6, 1),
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


def call(method: str, path: str, base: str, token: str = None, **kw):
    headers = kw.pop("headers", {})
    if token:
        headers.setdefault("Authorization", f"Bearer {token}")
    r = httpx.request(method, f"{base}{path}", timeout=kw.pop("timeout", 30),
                      headers=headers, **kw)
    # reveal 响应按设计返回明文 unionid（唯一允许处），SEC 总检时跳过
    is_reveal_resp = path.rstrip("/").endswith("/reveal-unionid") and r.status_code == 200
    resp_bodies.append((r.text, is_reveal_resp))
    return r


def login(base: str, username: str, password: str):
    return call("POST", f"{AUTH_BASE}/login", base, json={"username": username, "password": password})


# ===========================================================================
# UNIT-A：ExternalContactClient（mock httpx 响应）
# ===========================================================================
class StubResponse:
    def __init__(self, data: dict):
        self._data = data

    def json(self) -> dict:
        return self._data


class StubHttpClient:
    """按序返回预置响应或抛预置异常的假 http client（GET/POST 双通道）。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []  # (method, url, params/json)

    async def get(self, url, params=None, timeout=None):
        return self._record("GET", url, dict(params or {}), None)

    async def post(self, url, params=None, json=None, timeout=None):
        return self._record("POST", url, dict(params or {}), json)

    def _record(self, method, url, params, json_body):
        self.requests.append((method, url, params, json_body))
        if not self.responses:
            raise AssertionError("StubHttpClient 响应队列已耗尽")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return StubResponse(item)


class StubTokenStore:
    def __init__(self):
        self.invalidated = []

    async def get_valid_token(self, config_id, scope, corp_id, corp_secret):
        assert scope == "contact", f"客户联系接口必须用 contact scope: {scope}"
        from wecom_client.token import TokenResult

        return TokenResult(success=True, errcode=0, errmsg="ok", error_type="success",
                           elapsed_ms=0, access_token="FAKE_CONTACT_TOKEN")

    def invalidate(self, config_id, scope=None):
        self.invalidated.append((config_id, scope))

    def invalidate_all(self):
        self.invalidated.append("ALL")


def _make_client(responses):
    from wecom_client.externalcontact import ExternalContactClient

    store = StubTokenStore()
    http = StubHttpClient(responses)
    client = ExternalContactClient(1, CORP_ID, SECRET_CONTACT, http_client=http, store=store)
    return client, store, http


def unit_external_client():
    from wecom_client.contacts import WeComApiError

    # 1. get_follow_user_list 解析（contact scope）
    client, store, http = _make_client([{"errcode": 0, "follow_user": [{"userid": "zhangsan"}, {"userid": "lisi"}]}])
    users = run_async(client.get_follow_user_list())
    assert [u["userid"] for u in users] == ["zhangsan", "lisi"], "白名单解析错误"
    assert http.requests[0][2]["access_token"] == "FAKE_CONTACT_TOKEN", "请求应携带 token"

    # 2. list_contacts：userid/cursor/limit 参数
    client, _, http = _make_client([
        {"errcode": 0, "external_userid": ["wmA1", "wmA2"], "next_cursor": "CUR1"},
        {"errcode": 0, "external_userid": ["wmA3"], "next_cursor": ""},
    ])
    page1 = run_async(client.list_contacts("zhangsan"))
    assert page1["external_userid"] == ["wmA1", "wmA2"] and page1["next_cursor"] == "CUR1"
    page2 = run_async(client.list_contacts("zhangsan", "CUR1"))
    assert page2["external_userid"] == ["wmA3"] and page2["next_cursor"] == ""
    assert http.requests[0][2]["userid"] == "zhangsan" and http.requests[0][2]["limit"] == 100
    assert http.requests[1][2]["cursor"] == "CUR1"

    # 3. get_contact：external_userid 参数
    client, _, http = _make_client([{"errcode": 0, "external_contact": {"external_userid": "wmA1"}, "follow_user": []}])
    detail = run_async(client.get_contact("wmA1"))
    assert detail["external_contact"]["external_userid"] == "wmA1"
    assert http.requests[0][2]["external_userid"] == "wmA1"

    # 4. batch_get_by_user：POST 请求体（userid_list/cursor/limit）+ 响应解析
    client, _, http = _make_client([
        {"errcode": 0, "external_contact_list": [
            {"external_contact": {"external_userid": "wmA1"}, "follow_info": {"userid": "zhangsan"}},
        ], "next_cursor": ""},
    ])
    batch = run_async(client.batch_get_by_user(["zhangsan", "lisi"]))
    assert batch["external_contact_list"][0]["follow_info"]["userid"] == "zhangsan"
    method, url, params, json_body = http.requests[0]
    assert method == "POST" and url.endswith("/cgi-bin/externalcontact/batch/get_by_user")
    assert json_body == {"userid_list": ["zhangsan", "lisi"], "cursor": "", "limit": 100}
    assert params["access_token"] == "FAKE_CONTACT_TOKEN", "POST 也要带 token（query）"

    # 5. 批量 >100 成员：直接抛错（分批责任在调用方）
    client, _, _ = _make_client([])
    try:
        run_async(client.batch_get_by_user([f"u{i}" for i in range(101)]))
        raise AssertionError(">100 成员应抛错")
    except WeComApiError:
        pass

    # 6. token 失效（40014）→ 失效 contact 缓存并重放一次（POST 通道）
    client, store, http = _make_client([
        {"errcode": 40014, "errmsg": "invalid access_token"},
        {"errcode": 0, "external_contact_list": [], "next_cursor": ""},
    ])
    run_async(client.batch_get_by_user(["zhangsan"]))
    assert store.invalidated == [(1, "contact")], f"应失效 contact scope: {store.invalidated}"
    assert len(http.requests) == 2, "应重放一次"

    # 7. 授权类错误（81017 等未知码归 unknown / 40029 auth_error）
    client, _, _ = _make_client([{"errcode": 40029, "errmsg": "invalid code"}])
    try:
        run_async(client.get_follow_user_list())
        raise AssertionError("40029 应抛 WeComApiError")
    except WeComApiError as exc:
        assert exc.error_type == "auth_error" and not exc.retriable

    # 8. 网络异常 → network_error 且可重试
    client, _, _ = _make_client([httpx.ConnectError("connection refused")])
    try:
        run_async(client.get_follow_user_list())
        raise AssertionError("网络异常应抛 WeComApiError")
    except WeComApiError as exc:
        assert exc.error_type == "network_error" and exc.retriable
        assert SECRET_CONTACT not in (exc.errmsg or ""), "错误信息泄露 secret"


# ===========================================================================
# UNIT-B：敏感字段加密 + 盲索引
# ===========================================================================
def unit_sensitive_crypto():
    from app.crypto import blind_index, decrypt_sensitive, encrypt_sensitive

    # 1. 加密往返 + 密文不含明文
    cipher_text = encrypt_sensitive(UNIONIDS[0])
    assert cipher_text and UNIONIDS[0] not in cipher_text, "密文含明文"
    assert decrypt_sensitive(cipher_text) == UNIONIDS[0], "解密往返失败"
    # 2. 空值语义
    assert encrypt_sensitive(None) is None and decrypt_sensitive(None) is None
    assert blind_index(None) is None
    # 3. 盲索引：同值恒等、异值不同、64 位十六进制
    bi1, bi2 = blind_index(UNIONIDS[0]), blind_index(UNIONIDS[0])
    assert bi1 == bi2 and len(bi1) == 64 and int(bi1, 16) >= 0
    assert bi1 != blind_index(UNIONIDS[1]), "不同明文盲索引应不同"
    # 4. 盲索引不含明文（不可逆）
    assert UNIONIDS[0] not in bi1
    # 5. 篡改密文解密失败（异常不携带密文内容）
    from app.crypto import DecryptError
    try:
        decrypt_sensitive(cipher_text[:-8] + "XXXXXXXX")
        raise AssertionError("篡改密文应解密失败")
    except DecryptError as exc:
        assert UNIONIDS[0] not in str(exc) and cipher_text[:16] not in str(exc)


# ===========================================================================
# UNIT-C：同步引擎全流程（mock 客户端 + 独立内存库）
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


class FakeCustomerClient:
    """同步引擎用假客户联系客户端（可注入失败场景）。"""

    def __init__(self, whitelist, relations, contact_map, fail_list_userids=()):
        # relations: {wecom_userid: [external_userid...]}
        # contact_map: {(wecom_userid, external_userid): {"external_contact": {...}, "follow_info": {...}}}
        self.whitelist = [{"userid": u} for u in whitelist]
        self.relations = relations
        self.contact_map = contact_map
        self.fail_list_userids = set(fail_list_userids)

    async def get_follow_user_list(self):
        return self.whitelist

    async def list_contacts(self, userid, cursor=""):
        if userid in self.fail_list_userids:
            from wecom_client.contacts import WeComApiError

            raise WeComApiError(40029, "invalid code", "auth_error")
        all_euids = self.relations.get(userid, [])
        page = all_euids[:100] if not cursor else []
        return {"external_userid": page, "next_cursor": ""}

    async def batch_get_by_user(self, userid_list, cursor=""):
        entries = []
        for uid in userid_list:
            for euid in self.relations.get(uid, []):
                entry = self.contact_map.get((uid, euid))
                if entry:
                    entries.append(entry)
        return {"external_contact_list": entries, "next_cursor": ""}


def _fake_dataset():
    """多成员多客户数据：c1/c2/c3 zhangsan；c2/c4 lisi（c2 双成员去重点）。"""
    relations = {
        "zhangsan": ["wmU_c1", "wmU_c2", "wmU_c3"],
        "lisi": ["wmU_c2", "wmU_c4"],
    }
    contact_map = {}
    specs = {
        ("zhangsan", "wmU_c1"): {"name": "客户甲", "unionid": "oUnit_c1", "gender": 1,
                                  "tags": ["etT1", "etT2"], "add_way": 1, "createtime": 1700000000, "state": "0"},
        ("zhangsan", "wmU_c2"): {"name": "客户乙", "unionid": None, "gender": 2,
                                  "tags": ["etT1"], "add_way": 2, "createtime": 1700001000, "state": "0"},
        ("lisi", "wmU_c2"): {"name": "客户乙", "unionid": None, "gender": 2,
                              "tags": ["etT3"], "add_way": 3, "createtime": 1700002000, "state": "1",
                              "remark": "李四备注"},
        ("zhangsan", "wmU_c3"): {"name": "客户丙", "unionid": "oUnit_c3", "gender": 1,
                                  "tags": [], "add_way": 1, "createtime": 1700003000, "state": "0"},
        ("lisi", "wmU_c4"): {"name": "客户丁", "unionid": "oUnit_c4", "gender": 0,
                              "tags": [], "add_way": 4, "createtime": 1700004000, "state": "0"},
    }
    for (uid, euid), sp in specs.items():
        contact_map[(uid, euid)] = {
            "external_contact": {
                "external_userid": euid, "name": sp["name"], "unionid": sp["unionid"],
                "gender": sp["gender"], "type": 1, "corp_name": None, "corp_full_name": None,
            },
            "follow_info": {
                "userid": uid, "tags": sp["tags"], "add_way": sp["add_way"],
                "createtime": sp["createtime"], "state": sp["state"],
                "remark": sp.get("remark"), "oper_userid": "operator1",
            },
        }
    return relations, contact_map


def _new_task(db):
    from app.models import WeComSyncTask

    task = WeComSyncTask(task_type="customer", trigger_type="manual", status="running",
                         creator="t", updater="t")
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _seed_unit_member(db, wecom_userid):
    from app.models import WeComMember

    m = WeComMember(wecom_userid=wecom_userid, name=wecom_userid, status=1,
                    creator="t", updater="t")
    db.add(m)
    db.commit()
    return m


def unit_sync_engine():
    from app.crypto import blind_index, decrypt_sensitive
    from app.models import (
        WeComCustomer, WeComCustomerFollow, WeComCustomerTag, WeComSyncLog,
        WeComSyncTask,
    )
    from app.sync.customers import run_customers_sync

    db = _unit_session()
    _seed_unit_member(db, "zhangsan")  # lisi 故意不预置：验证占位成员

    # ---- 第一次全量：4 客户 / 5 跟进（c2 双成员）----
    relations, contact_map = _fake_dataset()
    client = FakeCustomerClient(["zhangsan", "lisi"], relations, contact_map)
    task = _new_task(db)
    status = run_async(run_customers_sync(db, client, task.id))
    db.expire_all()
    task = db.get(WeComSyncTask, task.id)
    assert status == "success", f"任务状态异常: {status}"

    customers = {c.external_userid: c for c in db.execute(_sel(WeComCustomer)).scalars()}
    assert len(customers) == 4, f"客户数应 4: {len(customers)}"
    follows = db.execute(_sel(WeComCustomerFollow)).scalars().all()
    assert len(follows) == 5, f"跟进关系应 5: {len(follows)}"
    # c2 双成员跟进
    c2_follows = [f for f in follows if f.external_userid == "wmU_c2"]
    assert {f.wecom_userid for f in c2_follows} == {"zhangsan", "lisi"}, "c2 去重进主表、关系留双成员"

    # unionid 列级加密：库内无明文 + 可解密 + 盲索引命中
    c1 = customers["wmU_c1"]
    assert "oUnit_c1" not in (c1.unionid_enc or ""), "库内 unionid 明文泄漏"
    assert decrypt_sensitive(c1.unionid_enc) == "oUnit_c1", "解密往返失败"
    assert c1.unionid_blind == blind_index("oUnit_c1"), "盲索引不匹配"
    c2 = customers["wmU_c2"]
    assert c2.unionid_enc is None and c2.unionid_blind is None, "无 unionid 客户应存 None"

    # lisi 占位成员已建（member_id 可解析，行级过滤不失效）
    lisi_ids = db.execute(_sel_member_id("lisi")).scalars().all()
    lisi_follows = [f for f in follows if f.wecom_userid == "lisi"]
    assert lisi_ids and all(f.member_id == lisi_ids[0] for f in lisi_follows), "占位成员解析失败"

    # 跟进字段落库
    f_c2_lisi = [f for f in c2_follows if f.wecom_userid == "lisi"][0]
    assert f_c2_lisi.wecom_remark == "李四备注" and f_c2_lisi.follow_state == "1"
    assert f_c2_lisi.add_time is not None and f_c2_lisi.add_way == 3

    # 客户级标签聚合
    tag_rows = db.execute(_sel(WeComCustomerTag)).scalars().all()
    tags_by_customer = {}
    for t in tag_rows:
        tags_by_customer.setdefault(t.customer_id, set()).add(t.tag_id)
    assert tags_by_customer.get(customers["wmU_c1"].id) == {"etT1", "etT2"}
    assert tags_by_customer.get(customers["wmU_c2"].id) == {"etT1", "etT3"}
    # follow.tag_ids JSON
    f_c1 = [f for f in follows if f.external_userid == "wmU_c1"][0]
    import json as _json

    assert _json.loads(f_c1.tag_ids) == ["etT1", "etT2"], "tag_ids 应排序落库"

    # ---- 第二次全量：幂等（全部 skip，无新增重复）----
    task2 = _new_task(db)
    status2 = run_async(run_customers_sync(db, client, task2.id))
    db.expire_all()
    task2 = db.get(WeComSyncTask, task2.id)
    assert status2 == "success"
    assert len(db.execute(_sel(WeComCustomer)).scalars().all()) == 4, "幂等失败：客户重复"
    assert len(db.execute(_sel(WeComCustomerFollow)).scalars().all()) == 5, "幂等失败：关系重复"
    logs2 = db.execute(
        _sel(WeComSyncLog).where(WeComSyncLog.sync_task_id == task2.id)
    ).scalars().all()
    actions2 = {l.action for l in logs2}
    assert actions2 == {"skip"}, f"重跑动作应全 skip: {actions2}"

    # ---- 第三次：lisi 失去 c4（快照解除 + 客户软失效）----
    relations3 = {"zhangsan": ["wmU_c1", "wmU_c2", "wmU_c3"], "lisi": ["wmU_c2"]}
    client3 = FakeCustomerClient(["zhangsan", "lisi"], relations3, contact_map)
    task3 = _new_task(db)
    status3 = run_async(run_customers_sync(db, client3, task3.id))
    db.expire_all()
    assert status3 == "success"
    c4 = db.execute(_sel(WeComCustomer).where(WeComCustomer.external_userid == "wmU_c4")).scalar_one()
    assert c4.status == 0, "全部关系解除的客户应软失效"
    f_c4 = db.execute(_sel(WeComCustomerFollow).where(
        WeComCustomerFollow.external_userid == "wmU_c4")).scalars().all()
    assert f_c4 and f_c4[0].status == 0, "解除的跟进关系应 status=0（保留历史）"
    logs3 = db.execute(
        _sel(WeComSyncLog).where(WeComSyncLog.sync_task_id == task3.id)
    ).scalars().all()
    assert any(l.object_type == "follow" and l.action == "delete" and "lisi:wmU_c4" in l.object_key
               for l in logs3), "缺少关系解除日志"

    # ---- 单成员失败（auth_error）：不阻塞，任务 partial ----
    client4 = FakeCustomerClient(["zhangsan", "baduser"], relations, contact_map,
                                 fail_list_userids={"baduser"})
    task4 = _new_task(db)
    status4 = run_async(run_customers_sync(db, client4, task4.id))
    db.expire_all()
    task4 = db.get(WeComSyncTask, task4.id)
    assert status4 == "partial", f"单成员失败应 partial: {status4}"
    fail_logs = db.execute(
        _sel(WeComSyncLog).where(WeComSyncLog.sync_task_id == task4.id, WeComSyncLog.status == 0)
    ).scalars().all()
    assert fail_logs and fail_logs[0].error_code == "40029", "失败日志应含错误码"

    # ---- 白名单为空：success（非失败）----
    client5 = FakeCustomerClient([], {}, {})
    task5 = _new_task(db)
    status5 = run_async(run_customers_sync(db, client5, task5.id))
    db.expire_all()
    task5 = db.get(WeComSyncTask, task5.id)
    assert status5 == "success" and "白名单为空" in (task5.remark or ""), "空白名单应 success"


def _sel(model):
    from sqlalchemy import select

    return select(model)


def _sel_member_id(wecom_userid):
    from sqlalchemy import select

    from app.models import WeComMember

    return select(WeComMember.id).where(WeComMember.wecom_userid == wecom_userid)


# ===========================================================================
# E2E：服务子进程（独立库 + 空闲端口 + 可见域缓存禁用）
# ===========================================================================
def start_server():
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
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "w4_customers_server.log"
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
    # 客户主表（unionid 加密落库）
    base_add = datetime(2026, 11, 1, 9, 0, 0)
    for i, (euid, name, gender, uidx, corp, add_way, tags_json) in enumerate(SEED_CUSTOMERS):
        unionid = UNIONIDS[uidx]
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,type,gender,unionid_enc,unionid_blind,"
            "corp_name,corp_full_name,add_way,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (euid, name, gender, encrypt_sensitive(unionid), blind_index(unionid),
             corp, corp, add_way, now, now, now))
    # 跟进关系
    for j, (euid, member_local, wecom_userid, state, add_way, days_ago) in enumerate(SEED_FOLLOWS):
        add_time = datetime(2026, 11, 20 - days_ago, 10, 0, 0)
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,wecom_userid,"
            "follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,?,?,?,?,?,NULL,?,?,1,?,"
            "'admin',?,'admin',?,0)",
            (euid, euid, member_local, wecom_userid, state, add_way, add_time.strftime("%Y-%m-%d %H:%M:%S"),
             "操作员" + wecom_userid, _tags_of(euid), now, now, now))
    # 客户级标签聚合
    for euid, _, _, _, _, _, tags_json in SEED_CUSTOMERS:
        import json as _json

        for tag_id in _json.loads(tags_json):
            _ex(
                "INSERT INTO wecom_customer_tag (customer_id,tag_id,sync_time) VALUES "
                "((SELECT id FROM wecom_customer WHERE external_userid=?), ?, ?)", (euid, tag_id, now))


def _tags_of(euid):
    for row in SEED_CUSTOMERS:
        if row[0] == euid:
            return row[6]
    return "[]"


def _wait_task(base: str, task_id: int, token: str, timeout: float = 90.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = call("GET", f"{SYNC_BASE}/tasks/{task_id}", base, token=token)
        if r.status_code == 200:
            data = r.json()
            if data["status"] != "running":
                return data
        time.sleep(1.0)
    raise AssertionError(f"任务 #{task_id} 在 {timeout}s 内未结束")


def run_e2e(base: str):
    admin_token = login(base, "admin", ADMIN_PASSWORD).json()["token"]

    # ---------------- 数据准备 ----------------
    seed_org_and_customers()

    # ---------------- 创建测试账号（用户管理 API）----------------
    accounts = [
        ("self1", PWD_SELF1, {"role": "ops_specialist", "wecom_userid": "zhangsan"}),
        ("dept1", PWD_DEPT1, {"role": "store_leader", "wecom_userid": "wangwu"}),
        ("sub1", PWD_SUB1, {"role": "ops_manager", "dept_scope": 10}),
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

    # ---------------- E2E-1: 列表字段 / 脱敏 / 分页 / 筛选 ----------------
    r = call("GET", f"{CUST_BASE}?page=1&page_size=10", base, token=admin_token)
    assert r.status_code == 200, f"客户列表失败: {r.text[:150]}"
    lst = r.json()
    assert lst["total"] == 5, f"admin 应见 5 个客户: {lst['total']}"
    c2row = [it for it in lst["items"] if it["external_userid"] == "wmW4c2bbbb"][0]
    assert c2row["unionid_masked"] == "un****f456", f"unionid 脱敏错误: {c2row['unionid_masked']}"
    assert UNIONIDS[1] not in r.text, "列表响应泄露 unionid 明文"
    assert c2row["follow_count"] == 2 and c2row["tag_count"] == 2
    assert {f["wecom_userid"] for f in c2row["follows"]} == {"zhangsan", "lisi"}
    assert "成都宝悦" in c2row["store_names"], f"门店上溯解析错误: {c2row['store_names']}"

    # 排序：默认 add_time desc（最早跟进时间倒序）
    order = [it["external_userid"] for it in lst["items"]]
    assert order[0] == "wmW4e5eeee", f"add_time desc 排序错误: {order[:3]}"

    # 筛选组合
    r = call("GET", f"{CUST_BASE}?keyword=陈一", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["external_userid"] == "wmW4c1aaaa"
    r = call("GET", f"{CUST_BASE}?follow_userid=zhangsan", base, token=admin_token)
    assert r.json()["total"] == 2, "跟进成员筛选错误"
    r = call("GET", f"{CUST_BASE}?follow_userid=zhangsan&add_way=2", base, token=admin_token)
    assert r.json()["total"] == 1, "组合筛选（成员×来源）错误"
    r = call("GET", f"{CUST_BASE}?store_dept_id=2", base, token=admin_token)
    assert {it["external_userid"] for it in r.json()["items"]} == {"wmW4c1aaaa", "wmW4c2bbbb", "wmW4c3cccc"}, \
        "门店筛选（子树成员）错误"
    r = call("GET", f"{CUST_BASE}?tag_id=etTAG3", base, token=admin_token)
    assert r.json()["total"] == 1 and r.json()["items"][0]["external_userid"] == "wmW4c2bbbb"
    r = call("GET", f"{CUST_BASE}?follow_state=1", base, token=admin_token)
    assert r.json()["total"] == 1, "跟进状态筛选错误"
    r = call("GET", f"{CUST_BASE}?add_time_start=2026-11-18&add_time_end=2026-11-21", base, token=admin_token)
    assert r.json()["total"] == 2, "添加时间范围筛选错误"
    r = call("GET", f"{CUST_BASE}?add_way=4", base, token=admin_token)
    assert r.json()["total"] == 1
    # 分页
    r = call("GET", f"{CUST_BASE}?page=2&page_size=2", base, token=admin_token)
    assert r.json()["total"] == 5 and len(r.json()["items"]) == 2, "分页错误"
    # 404：不存在客户
    r = call("GET", f"{CUST_BASE}/wmNoSuch", base, token=admin_token)
    assert r.status_code == 404

    # ---------------- E2E-2: 行级四档矩阵 ----------------
    r = call("GET", f"{CUST_BASE}?page=1&page_size=50", base, token=toks["sub1"])
    assert r.json()["total"] == 3, f"SUB（宝悦子树）应见 3: {r.json()['total']}"
    assert {it["external_userid"] for it in r.json()["items"]} == {"wmW4c1aaaa", "wmW4c2bbbb", "wmW4c3cccc"}
    r = call("GET", f"{CUST_BASE}?page=1&page_size=50", base, token=toks["dept1"])
    assert r.json()["total"] == 1 and r.json()["items"][0]["external_userid"] == "wmW4d4dddd", \
        "DEPT（wangwu@宝创销售组）应仅见 c4"
    r = call("GET", f"{CUST_BASE}?page=1&page_size=50", base, token=toks["self1"])
    assert r.json()["total"] == 2, f"SELF（zhangsan）应见 2: {r.json()['total']}"
    # 越权参数：self1 构造 wangwu 的跟进成员筛选 → 空集
    r = call("GET", f"{CUST_BASE}?follow_userid=wangwu", base, token=toks["self1"])
    assert r.status_code == 200 and r.json()["total"] == 0, "SELF 越权参数应空集"

    # ---------------- E2E-3: 详情 + 404 防探测 + 跟进明细裁剪 ----------------
    r = call("GET", f"{CUST_BASE}/wmW4c2bbbb", base, token=admin_token)
    assert r.status_code == 200
    d = r.json()
    assert d["unionid_masked"] == "un****f456" and UNIONIDS[1] not in r.text
    assert len(d["follows"]) == 2 and {f["wecom_userid"] for f in d["follows"]} == {"zhangsan", "lisi"}
    assert d["tags"][0]["tag_id"] in ("etTAG1", "etTAG3") and d["tags"][0]["tag_name"] is None
    # self1 详情 c2：跟进明细仅 zhangsan（可见域裁剪）
    r = call("GET", f"{CUST_BASE}/wmW4c2bbbb", base, token=toks["self1"])
    d1 = r.json()
    assert {f["wecom_userid"] for f in d1["follows"]} == {"zhangsan"}, "非 admin 跟进明细应按可见域裁剪"
    # self1 访问 c4（不可见）→ 404 防探测
    r = call("GET", f"{CUST_BASE}/wmW4d4dddd", base, token=toks["self1"])
    assert r.status_code == 404, f"不可见客户详情应 404: {r.status_code}"
    r = call("GET", f"{CUST_BASE}/wmW4d4dddd/follows", base, token=toks["self1"])
    assert r.status_code == 404
    # follows 端点正常
    r = call("GET", f"{CUST_BASE}/wmW4c2bbbb/follows", base, token=admin_token)
    assert r.json()["total"] == 2

    # ---------------- E2E-4: unionid 明文（仅 admin + 审计）----------------
    r = call("POST", f"{CUST_BASE}/wmW4c1aaaa/reveal-unionid", base, token=toks["self1"], json={})
    assert r.status_code == 403, f"非 admin reveal 应 403: {r.status_code}"
    r = call("POST", f"{CUST_BASE}/wmW4c1aaaa/reveal-unionid", base, token=toks["sub1"], json={})
    assert r.status_code == 403, "SUB 用户 reveal 应 403"
    r = call("POST", f"{CUST_BASE}/wmW4c1aaaa/reveal-unionid", base, token=admin_token, json={})
    assert r.status_code == 200 and r.json()["unionid"] == UNIONIDS[0], f"admin reveal 失败: {r.text[:120]}"
    # 审计落库
    from tests._qa_db_hook import qa_query
    rows = qa_query(
        "SELECT username, action, status FROM system_auth_log WHERE action='sensitive_view'")
    assert rows and rows[0][0] == "admin" and rows[0][2] == 1, "缺少敏感字段明文查看审计"

    # ---------------- E2E-5: 客户同步触发（鉴权 + 优雅失败）----------------
    r = call("POST", f"{SYNC_BASE}/customers", base, token=toks["self1"], json={})
    assert r.status_code == 403, "无 sync:trigger 应 403"
    r = call("POST", f"{SYNC_BASE}/customers", base, token=admin_token, json={})
    assert r.status_code == 400 and "配置" in r.json()["detail"], f"无配置应 400: {r.text[:120]}"
    # 保存配置（contact secret）后触发：假凭证 → 优雅 failed（错误码落任务）
    r = call("POST", f"{CONFIG_BASE}/", base, token=admin_token, json={
        "corp_id": CORP_ID, "contact_secret": SECRET_CONTACT,
        "app_secret": SECRET_APP, "agent_id": "1000002",
    })
    assert r.status_code == 200, f"配置保存失败: {r.text[:120]}"
    r = call("POST", f"{SYNC_BASE}/customers", base, token=admin_token, json={})
    assert r.status_code == 200, f"触发失败: {r.text[:150]}"
    trig = r.json()
    assert trig["task_type"] == "customer" and trig["status"] == "running"
    detail = _wait_task(base, trig["task_id"], admin_token)
    assert detail["status"] == "failed", f"假凭证任务应为 failed: {detail['status']}"
    assert "[" in (detail.get("remark") or ""), "remark 应含错误码"
    for p in ALL_PLAINTEXTS:
        assert p not in (detail.get("remark") or ""), "任务 remark 泄露 secret"

    # ---------------- E2E-6: 性能（1 万客户 + 1 万跟进）----------------
    # W4 P1 回归：行级过滤档（SUB/DEPT/SELF）此前 11.8s（同表 SELECT 双重嵌套 +
    # 缺复合索引），修复后三档列表与组合筛选 3 连发均须 ≤2s
    perf_seed()
    perf: dict = {}

    def _timed_get(label: str, path: str, token: str, rounds: int = 3) -> float:
        worst = 0.0
        for _ in range(rounds):
            t0 = time.perf_counter()
            rr = call("GET", path, base, token=token)
            elapsed = time.perf_counter() - t0
            assert rr.status_code == 200, f"{label} 请求失败: {rr.status_code} {rr.text[:120]}"
            worst = max(worst, elapsed)
        perf[label] = worst
        assert worst < 2.0, f"{label} {rounds} 连发最慢 {worst:.2f}s 超标（PRD C-01 ≤2s）"
        return worst

    # admin/ALL 档（不回退验证）
    r = call("GET", f"{CUST_BASE}?page=1&page_size=20", base, token=admin_token)
    assert r.status_code == 200 and r.json()["total"] == 10005
    _timed_get("list", f"{CUST_BASE}?page=1&page_size=20", admin_token)
    _timed_get("filter",
               f"{CUST_BASE}?page=1&page_size=20&keyword=压测&add_way=1&add_time_start=2026-11-01",
               admin_token)
    # SUB/DEPT/SELF 三档：行级 EXISTS 注入路径（P1 修复主验证点）
    # perf 跟进关系全部挂在 zhangsan(member 1)：SUB(宝悦子树)=10003 / SELF(zhangsan)=10002 /
    # DEPT(wangwu@宝创)=1（外层仍全扫 1 万行，走 EXISTS 探测路径）
    for tier, tok in (("SUB", toks["sub1"]), ("DEPT", toks["dept1"]), ("SELF", toks["self1"])):
        _timed_get(f"{tier}_list", f"{CUST_BASE}?page=1&page_size=20", tok)
        _timed_get(f"{tier}_filter",
                   f"{CUST_BASE}?page=1&page_size=20&keyword=压测&add_way=1&add_time_start=2026-11-01",
                   tok)
    return perf


def perf_seed():
    """直插 1 万客户 + 1 万跟进关系（压测数据，挂 zhangsan 名下）。"""
    from app.crypto import blind_index, encrypt_sensitive

    now = "2026-11-21 11:00:00"
    from tests._qa_db_hook import qa_executemany
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("mysql"):
        db_url = f"sqlite:///{TEST_DB.as_posix()}"
    rows_cust = []
    rows_follow = []
    for i in range(10000):
        euid = f"wmPerf{i:06d}"
        unionid = f"oPerfUnion{i:06d}X"
        rows_cust.append((
            euid, f"压测客户{i}", 1, encrypt_sensitive(unionid), blind_index(unionid),
            "压测企业", "压测企业股份有限公司", 1 + (i % 6), now, now, now))
        add_time = datetime(2026, 11, 1 + (i % 20), 8, 0, 0).strftime("%Y-%m-%d %H:%M:%S")
        rows_follow.append((euid, euid, 1, "zhangsan", "0", 1, add_time, now, now, now))
    qa_executemany(
        "INSERT INTO wecom_customer (external_userid,name,type,gender,unionid_enc,unionid_blind,"
        "corp_name,corp_full_name,add_way,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES (?,?,1,?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)", rows_cust, db_url=db_url)
    qa_executemany(
        "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,wecom_userid,"
        "follow_state,add_way,add_time,wecom_remark,oper_userid,tag_ids,status,sync_time,"
        "creator,create_time,updater,update_time,deleted)"
        " VALUES ((SELECT id FROM wecom_customer WHERE external_userid=?),?,?,?,?,?,?,NULL,NULL,NULL,1,?,"
        "'admin',?,'admin',?,0)", rows_follow, db_url=db_url)


def run_frontend_checks(base: str):
    r = call("GET", "/static/index.html", base)
    assert r.status_code == 200
    html = r.text
    for key in ('id="page-cust"', 'id="tb-cust"', 'id="m-custdetail"', 'id="cust-detail-body"',
                'id="cust-kw"', 'id="cust-follow"', 'id="cust-store"', 'id="cust-tag"',
                'id="cust-state"', 'id="cust-addway"', 'id="cust-date-start"', 'id="cust-date-end"',
                'data-mod="cust"'):
        assert key in html, f"管理壳缺少客户页元素: {key}"
    js = call("GET", "/static/js/admin.js", base).text
    for key in ('CUST_API = "/api/v1/wecom/customers"', 'wecom:customer:read',
                'wecom:customer:viewSensitive', "loadCustomers", "openCustDetail",
                "reveal-unionid", "maskEuid"):
        assert key in js, f"admin.js 缺少客户页逻辑: {key}"


def run_sec_checks(log_path):
    for body, is_reveal in resp_bodies:
        if is_reveal:
            continue
        for u in UNIONIDS:
            assert u not in body, f"响应泄露 unionid 明文: {u[:8]}***"
        for p in ALL_PLAINTEXTS:
            assert p not in body, f"响应泄露 secret: {p[:8]}***"
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    for u in UNIONIDS:
        assert u not in log_text, f"服务日志泄露 unionid 明文: {u[:8]}***"
    for p in ALL_PLAINTEXTS:
        assert p not in log_text, f"服务日志泄露 secret: {p[:8]}***"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    if TEST_DB.exists():
        TEST_DB.unlink()

    # 确保父进程 DATABASE_URL 已设置（供抽象层直查断言；MySQL 模式下 hook 已注入）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    print("QA（W4 客户同步 + 列表/详情）开始")

    print("\n== UNIT-A 防腐层 ExternalContactClient ==")
    try:
        unit_external_client()
        record("PASS", "客户联系客户端：白名单/list分页/get/batch POST/token失效重放/错误分类/批量上限")
    except AssertionError as exc:
        record("FAIL", "客户联系客户端：白名单/list分页/get/batch POST/token失效重放/错误分类/批量上限", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "客户联系客户端：白名单/list分页/get/batch POST/token失效重放/错误分类/批量上限",
               f"非预期异常 {type(exc).__name__}: {exc}")

    print("\n== UNIT-B 敏感字段加密 + 盲索引 ==")
    try:
        unit_sensitive_crypto()
        record("PASS", "unionid：加密往返/盲索引等值/篡改检测/明文不落密文")
    except AssertionError as exc:
        record("FAIL", "unionid：加密往返/盲索引等值/篡改检测/明文不落密文", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "unionid：加密往返/盲索引等值/篡改检测/明文不落密文",
               f"非预期异常 {type(exc).__name__}: {exc}")

    print("\n== UNIT-C 同步引擎（mock 客户端）==")
    try:
        unit_sync_engine()
        record("PASS", "客户同步引擎：去重/加密落库/占位成员/快照解除/软失效/幂等/失败partial/空白名单")
    except AssertionError as exc:
        record("FAIL", "客户同步引擎：去重/加密落库/占位成员/快照解除/软失效/幂等/失败partial/空白名单", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "客户同步引擎：去重/加密落库/占位成员/快照解除/软失效/幂等/失败partial/空白名单",
               f"非预期异常 {type(exc).__name__}: {exc}")

    proc, base, log_path = start_server()
    perf: dict = {}
    try:
        print(f"\n== E2E 客户列表/详情/行级/明文/触发（服务 {base}，独立测试库）==")
        try:
            perf = run_e2e(base)
            record("PASS", "E2E 全组：筛选组合/四档矩阵/404防探测/脱敏/admin明文+审计/触发优雅失败")
        except AssertionError as exc:
            record("FAIL", "E2E 全组：筛选组合/四档矩阵/404防探测/脱敏/admin明文+审计/触发优雅失败", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "E2E 全组：筛选组合/四档矩阵/404防探测/脱敏/admin明文+审计/触发优雅失败",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        # 性能单独记录（含耗时数据；ALL + SUB/DEPT/SELF 三档各 3 连发最慢值）
        if perf.get("list", 0) > 0:
            parts = " / ".join(f"{k}={v:.3f}s" for k, v in sorted(perf.items()))
            ok = all(v < 2.0 for v in perf.values())
            record("PASS" if ok else "FAIL", f"性能：1万数据 8 项 3 连发最慢值（≤2s）—— {parts}")

        print("\n== FE 前端（客户列表/详情）==")
        try:
            run_frontend_checks(base)
            record("PASS", "客户页：筛选栏/表格/详情弹窗/明文查看按钮/权限点菜单显隐")
        except AssertionError as exc:
            record("FAIL", "客户页：筛选栏/表格/详情弹窗/明文查看按钮/权限点菜单显隐", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "客户页：筛选栏/表格/详情弹窗/明文查看按钮/权限点菜单显隐",
                   f"非预期异常 {type(exc).__name__}: {exc}")

        print("\n== SEC 安全验证 ==")
        try:
            run_sec_checks(log_path)
            record("PASS", "响应/日志无 unionid 明文（reveal 响应除外）与 secret 明文")
        except AssertionError as exc:
            record("FAIL", "响应/日志无 unionid 明文（reveal 响应除外）与 secret 明文", str(exc))
    finally:
        stop_server(proc)

    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    lines = ["", "=" * 72, f"QA（W4）测试报告 | 通过 {n_pass} | 失败 {n_fail}", "=" * 72]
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
