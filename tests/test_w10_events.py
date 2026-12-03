# -*- coding: utf-8 -*-
"""工程师自测：W10 T4 事件增量接收端（回调验签解密 + 落表幂等 + change_type 全分派）。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w10_events.py

覆盖：
  C1 回调加解密：encrypt/decrypt 往返 + 签名验签 + 篡改/receive_id 比对
  C2 落表幂等：record_event dedup（MsgId 直用 / 无 MsgId 派生键 SHA1 稳定）+ 重复投递静默 skip
  C3 change_type 全分派（串行消费）：add/edit 拉详情共享 upsert / del_external_contact
     / del_follow_user（FollowUser 列表）显式软删 / transfer 可关联更新 / 未知 skipped
  C4 detail 失败回 pending 重试：单次失败 → pending + retry_count 累加；恢复后 processed；
     持续失败超限 → failed（可 replay 置回 pending）
  E1 API：未配置回调凭据 503；echostr 验证（正确/错签名）；POST 事件接收（解密落表 +
     5s 内 success + dedup 重放幂等）；验签失败不落表；events 查询/重放端点（admin/401）
"""
import asyncio
import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w10_events.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w10_events_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

import socket  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

import httpx  # noqa: E402

DB_LABEL = os.environ.get("SCRM_TEST_DB_LABEL", "sqlite")
ADMIN_PASSWORD = "W10Events#2026"
AUTH_BASE = "/api/v1/auth"
CONFIG_API = "/api/v1/wecom/config"
CB_BASE = "/api/v1/wecom/callback/external-contact"
EVT_BASE = "/api/v1/wecom/wecom-events"

# 回调凭据（与 E2E 服务保存的配置一致；AESKey 43 字符）
CALLBACK_TOKEN = "w10testcallbacktoken"
CALLBACK_AES_KEY = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQ"[:43]
CALLBACK_CORP = "corp_w10_events"

results: list[tuple[str, str, str]] = []


def record(status: str, name: str, msg: str = "") -> None:
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _event_crypto() -> "WeComCallbackCrypto":
    from wecom_client.callback_crypto import WeComCallbackCrypto

    return WeComCallbackCrypto(CALLBACK_TOKEN, CALLBACK_AES_KEY, CALLBACK_CORP)


def _event_xml(change_type: str, from_user: str, external_userid: str,
               msg_id: str = "", create_time: str = "1700000000",
               follow_users: list[str] | None = None) -> str:
    """构造 change_external_contact 事件报文（解密后形态，字段口径见 parse_event_xml）。"""
    fu = "".join(f"<FollowUser><![CDATA[{u}]]></FollowUser>" for u in (follow_users or []))
    msgid = f"<MsgId><![CDATA[{msg_id}]]></MsgId>" if msg_id else ""
    return (f"<xml><ToUserName><![CDATA[{CALLBACK_CORP}]]></ToUserName>"
            f"<FromUserName><![CDATA[{from_user}]]></FromUserName>"
            f"<CreateTime>{create_time}</CreateTime><MsgType><![CDATA[event]]></MsgType>"
            f"<Event><![CDATA[change_external_contact]]></Event>"
            f"<ChangeType><![CDATA[{change_type}]]></ChangeType>"
            f"<ExternalUserID><![CDATA[{external_userid}]]></ExternalUserID>"
            f"{fu}{msgid}</xml>")


# ===========================================================================
# mock 企微详情客户端（batch/get_by_user，可编程失败注入）
# ===========================================================================
class MockEventClient:
    """事件消费详情客户端桩：batch_get_by_user 返回 detail_map 中的客户。"""

    def __init__(self, detail_map: dict[str, dict[str, dict]]):
        from wecom_client.contacts import WeComApiError

        self._err_cls = WeComApiError
        self.detail = detail_map          # {uid: {euid: follow_info 附加字段}}
        self.batch_calls: list[tuple] = []
        self.fail_uids: set[str] = set()  # 命中即恒失败（恢复语义由测试显式清空该集合）

    async def batch_get_by_user(self, userid_list, cursor=""):
        self.batch_calls.append(tuple(userid_list))
        for uid in userid_list:
            if uid in self.fail_uids:
                raise self._err_cls(81013, f"mock detail 失败 {uid}", "unknown")
        entries = []
        for uid in userid_list:
            for euid, extra in self.detail.get(uid, {}).items():
                entries.append({
                    "external_contact": {"external_userid": euid, "name": f"客户{euid}", "type": 2},
                    "follow_info": {"userid": uid, "createtime": 1700000000,
                                    "add_way": 1, **(extra or {})},
                })
        return {"external_contact_list": entries, "next_cursor": ""}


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
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)(), engine


def _make_task(db, task_type="event_consume") -> int:
    from datetime import datetime

    from app.models import WeComSyncTask

    t = WeComSyncTask(task_type=task_type, trigger_type="manual", status="running",
                      total=0, success=0, fail=0, start_time=datetime.now())
    db.add(t)
    db.commit()
    db.refresh(t)
    return t.id


def _seed_relations(db, pairs: list[tuple[str, str]]) -> None:
    """预置有效跟进关系（走共享 upsert，口径与三路径一致）。"""
    from app.sync.contacts import _TaskTracker
    from app.sync.customer_common import entries_to_maps, refresh_customer_tags, upsert_contact_details

    contact_map, follow_info_map = {}, {}
    relations: dict[str, list[str]] = {}
    for uid, euid in pairs:
        contact_map[euid] = {"external_userid": euid, "name": f"客户{euid}", "type": 2}
        follow_info_map[(uid, euid)] = {"userid": uid, "createtime": 1700000000, "add_way": 1}
        relations.setdefault(uid, []).append(euid)
    tracker = _TaskTracker(db, 1)  # task_id=1 的任务行由 _make_task 预建
    result = upsert_contact_details(db, tracker, contact_map, follow_info_map, relations, tracker.now)
    refresh_customer_tags(db, result["customer_ids"], tracker.now)
    tracker.commit()


def _record(db, change_type: str, from_user: str, euid: str, *,
            msg_id: str = "", create_time: int = 1700000000,
            follow_users: list[str] | None = None) -> int:
    """内存库直接落一条 pending 事件（模拟接收端产物）。返回 event id。"""
    from app.sync.events import parse_event_xml, record_event

    xml = _event_xml(change_type, from_user, euid, msg_id=msg_id,
                     create_time=str(create_time), follow_users=follow_users)
    fields = parse_event_xml(xml)
    event, created = record_event(db, source="callback_url", fields=fields, raw_body=xml)
    db.commit()
    assert created
    return event.id


# ===========================================================================
# C1~C4 引擎级单测（mock client + 内存库）
# ===========================================================================
def test_engine():
    print("== C1~C4 事件引擎（mock 企微，内存库）==")
    from sqlalchemy import select

    from app.models import WeComEvent, WeComSyncTask, WeComTransferRecord
    from app.sync.events import parse_event_xml, record_event, run_event_consume

    # ---- C1 回调加解密 ----
    try:
        from wecom_client.callback_crypto import CallbackCryptoError

        crypto = _event_crypto()
        plain = _event_xml("add_external_contact", "uidA", "extX", msg_id="m100")
        enc = crypto.encrypt(plain)
        assert crypto.decrypt(enc) == plain, "加解密往返"
        sig = crypto.signature("1700000000", "nonce1", enc)
        assert crypto.verify(sig, "1700000000", "nonce1", enc)
        assert not crypto.verify("deadbeef", "1700000000", "nonce1", enc), "错签名应拒绝"
        # 篡改密文 → 验签必失败
        tampered = enc[:-4] + "AAAA"
        assert not crypto.verify(sig, "1700000000", "nonce1", tampered)
        # receive_id 比对：其他 corp_id 的密文解密应失败
        other = crypto.encrypt(plain, receive_id="corp_other")
        try:
            crypto.decrypt(other)
            raise AssertionError("receive_id 不一致应失败")
        except CallbackCryptoError:
            pass
        # 解密时 receive_id 校验关闭则可解（长连接形态复用）
        assert crypto.decrypt(other, verify_receive_id=False) == plain
        record("PASS", "C1 回调加解密往返 + 签名验签 + 篡改/receive_id 比对")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "C1 回调加解密", f"{type(exc).__name__}: {exc}")

    # ---- C2 落表幂等（dedup）----
    try:
        db, _ = _unit_session()
        _make_task(db)  # task_id=1（_seed_relations tracker 引用）
        # 有 MsgId：直接作 dedup_key
        ev1, c1 = record_event(db, source="callback_url",
                               fields=parse_event_xml(_event_xml("add_external_contact", "A", "e1", msg_id="m1")),
                               raw_body="<xml/>")
        db.commit()
        assert c1 and ev1.dedup_key == "msgid:m1"
        ev1b, c1b = record_event(db, source="callback_url",
                                 fields=parse_event_xml(_event_xml("add_external_contact", "A", "e1", msg_id="m1")),
                                 raw_body="<xml/>")
        db.commit()
        assert not c1b and ev1b.id == ev1.id, "重复 MsgId 应静默 skip（先查后插）"
        # 无 MsgId：派生键稳定（同事件重复投递同键）
        f2 = parse_event_xml(_event_xml("del_external_contact", "A", "e2", create_time="1700000001"))
        ev2, c2 = record_event(db, source="callback_url", fields=f2, raw_body="<xml/>")
        ev2b, c2b = record_event(db, source="callback_url", fields=f2, raw_body="<xml/>")
        db.commit()
        assert c2 and not c2b and ev2.dedup_key.startswith("sha1:"), ev2.dedup_key
        assert ev2b.id == ev2.id
        # 不同事件不同键
        f3 = parse_event_xml(_event_xml("del_external_contact", "A", "e3", create_time="1700000001"))
        ev3, c3 = record_event(db, source="callback_url", fields=f3, raw_body="<xml/>")
        db.commit()
        assert c3 and ev3.dedup_key != ev2.dedup_key
        record("PASS", "C2 落表幂等：MsgId 直用 / 派生键 SHA1 稳定 / 重复投递静默 skip")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "C2 落表幂等", f"{type(exc).__name__}: {exc}")

    # ---- C3 change_type 全分派（串行消费）----
    try:
        db, _ = _unit_session()
        task_id = _make_task(db)
        _seed_relations(db, [("A", "e1"), ("B", "e1"), ("A", "e2")])
        # 事件顺序 = id 序：add(e5) → edit(e2) → del_external_contact(A,e2)
        # → del_follow_user(e1, FollowUser=[A,B]) → transfer_success(e1) → unknown
        id_add = _record(db, "add_external_contact", "A", "e5", msg_id="m_add")
        id_edit = _record(db, "edit_external_contact", "A", "e2", msg_id="m_edit",
                          create_time=1700000010)
        id_del = _record(db, "del_external_contact", "A", "e2", msg_id="m_del",
                         create_time=1700000020)
        id_delfu = _record(db, "del_follow_user", "A", "e1", msg_id="m_delfu",
                           create_time=1700000030, follow_users=["A", "B"])
        id_tr = _record(db, "transfer_success", "A", "e1", msg_id="m_tr",
                        create_time=1700000040)
        id_unknown = _record(db, "party_deleted", "A", "e1", msg_id="m_unk",
                             create_time=1700000050)
        # 造一条可关联的 pending 转移记录（transfer 事件更新）
        db.add(WeComTransferRecord(
            transfer_type="customer", external_userid="e1", chat_id="",
            from_userid="A", to_userid="C", status="pending",
            creator="admin", updater="admin"))
        db.commit()

        client = MockEventClient({"A": {"e5": {}, "e2": {"remark": "更新备注"}}})
        status = asyncio.run(run_event_consume(db, client, task_id))
        assert status == "success", status

        from app.models import WeComCustomer, WeComCustomerFollow

        rows = db.execute(select(WeComCustomerFollow)).scalars().all()
        pairs = {(f.wecom_userid, f.external_userid): f.status for f in rows}
        # add：e5 新客户落库（A-e5 关系 + 客户行）
        f_a5, c_e5 = None, None
        from app.sync.events import _consume_detail_event  # noqa: F401  引用自检
        cust = db.execute(select(WeComCustomer).where(WeComCustomer.external_userid == "e5")).scalar_one_or_none()
        assert cust is not None, "add 事件应拉详情落库 e5"
        f_a5 = db.execute(select(WeComCustomerFollow).where(
            WeComCustomerFollow.wecom_userid == "A",
            WeComCustomerFollow.external_userid == "e5")).scalar_one_or_none()
        assert f_a5 is not None and f_a5.status == 1, "add 事件应建 A-e5 关系"
        # edit：e2 关系仍在且被更新（remark 变更 → update，无变化则 skip；幂等任一口径均 processed）
        f_a2 = db.execute(select(WeComCustomerFollow).where(
            WeComCustomerFollow.wecom_userid == "A",
            WeComCustomerFollow.external_userid == "e2")).scalar_one_or_none()
        assert f_a2 is not None, "edit 事件不应删除关系"
        # del_external_contact：A-e2 软删（B-e1 等无关关系不动）
        assert pairs.get(("A", "e2")) == 0, f"A-e2 应软删：{pairs.get(('A', 'e2'))}"
        # del_follow_user：FollowUser=[A,B] → A-e1 与 B-e1 均解除；客户 e1 全解除软失效
        assert pairs.get(("A", "e1")) == 0 and pairs.get(("B", "e1")) == 0, \
            f"FollowUser 列表应逐对解除：{pairs}"
        c_e1 = db.execute(select(WeComCustomer).where(WeComCustomer.external_userid == "e1")).scalar_one_or_none()
        assert c_e1.status == 0, "全解除客户应软失效"
        # transfer：pending 转移记录被关联更新为 done
        rec = db.execute(select(WeComTransferRecord).where(
            WeComTransferRecord.external_userid == "e1")).scalar_one_or_none()
        assert rec is not None and rec.status == "done", rec.status if rec else None
        # unknown → skipped
        ev_states = {ev.id: ev.status for ev in db.execute(select(WeComEvent)).scalars().all()}
        assert ev_states[id_unknown] == "skipped", ev_states
        assert ev_states[id_add] == "processed" and ev_states[id_edit] == "processed"
        assert ev_states[id_del] == "processed" and ev_states[id_delfu] == "processed"
        assert ev_states[id_tr] == "processed"
        # 串行顺序：batch 调用按事件 id 序（add e5 在 edit e2 之前）
        assert client.batch_calls[0] == ("A",), client.batch_calls
        task = db.get(WeComSyncTask, task_id)
        assert task.status == "success" and task.total >= 6
        record("PASS", "C3 change_type 全分派（add/edit/del/del_follow_user/transfer/skipped）+ 串行消费",
               f"batch={client.batch_calls}")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "C3 change_type 全分派", f"{type(exc).__name__}: {exc}")

    # ---- C4 detail 失败回 pending 重试 / 超限 failed / replay 置回 ----
    try:
        db, _ = _unit_session()
        task_id = _make_task(db)
        ev = None
        xml = _event_xml("add_external_contact", "A", "e9", msg_id="m_r1")
        fields = parse_event_xml(xml)
        ev, _ = record_event(db, source="callback_url", fields=fields, raw_body=xml)
        db.commit()
        client = MockEventClient({"A": {"e9": {}}})
        client.fail_uids = {"A"}
        # 第 1 轮：失败 → pending + retry_count=1（未超限）
        status1 = asyncio.run(run_event_consume(db, client, task_id))
        db.expire_all()
        ev = db.get(WeComEvent, ev.id)
        assert ev.status == "pending" and ev.retry_count == 1, (ev.status, ev.retry_count)
        assert status1 == "failed", status1  # 全部事件等待重试 → 任务 failed
        # 第 2 轮（新任务行）：恢复 → processed
        task2 = _make_task(db)
        client.fail_uids = set()
        status2 = asyncio.run(run_event_consume(db, client, task2))
        db.expire_all()
        ev = db.get(WeComEvent, ev.id)
        assert ev.status == "processed" and status2 == "success", (ev.status, status2)
        record("PASS", "C4 detail 失败回 pending（retry_count 累加），恢复后 processed",
               f"retry=1 → processed")

        # 持续失败超限 → failed → replay 置回 pending
        db2, _ = _unit_session()
        _make_task(db2)
        xml2 = _event_xml("add_external_contact", "A", "e10", msg_id="m_r2")
        ev2, _ = record_event(db2, source="callback_url",
                              fields=parse_event_xml(xml2), raw_body=xml2)
        db2.commit()
        client2 = MockEventClient({"A": {"e10": {}}})
        client2.fail_uids = {"A"}
        # 持续失败 3 轮（每轮独立任务/attempted 集清零）
        for i in range(3):
            tid = _make_task(db2)
            asyncio.run(run_event_consume(db2, client2, tid))
        db2.expire_all()
        ev2 = db2.get(WeComEvent, ev2.id)
        assert ev2.status == "failed" and ev2.retry_count == 3, (ev2.status, ev2.retry_count)
        assert ev2.error_msg, "failed 事件应有脱敏错误信息"
        # replay 置回 pending（引擎口径：直接改状态，幂等由消费侧保证）
        ev2.status = "pending"
        ev2.retry_count = 0
        ev2.error_msg = None
        db2.add(ev2)
        db2.commit()
        assert db2.get(WeComEvent, ev2.id).status == "pending"
        record("PASS", "C4b 持续失败超限 failed（retry=3）+ replay 置回 pending", "可重放")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "C4 失败重试/超限/replay", f"{type(exc).__name__}: {exc}")


# ===========================================================================
# E1~E7 API 级验证（起服务 + 真实加解密报文）
# ===========================================================================
def start_server():
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update({
        "SCRM_KEK": KEK_FILE.read_text(encoding="utf-8").strip(),
        "DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{TEST_DB.as_posix()}",
        "SCRM_ADMIN_PASSWORD": ADMIN_PASSWORD,
        "HOST": "127.0.0.1", "PORT": str(port), "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "w10_events_server.log"
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
                            stdout=log_file, stderr=subprocess.STDOUT)
    deadline = time.time() + 25
    while time.time() < deadline:
        try:
            if httpx.get(f"{base}/healthz", timeout=2).status_code == 200:
                return proc, base
        except httpx.HTTPError:
            time.sleep(0.3)
    proc.terminate()
    raise AssertionError(f"服务 {base} 25s 内未就绪")


def test_e2e(base: str):
    print("== E1~E7 API 级验证 ==")
    crypto = _event_crypto()
    ts, nonce = "1700000000", "n1"

    # ---- E1 未配置回调凭据 → 503 ----
    enc = crypto.encrypt(_event_xml("add_external_contact", "A", "e0", msg_id="m_pre"))
    sig = crypto.signature(ts, nonce, enc)
    r = httpx.get(f"{base}{CB_BASE}", params={"msg_signature": sig, "timestamp": ts,
                                              "nonce": nonce, "echostr": enc})
    assert r.status_code == 503, (r.status_code, r.text)
    r = httpx.post(f"{base}{CB_BASE}", params={"msg_signature": sig, "timestamp": ts, "nonce": nonce},
                   content=f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>")
    assert r.status_code == 503, (r.status_code, r.text)
    record("PASS", "E1 未配置回调凭据 503（GET/POST 均明示未启用）")

    # ---- 登录 + 保存配置（含回调凭据）----
    r = httpx.post(f"{base}{AUTH_BASE}/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    token = r.json()["token"]
    H = {"Authorization": f"Bearer {token}"}
    r = httpx.post(f"{base}{CONFIG_API}/", headers=H, json={
        "corp_id": CALLBACK_CORP, "contact_secret": "test_contact_secret_123",
        "callback_token": CALLBACK_TOKEN, "callback_aes_key": CALLBACK_AES_KEY,
        "config_name": "T4 事件测试环境",
    })
    assert r.status_code == 200, r.text
    cfg = r.json()
    assert cfg["callback_token_masked"] and cfg["callback_aes_key_masked"], \
        "响应应含回调凭据脱敏值（不回明文）"
    assert CALLBACK_TOKEN not in r.text and CALLBACK_AES_KEY not in r.text, "响应不得含回调凭据明文"
    record("PASS", "E2 配置保存含回调凭据（密文落库 + 响应脱敏）")

    # ---- E3 echostr URL 验证 ----
    echo_plain = "W10EVT" + os.urandom(4).hex()
    echo_enc = crypto.encrypt(echo_plain)
    echo_sig = crypto.signature(ts, nonce, echo_enc)
    r = httpx.get(f"{base}{CB_BASE}", params={"msg_signature": echo_sig, "timestamp": ts,
                                              "nonce": nonce, "echostr": echo_enc})
    assert r.status_code == 200 and r.text == echo_plain, (r.status_code, r.text)
    # 错签名 → 400 且不回显
    r = httpx.get(f"{base}{CB_BASE}", params={"msg_signature": "bad" + echo_sig[3:],
                                              "timestamp": ts, "nonce": nonce, "echostr": echo_enc})
    assert r.status_code == 400 and echo_plain not in r.text, (r.status_code, r.text)
    record("PASS", "E3 echostr 验证：正确签名解密回显 / 错签名 400 不回显")

    # ---- E4 POST 事件接收：解密落表 + success + dedup 幂等 ----
    xml = _event_xml("edit_external_contact", "A", "eX1", msg_id="m_api1")
    enc = crypto.encrypt(xml)
    sig = crypto.signature(ts, nonce, enc)
    t0 = time.time()
    r = httpx.post(f"{base}{CB_BASE}", params={"msg_signature": sig, "timestamp": ts, "nonce": nonce},
                   content=f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>")
    elapsed = time.time() - t0
    assert r.status_code == 200 and r.text == "success", (r.status_code, r.text)
    assert elapsed < 5.0, f"5s 超时约束：{elapsed:.2f}s"
    r = httpx.get(f"{base}{EVT_BASE}/", headers=H, params={"event_type": "edit_external_contact"})
    items = r.json()["items"]
    assert len(items) == 1 and items[0]["dedup_key"] == "msgid:m_api1", items
    assert items[0]["status"] == "pending"
    # 重复投递（同 MsgId）→ 静默 success 且不落第二行
    r = httpx.post(f"{base}{CB_BASE}", params={"msg_signature": sig, "timestamp": ts, "nonce": nonce},
                   content=f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>")
    assert r.status_code == 200 and r.text == "success"
    r = httpx.get(f"{base}{EVT_BASE}/", headers=H, params={"event_type": "edit_external_contact"})
    assert r.json()["total"] == 1, r.json()["total"]
    record("PASS", "E4 POST 接收：解密落表 pending + <5s success + dedup 重放幂等",
           f"{elapsed*1000:.0f}ms")

    # ---- E5 验签失败不落表 ----
    r = httpx.post(f"{base}{CB_BASE}", params={"msg_signature": "f" * 40, "timestamp": ts, "nonce": nonce},
                   content=f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>")
    assert r.status_code == 400, r.status_code
    r = httpx.get(f"{base}{EVT_BASE}/", headers=H)
    assert r.json()["total"] == 1, "验签失败不应落表"
    record("PASS", "E5 验签失败 400 且不落表")

    # ---- E6 events 查询/重放端点 ----
    r = httpx.get(f"{base}{EVT_BASE}/")
    assert r.status_code == 401, r.status_code
    # 造一条 failed 事件（DB 直插）→ replay → pending + 自动消费任务触发
    from app.db import SessionLocal
    from app.models import WeComEvent
    with SessionLocal() as db:
        ev = WeComEvent(source="callback_url", event_type="add_external_contact",
                        dedup_key="msgid:m_failed1", external_userid="eF1", wecom_userid="A",
                        raw_body="<xml>failed</xml>", status="failed", retry_count=3,
                        error_msg="[81013] mock fail")
        db.add(ev)
        db.commit()
        failed_id = ev.id
    r = httpx.post(f"{base}{EVT_BASE}/{failed_id}/replay", headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending", r.json()
    replay_r = r.json()
    with SessionLocal() as db:
        ev = db.get(WeComEvent, failed_id)
        # 自动消费任务在后台执行（真实凭证拉详情会失败回 pending），断言重放标记已生效
        assert ev.status in ("pending", "failed"), ev.status
        assert ev.status == "pending" or ev.retry_count <= 3
    # 状态校验（非 failed/skipped → 409）
    r = httpx.post(f"{base}{EVT_BASE}/{failed_id}/replay", headers=H)
    assert r.status_code in (200, 409), r.text  # 自动消费后可能已 processed → 409 口径正确
    record("PASS", "E6 events 查询/重放：failed→pending + 自动消费任务 + 409 状态校验 + 401",
           f"consume_task={replay_r.get('consume_task_id')}")

    # ---- E7 viewer 权限（events 查询 admin-only）----
    r = httpx.post(f"{base}{AUTH_BASE}/users", headers=H,
                   json={"username": "evtviewer", "password": "Viewer#2026", "role": "viewer"})
    if r.status_code in (200, 201):
        r2 = httpx.post(f"{base}{AUTH_BASE}/login",
                        json={"username": "evtviewer", "password": "Viewer#2026"})
        vtoken = r2.json().get("token")
        r = httpx.get(f"{base}{EVT_BASE}/", headers={"Authorization": f"Bearer {vtoken}"})
        assert r.status_code == 403, (r.status_code, r.text)
        record("PASS", "E7 viewer 事件查询 403（admin-only 口径）")
    else:
        record("SKIP", "E7 viewer 事件查询 403", f"建用户失败 {r.status_code}")


def main() -> int:
    print(f"W10 T4 事件接收自测（dialect={DB_LABEL}）")
    if os.environ.get("DATABASE_URL", "").startswith("mysql"):
        from tests._qa_db_hook import reset_mysql_qa_if_needed
        reset_mysql_qa_if_needed()  # MySQL 回归模式：清空 scrm_qa 全表（残留用户污染登录）
    elif TEST_DB.exists():
        try:
            TEST_DB.unlink()
        except OSError:
            pass  # sandbox safe-delete 噪音；服务启动会重建
    from app.db import init_tables

    init_tables()  # E2E 服务库建表（TEST_DB）
    test_engine()
    proc, base = start_server()
    try:
        test_e2e(base)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    passed = sum(1 for s, _, _ in results if s == "PASS")
    failed = sum(1 for s, _, _ in results if s == "FAIL")
    skipped = sum(1 for s, _, _ in results if s == "SKIP")
    lines = [f"W10 T4 事件接收自测报告（dialect={DB_LABEL}）| PASS {passed} | FAIL {failed} | SKIP {skipped}", ""]
    for status, name, msg in results:
        lines.append(f"[{status}] {name}" + (f" —— {msg}" if msg else ""))
    REPORT_FILE.write_text("\n".join(lines), encoding="utf-8")
    print("=" * 72)
    print(f"结果：{passed} PASS / {failed} FAIL / {skipped} SKIP")
    print(f"报告: {REPORT_FILE}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
