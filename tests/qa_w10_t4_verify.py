# -*- coding: utf-8 -*-
"""QA 独立验证：W10 T4 事件接收端（QA: Edward，与工程师自测互补的角度）。

W1  真实并发投递幂等：同 MsgId 报文 8 线程并发 POST → 全部 success 且只落一行
    （record_event 先查后插 + IntegrityError 兜底在真实并发窗口下成立）
W2  验签失败三变体不落表：错签名 / 篡改密文 / receive_id 不匹配（异 corp 加密）→ 400
W3  无 MsgId 派生键稳定：同明文事件重新加密（不同 nonce/ts）二次投递 → 只落一行
W4  replay 状态机全口径：failed→pending / skipped→pending / processed→409 / 不存在→404
W5  del_follow_user 与 T3 delta 解除口径交叉：同构数据走 del_follow_user 事件消费，
    软删/客户软失效/无关行不动逐项对照 release_stale_follows 直接调用结果（同源函数，
    事件路径行为级验证）
W6  echostr 正确回显 + 5s 约束实测值（3 次投递取最大耗时入报告）

运行（在 wecom-admin 目录下）::

    python tests/qa_w10_t4_verify.py                 # sqlite
    SCRM_TEST_DATABASE_URL=mysql+pymysql://... python tests/qa_w10_t4_verify.py
"""
import asyncio
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w10_t4_verify.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w10_t4_verify_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")
os.environ["SCRM_SYNC_RETRY_BASE"] = "0.05"
os.environ["SCRM_SYNC_RETRY_MAX"] = "2"

DB_LABEL = os.environ.get("SCRM_TEST_DB_LABEL", "sqlite")

CB_BASE = "/api/v1/wecom/callback/external-contact"
EVT_BASE = "/api/v1/wecom/wecom-events"
AUTH_BASE = "/api/v1/auth"
CONFIG_API = "/api/v1/wecom/config"

CALLBACK_TOKEN = "w10qaverifytoken0"
CALLBACK_AES_KEY = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"[:43]
CALLBACK_CORP = "corp_w10_qa_verify"

ADMIN_PASSWORD = "T4Verify#2026"

results: list[tuple[str, str, str]] = []
MAX_POST_MS = 0.0


def record(status: str, name: str, msg: str = "") -> None:
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def scenario(name: str):
    def deco(fn):
        def wrapper(*a, **kw):
            try:
                fn(*a, **kw)
                record("PASS", name)
            except AssertionError as exc:
                record("FAIL", name, str(exc)[:400])
            except Exception as exc:  # noqa: BLE001
                record("FAIL", name, f"异常 {type(exc).__name__}: {exc}")
        return wrapper
    return deco


def _event_crypto(receive_id: str = CALLBACK_CORP):
    from wecom_client.callback_crypto import WeComCallbackCrypto

    return WeComCallbackCrypto(CALLBACK_TOKEN, CALLBACK_AES_KEY, receive_id)


def _event_xml(change_type: str, from_user: str, external_userid: str,
               msg_id: str = "", create_time: str = "1700000000",
               follow_users: list[str] | None = None) -> str:
    fu = "".join(f"<FollowUser><![CDATA[{u}]]></FollowUser>" for u in (follow_users or []))
    msgid = f"<MsgId><![CDATA[{msg_id}]]></MsgId>" if msg_id else ""
    return (f"<xml><ToUserName><![CDATA[{CALLBACK_CORP}]]></ToUserName>"
            f"<FromUserName><![CDATA[{from_user}]]></FromUserName>"
            f"<CreateTime>{create_time}</CreateTime><MsgType><![CDATA[event]]></MsgType>"
            f"<Event><![CDATA[change_external_contact]]></Event>"
            f"<ChangeType><![CDATA[{change_type}]]></ChangeType>"
            f"<ExternalUserID><![CDATA[{external_userid}]]></ExternalUserID>"
            f"{fu}{msgid}</xml>")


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


# ===========================================================================
# W5 引擎级：del_follow_user 与 T3 delta 解除口径交叉（内存库对照）
# ===========================================================================
@scenario("W5 del_follow_user 与 delta 解除口径交叉：软删/软失效/无关行不动逐项一致")
def w5_delfu_vs_delta():
    from sqlalchemy import select

    from app.models import WeComCustomer, WeComCustomerFollow
    from app.sync.contacts import _TaskTracker
    from app.sync.customer_common import entries_to_maps, refresh_customer_tags, upsert_contact_details
    from app.sync.customer_delta import release_stale_follows as delta_release
    from app.sync.events import _consume_delete_event, parse_event_xml, record_event

    def _seed(db):
        # _TaskTracker/_consume_delete_event 引用 task_id=1，先建任务行
        from app.models import WeComSyncTask

        db.add(WeComSyncTask(task_type="event_consume", trigger_type="manual", status="running",
                             total=0, success=0, fail=0, start_time=datetime.now()))
        db.commit()
        contact_map, follow_info_map = {}, {}
        relations: dict[str, list[str]] = {}
        for uid, euid in [("A", "e1"), ("B", "e1"), ("A", "e2"), ("C", "e3")]:
            contact_map[euid] = {"external_userid": euid, "name": f"客户{euid}", "type": 2}
            follow_info_map[(uid, euid)] = {"userid": uid, "createtime": 1700000000, "add_way": 1}
            relations.setdefault(uid, []).append(euid)
        tracker = _TaskTracker(db, 1)
        r = upsert_contact_details(db, tracker, contact_map, follow_info_map, relations, tracker.now)
        refresh_customer_tags(db, r["customer_ids"], tracker.now)
        tracker.commit()

    def _pairs(db):
        rows = db.execute(select(WeComCustomerFollow)).scalars().all()
        return {(f.wecom_userid, f.external_userid): f.status for f in rows}

    # 路径 A：del_follow_user 事件消费
    dbA, _ = _unit_session()
    _seed(dbA)
    xml = _event_xml("del_follow_user", "A", "e1", msg_id="w5a",
                     follow_users=["A", "B"])
    ev, _ = record_event(dbA, source="callback_url",
                         fields=parse_event_xml(xml), raw_body=xml)
    dbA.commit()
    trackerA = _TaskTracker(dbA, 1)
    _consume_delete_event(dbA, trackerA, ev, datetime.now())
    trackerA.commit()

    # 路径 B：T3 delta 直接调 release_stale_follows（显式模式，同参数对）
    dbB, _ = _unit_session()
    _seed(dbB)
    trackerB = _TaskTracker(dbB, 1)
    delta_release(dbB, trackerB, {("A", "e1"), ("B", "e1")}, datetime.now())
    trackerB.commit()

    pa, pb = _pairs(dbA), _pairs(dbB)
    # 核心口径：FollowUser=[A,B] → A-e1/B-e1 软删；A-e2/C-e3 无关不动；e1 全解除软失效
    expect = {("A", "e1"): 0, ("B", "e1"): 0, ("A", "e2"): 1, ("C", "e3"): 1}
    assert pa == expect, f"del_follow_user 口径异常：{pa}"
    assert pa == pb, f"事件路径与 delta 解除口径不一致：\n事件={pa}\ndelta={pb}"
    ca = dbA.execute(select(WeComCustomer).where(
        WeComCustomer.external_userid == "e1")).scalar_one()
    cb = dbB.execute(select(WeComCustomer).where(
        WeComCustomer.external_userid == "e1")).scalar_one()
    assert ca.status == 0 and cb.status == 0, (ca.status, cb.status)
    c2a = dbA.execute(select(WeComCustomer).where(
        WeComCustomer.external_userid == "e2")).scalar_one()
    assert c2a.status == 1, "部分解除客户不应软失效"


# ===========================================================================
# API 级：并发投递 / 验签变体 / replay 状态机 / 5s 实测
# ===========================================================================
def start_server():
    import socket
    import subprocess

    import httpx

    def _free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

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
    log_path = LOG_DIR / "t4_verify_server.log"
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


def _post_event(httpx, base, crypto, xml, ts="1700000000", nonce="n1"):
    enc = crypto.encrypt(xml)
    sig = crypto.signature(ts, nonce, enc)
    t0 = time.time()
    r = httpx.post(f"{base}{CB_BASE}", params={"msg_signature": sig, "timestamp": ts,
                                               "nonce": nonce},
                   content=f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>")
    ms = (time.time() - t0) * 1000
    return r, ms


@scenario("W1 真实并发投递幂等：同 MsgId 8 线程并发 POST → 全 success 且只落一行")
def w1_concurrent_dedup(httpx, base, crypto, headers):
    global MAX_POST_MS
    xml = _event_xml("edit_external_contact", "A", "w1x", msg_id="w1_concurrent_1")
    enc = crypto.encrypt(xml)
    sig = crypto.signature("1700000000", "nW1", enc)
    body = f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>"

    def _post(_i):
        t0 = time.time()
        r = httpx.post(f"{base}{CB_BASE}",
                       params={"msg_signature": sig, "timestamp": "1700000000", "nonce": "nW1"},
                       content=body)
        return r.status_code, r.text, (time.time() - t0) * 1000

    with ThreadPoolExecutor(max_workers=8) as pool:
        outs = list(pool.map(_post, range(8)))
    codes = {o[0] for o in outs}
    assert codes == {200}, f"并发投递出现非 200：{outs}"
    assert all(o[1] == "success" for o in outs), outs
    MAX_POST_MS = max(MAX_POST_MS, max(o[2] for o in outs))
    r = httpx.get(f"{base}{EVT_BASE}/", headers=headers,
                  params={"event_type": "edit_external_contact"})
    items = [x for x in r.json()["items"] if x["dedup_key"] == "msgid:w1_concurrent_1"]
    assert r.json()["total"] >= 1
    assert len(items) == 1, f"并发同 MsgId 应只落一行：{len(items)}"


@scenario("W2 验签失败三变体不落表：错签名 / 篡改密文 / 异 corp receive_id")
def w2_sig_fail_variants(httpx, base, crypto, headers):
    xml = _event_xml("add_external_contact", "A", "w2x", msg_id="w2_sig")
    enc = crypto.encrypt(xml)
    sig = crypto.signature("1700000000", "nW2", enc)
    body = f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>"
    before = httpx.get(f"{base}{EVT_BASE}/", headers=headers).json()["total"]

    # ① 错签名
    r = httpx.post(f"{base}{CB_BASE}", params={"msg_signature": "f" * 40,
                                               "timestamp": "1700000000", "nonce": "nW2"},
                   content=body)
    assert r.status_code == 400, f"错签名应 400：{r.status_code}"
    # ② 篡改密文（签名对原密文有效，密文被改）
    tampered_body = f"<xml><Encrypt><![CDATA[{enc[:-4]}AAAA]]></Encrypt></xml>"
    r = httpx.post(f"{base}{CB_BASE}", params={"msg_signature": sig,
                                               "timestamp": "1700000000", "nonce": "nW2"},
                   content=tampered_body)
    assert r.status_code == 400, f"篡改密文应 400：{r.status_code}"
    # ③ receive_id 不匹配（其他 corp 的 AES key 加密 → 解密 receive_id 校验失败）
    other_crypto = _event_crypto(receive_id="corp_other_w10")
    other_enc = other_crypto.encrypt(xml)
    other_sig = crypto.signature("1700000000", "nW2", other_enc)
    r = httpx.post(f"{base}{CB_BASE}", params={"msg_signature": other_sig,
                                               "timestamp": "1700000000", "nonce": "nW2"},
                   content=f"<xml><Encrypt><![CDATA[{other_enc}]]></Encrypt></xml>")
    assert r.status_code == 400, f"receive_id 不匹配应 400：{r.status_code}"
    after = httpx.get(f"{base}{EVT_BASE}/", headers=headers).json()["total"]
    assert after == before, f"验签失败不应落表：{before} → {after}"


@scenario("W3 无 MsgId 派生键稳定：同明文重新加密（不同 nonce/ts）二次投递只落一行")
def w3_derived_key(httpx, base, crypto, headers):
    global MAX_POST_MS
    xml = _event_xml("del_external_contact", "A", "w3x", create_time="1700000099")
    r1, ms1 = _post_event(httpx, base, crypto, xml, ts="1700000000", nonce="nW3a")
    assert r1.status_code == 200 and r1.text == "success", (r1.status_code, r1.text)
    r2, ms2 = _post_event(httpx, base, crypto, xml, ts="1700001234", nonce="nW3b")
    assert r2.status_code == 200 and r2.text == "success", (r2.status_code, r2.text)
    MAX_POST_MS = max(MAX_POST_MS, ms1, ms2)
    r = httpx.get(f"{base}{EVT_BASE}/", headers=headers,
                  params={"event_type": "del_external_contact"})
    items = [x for x in r.json()["items"] if x["external_userid"] == "w3x"]
    assert len(items) == 1, f"同明文不同封装应只落一行：{len(items)}"
    assert items[0]["dedup_key"].startswith("sha1:"), items[0]["dedup_key"]


@scenario("W4 replay 状态机全口径：failed/skipped→pending、processed→409、不存在→404")
def w4_replay_state_machine(httpx, base, headers):
    from app.db import SessionLocal
    from app.models import WeComEvent

    def _insert(status: str, key: str) -> int:
        with SessionLocal() as db:
            ev = WeComEvent(source="callback_url", event_type="add_external_contact",
                            dedup_key=f"msgid:{key}", external_userid="eW4",
                            wecom_userid="A", raw_body="<xml>W4</xml>",
                            status=status, retry_count=3 if status == "failed" else 0,
                            error_msg="[81013] mock" if status == "failed" else None)
            db.add(ev)
            db.commit()
            return ev.id

    # failed → pending
    fid = _insert("failed", "w4_failed")
    r = httpx.post(f"{base}{EVT_BASE}/{fid}/replay", headers=headers)
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text
    # skipped → pending
    sid = _insert("skipped", "w4_skipped")
    r = httpx.post(f"{base}{EVT_BASE}/{sid}/replay", headers=headers)
    assert r.status_code == 200 and r.json()["status"] == "pending", \
        f"skipped 应可 replay：{r.status_code} {r.text}"
    # processed → 409（replay 后自动消费可能已处理一条：造新的 processed 行）
    pid = _insert("processed", "w4_processed")
    r = httpx.post(f"{base}{EVT_BASE}/{pid}/replay", headers=headers)
    assert r.status_code == 409, f"processed 应 409：{r.status_code} {r.text}"
    # 不存在 → 404
    r = httpx.post(f"{base}{EVT_BASE}/999999/replay", headers=headers)
    assert r.status_code == 404, f"不存在应 404：{r.status_code}"


@scenario("W6 echostr 回显 + 5s 约束实测（最大耗时入报告）")
def w6_echo_and_latency(httpx, base, crypto, headers):
    global MAX_POST_MS
    # echostr 正确回显
    echo_plain = "W10QA" + os.urandom(4).hex()
    echo_enc = crypto.encrypt(echo_plain)
    echo_sig = crypto.signature("1700000000", "nW6", echo_enc)
    r = httpx.get(f"{base}{CB_BASE}", params={"msg_signature": echo_sig,
                                              "timestamp": "1700000000", "nonce": "nW6",
                                              "echostr": echo_enc})
    assert r.status_code == 200 and r.text == echo_plain, (r.status_code, r.text)
    # 错签名不回显
    r = httpx.get(f"{base}{CB_BASE}", params={"msg_signature": "bad" + echo_sig[3:],
                                              "timestamp": "1700000000", "nonce": "nW6",
                                              "echostr": echo_enc})
    assert r.status_code == 400 and echo_plain not in r.text
    # 3 次投递耗时实测（<5s 约束）
    for i in range(3):
        xml = _event_xml("edit_external_contact", "A", f"w6x{i}", msg_id=f"w6_msg_{i}")
        r, ms = _post_event(httpx, base, crypto, xml, ts="1700000000", nonce=f"nW6_{i}")
        assert r.status_code == 200 and r.text == "success", (r.status_code, r.text)
        assert ms < 5000, f"5s 约束：第 {i + 1} 次 {ms:.0f}ms"
        MAX_POST_MS = max(MAX_POST_MS, ms)


def main() -> int:
    import httpx

    print(f"W10 T4 QA 独立验证（dialect={DB_LABEL}）")
    print("=" * 72)

    if os.environ.get("DATABASE_URL", "").startswith("mysql"):
        from tests._qa_db_hook import reset_mysql_qa_if_needed
        reset_mysql_qa_if_needed()
    elif TEST_DB.exists():
        try:
            TEST_DB.unlink()
        except OSError:
            pass  # sandbox safe-delete 噪音；服务启动会重建

    from app.db import init_tables
    init_tables()

    # 引擎级（内存库）
    w5_delfu_vs_delta()

    # API 级
    proc, base = start_server()
    try:
        crypto = _event_crypto()
        r = httpx.post(f"{base}{AUTH_BASE}/login",
                       json={"username": "admin", "password": ADMIN_PASSWORD})
        token = r.json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        # 保存回调凭据配置
        r = httpx.post(f"{base}{CONFIG_API}/", headers=headers, json={
            "corp_id": CALLBACK_CORP, "contact_secret": "qa_t4_contact_secret",
            "callback_token": CALLBACK_TOKEN, "callback_aes_key": CALLBACK_AES_KEY,
            "config_name": "T4 QA 独立验证",
        })
        assert r.status_code == 200, r.text

        w1_concurrent_dedup(httpx, base, crypto, headers)
        w2_sig_fail_variants(httpx, base, crypto, headers)
        w3_derived_key(httpx, base, crypto, headers)
        w4_replay_state_machine(httpx, base, headers)
        w6_echo_and_latency(httpx, base, crypto, headers)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            proc.kill()

    passed = sum(1 for s, _, _ in results if s == "PASS")
    failed = sum(1 for s, _, _ in results if s == "FAIL")
    print("=" * 72)
    print(f"结果：{passed} PASS / {failed} FAIL | 5s 约束实测最大耗时 {MAX_POST_MS:.0f}ms")
    lines = [f"W10 T4 QA 独立验证报告（dialect={DB_LABEL}）| PASS {passed} | FAIL {failed}",
             f"5s 约束实测最大耗时：{MAX_POST_MS:.0f}ms", ""]
    for status, name, msg in results:
        lines.append(f"[{status}] {name}" + (f" —— {msg}" if msg else ""))
    REPORT_FILE.write_text("\n".join(lines), encoding="utf-8")
    print(f"报告: {REPORT_FILE}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
