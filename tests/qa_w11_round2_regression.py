# -*- coding: utf-8 -*-
"""W11 会话存档后端 —— QA 第 2 轮回归验证（P1/P2 修复验收 + 关键项回归）。

运行方式（在 wecom-admin 目录下）::

    python tests/qa_w11_round2_regression.py

覆盖：
  P1  _parse_message 按 msgtype 类型专属键归一化（text/image/voice/video/file/link/
      weapp/revoke），验证 content_enc 存「类型键对象」JSON（非 None、非空）、
      sdkfileid 从类型键对象提取、不崩且字段合理
  P2  run_chatarchive next_seq 兜底 + 防死循环（缺 next_seq 有界推进不丢消息；
      next_seq<=seq 时 break + warning）
  回归：py_compile + import app.main / SQLite 34 表 / Alembic 离线 SQL /
      crypto_archive 解密 mock / rbac 权限点与角色映射 / data_scope 五态与存档员工交集 /
      同步引擎 mock（游标推进/msgid 幂等/死信/多版本选钥/崩溃恢复）
  中文注释抽查（P1/P2 改动处）

注意：本脚本不改任何源码，只读 + 自造自清测试库。
"""
import asyncio
import base64
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

# ---- 环境准备（必须在 import app.* 之前）----
KEK_FILE = PROJECT_DIR.parent / ".kek_test"
KEK = KEK_FILE.read_text(encoding="utf-8").strip()
os.environ["SCRM_KEK"] = KEK
os.environ.setdefault("SCRM_MEDIA_DIR", "data/qa_w11_media")  # 媒体落临时目录，不污染 data/media
TEST_DB = PROJECT_DIR / "data" / "qa_w11_round2.db"
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB.as_posix()}"

# 清空上次运行残留
if TEST_DB.exists():
    TEST_DB.unlink()

# ---- 延迟导入 app（env 就绪后）----
from cryptography.hazmat.primitives import padding as sym_padding  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding  # noqa: E402
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: E402

from app.crypto import decrypt_sensitive, encrypt_sensitive  # noqa: E402
from app.crypto_archive import decrypt_chatdata_item, generate_rsa_keypair  # noqa: E402
from app.db import Base, SessionLocal, engine, init_tables  # noqa: E402
from app.models import (  # noqa: E402
    WeComChatArchiveDeadletter,
    WeComChatArchiveMsg,
    WeComSyncTask,
)
from app.sync.chatarchive import (  # noqa: E402
    _parse_message,
    recover_chatarchive_crashed,
    run_chatarchive,
)
from sqlalchemy import select  # noqa: E402

results: list[tuple[str, str, str]] = []


def record(status: str, name: str, msg: str = "") -> None:
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def reset_db() -> None:
    """重建干净 schema（drop_all + create_all），保证各引擎测试相互隔离。"""
    Base.metadata.drop_all(bind=engine)
    init_tables()


# ---------------------------------------------------------------------------
# 工具：模拟企微加密 + mock client
# ---------------------------------------------------------------------------
def wecom_encrypt(public_key_pem: str, plaintext_str: str) -> tuple[str, str]:
    """模拟企微服务端加密：返回 (encrypt_random_key_b64, encrypt_chat_msg_b64)。"""
    random_key = os.urandom(32)
    pub = serialization.load_pem_public_key(public_key_pem.encode("utf-8"))
    encrypt_random_key = pub.encrypt(random_key, asym_padding.PKCS1v15())
    iv = random_key[:16]
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plaintext_str.encode("utf-8")) + padder.finalize()
    cipher = Cipher(algorithms.AES(random_key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    encrypt_chat_msg = encryptor.update(padded) + encryptor.finalize()
    return (
        base64.b64encode(encrypt_random_key).decode("ascii"),
        base64.b64encode(encrypt_chat_msg).decode("ascii"),
    )


def build_item(seq: int, msgid: str, publickey_ver: int, pub_pem: str, plaintext: dict) -> dict:
    erk, ecm = wecom_encrypt(pub_pem, json.dumps(plaintext, ensure_ascii=False))
    return {
        "seq": seq,
        "msgid": msgid,
        "publickey_ver": publickey_ver,
        "encrypt_random_key": erk,
        "encrypt_chat_msg": ecm,
    }


class MockClient:
    """可编程 getchatdata/getmedia mock。pages: {seq: page_dict}。"""

    def __init__(self, pages: dict, media: dict | None = None):
        self.pages = pages
        self.media = media or {}
        self.chatdata_calls: list[int] = []
        self.media_calls: list[str] = []

    async def getchatdata(self, seq: int) -> dict:
        self.chatdata_calls.append(seq)
        return self.pages.get(seq, {"chatdata": []})

    async def getmedia(self, sdkfileid: str) -> bytes:
        self.media_calls.append(sdkfileid)
        return self.media[sdkfileid]


def _new_task(db, task_type: str = "chatarchive", status: str = "running") -> int:
    t = WeComSyncTask(
        task_type=task_type, trigger_type="manual", status=status,
        total=0, success=0, fail=0, creator="system", updater="system",
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    return t.id


# ---------------------------------------------------------------------------
# P1：_parse_message 类型专属键归一化
# ---------------------------------------------------------------------------
def test_p1_parse_message():
    print("== P1 _parse_message 类型专属键 ==")
    cases = [
        ("text", {"msgtype": "text", "text": {"content": "你好"}}, "sdk", None),
        ("image", {"msgtype": "image", "image": {"sdkfileid": "sdk123"}}, "sdkfileid", "sdk123"),
        ("voice", {"msgtype": "voice", "voice": {"sdkfileid": "sdk_voice"}}, "sdkfileid", "sdk_voice"),
        ("video", {"msgtype": "video", "video": {"sdkfileid": "sdk_video"}}, "sdkfileid", "sdk_video"),
        ("file", {"msgtype": "file", "file": {"sdkfileid": "sdk_file", "filename": "x.pdf"}}, "sdkfileid", "sdk_file"),
        ("link", {"msgtype": "link", "link": {"title": "标题", "url": "https://x"}}, "title", "标题"),
        ("weapp", {"msgtype": "weapp", "weapp": {"title": "小程序", "description": "d"}}, "title", "小程序"),
        ("revoke", {"msgtype": "revoke", "revoke": {"pre_msgid": "old_001"}}, "pre_msgid", "old_001"),
    ]
    all_ok = True
    for msgtype, body, _k, _v in cases:
        plaintext = {
            "msgid": f"m_{msgtype}", "action": "send", "from": "zhangsan",
            "tolist": ["lisi"], "msgtime": 1700000000000,
        }
        plaintext.update(body)
        try:
            f = _parse_message(plaintext)
        except Exception as exc:  # noqa: BLE001
            record("FAIL", f"P1 {msgtype}", f"抛异常 {type(exc).__name__}: {exc}")
            all_ok = False
            continue
        # content_enc 非 None 非空
        if not f["content_enc"]:
            record("FAIL", f"P1 {msgtype}", "content_enc 为 None/空")
            all_ok = False
            continue
        # content_enc 存的是类型键对象 JSON
        dec = decrypt_sensitive(f["content_enc"])
        expected_obj = body[msgtype]
        if dec != json.dumps(expected_obj, ensure_ascii=False):
            record("FAIL", f"P1 {msgtype}", f"content_enc 解密={dec!r} 期望={json.dumps(expected_obj, ensure_ascii=False)!r}")
            all_ok = False
            continue
        record("PASS", f"P1 {msgtype}", f"content_enc=类型键对象JSON, sdkfileid={f['sdkfileid']!r}, msg_type={f['msg_type']}")

    # sdkfileid 精确断言（媒体类型必须正确提取）
    assert_cases = [
        ("image", "sdk123"), ("voice", "sdk_voice"), ("video", "sdk_video"), ("file", "sdk_file"),
    ]
    for mt, expect_sdk in assert_cases:
        pt = {"msgid": "x", "action": "send", "from": "a", "tolist": ["b"], "msgtime": 1700000000000}
        pt.update({"msgtype": mt, mt: {"sdkfileid": expect_sdk}})
        f = _parse_message(pt)
        if f["sdkfileid"] != expect_sdk:
            record("FAIL", f"P1 {mt} sdkfileid", f"期望 {expect_sdk!r} 实际 {f['sdkfileid']!r}")
            all_ok = False
    # text/link 无 sdkfileid → None
    for mt in ("text", "link", "weapp", "revoke"):
        pt = {"msgid": "x", "action": "send", "from": "a", "tolist": ["b"], "msgtime": 1700000000000}
        pt.update({"msgtype": mt, mt: {"k": "v"}})
        if _parse_message(pt)["sdkfileid"] is not None:
            record("FAIL", f"P1 {mt} sdkfileid 应为 None", "实际非 None")
            all_ok = False
    if all_ok:
        print("  → P1 全部类型归一化与 sdkfileid 提取正确")


# ---------------------------------------------------------------------------
# P2：run_chatarchive next_seq 兜底 + 防死循环
# ---------------------------------------------------------------------------
def test_p2_missing_next_seq():
    print("== P2a 缺 next_seq → 有界推进不丢消息 ==")
    reset_db()
    pub, priv = generate_rsa_keypair()
    plain = lambda msgid, content: {  # noqa: E731
        "msgid": msgid, "action": "send", "from": "zhangsan",
        "tolist": ["lisi"], "msgtime": 1700000000000,
        "msgtype": "text", "text": {"content": content},
    }
    page0 = {
        "chatdata": [
            build_item(10, "m10", 1, pub, plain("m10", "第一条")),
            build_item(11, "m11", 1, pub, plain("m11", "第二条")),
        ]
        # 注意：故意不给 next_seq
    }
    client = MockClient({0: page0})
    with SessionLocal() as db:
        tid = _new_task(db)
        status = asyncio.run(run_chatarchive(db, client, tid, {1: priv}))
        db.commit()
        msgs = db.execute(select(WeComChatArchiveMsg)).scalars().all()
        from app.models import WeComChatArchiveCursor
        cursor = db.execute(select(WeComChatArchiveCursor)).scalars().first()
        cur_seq = cursor.seq if cursor else None

    ok = True
    if status != "success":
        record("FAIL", "P2a 任务状态", f"期望 success 实际 {status}")
        ok = False
    if cur_seq != 12:
        record("FAIL", "P2a 游标推进", f"期望 12 实际 {cur_seq}")
        ok = False
    if len(msgs) != 2:
        record("FAIL", "P2a 消息不丢", f"期望 2 条实际 {len(msgs)}")
        ok = False
    if client.chatdata_calls != [0, 12]:
        record("FAIL", "P2a 有界终止调用序列", f"实际 {client.chatdata_calls}（应 [0,12]，第 2 次空页 break）")
        ok = False
    if ok:
        record("PASS", "P2a 缺 next_seq 有界推进", f"cursor=12, 消息2条, 调用序列={client.chatdata_calls}")


def test_p2_next_seq_no_progress():
    print("== P2b next_seq<=seq → break + warning ==")
    reset_db()
    pub, priv = generate_rsa_keypair()
    plain = {"msgid": "m5", "action": "send", "from": "a", "tolist": ["b"],
             "msgtime": 1700000000000, "msgtype": "text", "text": {"content": "无进展"}}
    page = {"chatdata": [build_item(6, "m5", 1, pub, plain)], "next_seq": 5}  # <= 当前 seq=5
    client = MockClient({5: page})

    import logging
    logs: list[str] = []
    class _Cap(logging.Handler):
        def emit(self, record_):
            logs.append(record_.getMessage())
    lg = logging.getLogger("wecom.sync.chatarchive")
    h = _Cap()
    lg.addHandler(h)
    lg.setLevel(logging.WARNING)
    try:
        with SessionLocal() as db:
            from app.models import WeComChatArchiveCursor
            # 预置游标 seq=5
            cur = WeComChatArchiveCursor(seq=5, creator="system", updater="system")
            db.add(cur)
            db.commit()
            tid = _new_task(db)
            status = asyncio.run(run_chatarchive(db, client, tid, {1: priv}))
            db.commit()
            msgs = db.execute(select(WeComChatArchiveMsg)).scalars().all()
            cursor = db.execute(select(WeComChatArchiveCursor)).scalars().first()
            cur_seq = cursor.seq if cursor else None
    finally:
        lg.removeHandler(h)

    ok = True
    if cur_seq != 5:
        record("FAIL", "P2b 游标不推进", f"期望保持 5 实际 {cur_seq}")
        ok = False
    if len(msgs) != 1:
        record("FAIL", "P2b 已处理消息仍落库", f"期望 1 条实际 {len(msgs)}")
        ok = False
    if not any("next_seq 无进展" in x for x in logs):
        record("FAIL", "P2b warning 日志", f"未捕获到防死循环 warning，实际日志={logs}")
        ok = False
    if status not in ("success", "partial"):
        record("FAIL", "P2b 任务收尾", f"状态异常 {status}")
        ok = False
    if ok:
        record("PASS", "P2b next_seq<=seq break+warning", f"cursor 保持 5, 消息已落库, warning 已捕获")


# ---------------------------------------------------------------------------
# 回归：编译 + import app.main + 34 表
# ---------------------------------------------------------------------------
def test_compile_and_import():
    print("== 回归 py_compile + import app.main ==")
    try:
        r = subprocess.run(
            [sys.executable, "-m", "compileall", "-q", "app", "wecom_client", "migrations"],
            cwd=str(PROJECT_DIR), capture_output=True, text=True,
        )
        if r.returncode != 0:
            record("FAIL", "py_compile 全量", r.stderr[-800:])
            return
        record("PASS", "py_compile 全量", "app/wecom_client/migrations 编译通过")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "py_compile 全量", f"{type(exc).__name__}: {exc}")

    # import app.main（子进程，独立 sqlite 库，验证 KEK 注入 + create_app 全链路）
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{(PROJECT_DIR / 'data' / 'qa_w11_import.db').as_posix()}"
    imp_db = PROJECT_DIR / "data" / "qa_w11_import.db"
    if imp_db.exists():
        imp_db.unlink()
    code = (
        "import os,sys; sys.path.insert(0,'.');"
        "from app import main;"
        "print('IMPORT_OK routes=%d' % len(main.app.routes))"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=str(PROJECT_DIR), env=env,
                       capture_output=True, text=True)
    if r.returncode == 0 and "IMPORT_OK" in r.stdout:
        record("PASS", "import app.main（SCRM_KEK 注入）", r.stdout.strip().split()[-1])
    else:
        record("FAIL", "import app.main", (r.stderr or r.stdout)[-1200:])
    if imp_db.exists():
        imp_db.unlink()


def test_sqlite_34_tables():
    print("== 回归 SQLite 34 表 ==")
    init_tables()
    con = sqlite3.connect(TEST_DB.as_posix())
    tables = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    con.close()
    expected = 34
    chat_6 = {
        "wecom_chat_archive_config", "wecom_chat_archive_member", "wecom_chat_archive_msg",
        "wecom_chat_archive_cursor", "wecom_chat_archive_stat_daily", "wecom_chat_archive_deadletter",
    }
    if len(tables) != expected:
        record("FAIL", "SQLite 建表数量", f"期望 {expected} 实际 {len(tables)}；缺 {expected-len(tables)}")
        return
    missing6 = chat_6 - tables
    if missing6:
        record("FAIL", "会话存档 6 表存在性", f"缺失 {missing6}")
        return
    record("PASS", "SQLite 建表", f"{len(tables)} 表，会话存档 6 表齐全")


# ---------------------------------------------------------------------------
# 回归：Alembic 离线 SQL（0 处 DEFAULT now()、BIGINT AUTO_INCREMENT）
# ---------------------------------------------------------------------------
def test_alembic_offline_sql():
    print("== 回归 Alembic 离线 SQL ==")
    env = os.environ.copy()
    env["DATABASE_URL"] = "mysql+pymysql://scrm_app:pwd@127.0.0.1:3306/scrm_qa?charset=utf8mb4"
    r = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"],
        cwd=str(PROJECT_DIR), env=env, capture_output=True, text=True,
    )
    if r.returncode != 0:
        record("FAIL", "Alembic 离线 SQL 生成", r.stderr[-1000:])
        return
    sql = r.stdout
    bad_now = sql.count("DEFAULT now()")
    auto_inc = sql.count("AUTO_INCREMENT")
    bigint_pk = sql.count("BIGINT NOT NULL AUTO_INCREMENT") + sql.count("BIGINT AUTO_INCREMENT")
    if bad_now != 0:
        record("FAIL", "Alembic 离线 SQL DEFAULT now()", f"发现 {bad_now} 处 DEFAULT now()")
    elif auto_inc == 0:
        record("FAIL", "Alembic 离线 SQL AUTO_INCREMENT", "未发现 AUTO_INCREMENT")
    else:
        record("PASS", "Alembic 离线 SQL", f"0 处 DEFAULT now()；AUTO_INCREMENT={auto_inc} 处；BIGINT 主键渲染={bigint_pk} 处")


# ---------------------------------------------------------------------------
# 回归：crypto_archive 解密 mock
# ---------------------------------------------------------------------------
def test_crypto_archive_decrypt():
    print("== 回归 crypto_archive 解密 mock ==")
    pub, priv = generate_rsa_keypair()
    plain = json.dumps({"msgid": "c1", "msgtype": "text", "text": {"content": "解密验证"}}, ensure_ascii=False)
    item = build_item(1, "c1", 1, pub, json.loads(plain))
    try:
        rec = decrypt_chatdata_item(item, priv)
        if rec["plaintext"] != plain:
            record("FAIL", "crypto_archive 解密", f"明文不一致")
        else:
            record("PASS", "crypto_archive 解密 mock", "RSA+AES-CBC 全链路明文还原一致")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "crypto_archive 解密", f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# 回归：rbac 权限点 + 角色映射
# ---------------------------------------------------------------------------
def test_rbac_chatarchive_perms():
    print("== 回归 rbac 权限点 + 角色映射 ==")
    from app.rbac import (
        PERM_CHATARCHIVE_CONFIG, PERM_CHATARCHIVE_READ, PERM_CHATARCHIVE_VIEW_SENSITIVE,
        ROLE_ADMIN, ROLE_OPS_MANAGER, ROLE_STORE_LEADER, ROLE_OPS_SPECIALIST,
        ROLE_VIEWER, ROLE_WECOM_MEMBER, perms_of_role,
    )
    # 3 个权限点命名正确
    assert PERM_CHATARCHIVE_READ == "wecom:chatarchive:read"
    assert PERM_CHATARCHIVE_VIEW_SENSITIVE == "wecom:chatarchive:viewSensitive"
    assert PERM_CHATARCHIVE_CONFIG == "wecom:chatarchive:config"

    def has(role, perm):
        return perm in perms_of_role(role)

    checks = [
        (ROLE_ADMIN, PERM_CHATARCHIVE_READ, True),
        (ROLE_ADMIN, PERM_CHATARCHIVE_VIEW_SENSITIVE, True),
        (ROLE_ADMIN, PERM_CHATARCHIVE_CONFIG, True),
        (ROLE_OPS_MANAGER, PERM_CHATARCHIVE_READ, True),
        (ROLE_OPS_MANAGER, PERM_CHATARCHIVE_VIEW_SENSITIVE, False),
        (ROLE_OPS_MANAGER, PERM_CHATARCHIVE_CONFIG, True),
        (ROLE_STORE_LEADER, PERM_CHATARCHIVE_READ, True),
        (ROLE_STORE_LEADER, PERM_CHATARCHIVE_CONFIG, False),
        (ROLE_OPS_SPECIALIST, PERM_CHATARCHIVE_READ, True),
        (ROLE_VIEWER, PERM_CHATARCHIVE_READ, True),
        (ROLE_VIEWER, PERM_CHATARCHIVE_CONFIG, False),
        (ROLE_WECOM_MEMBER, PERM_CHATARCHIVE_READ, False),
    ]
    fails = [f"{r}:{p}" for r, p, exp in checks if has(r, p) != exp]
    if fails:
        record("FAIL", "rbac 角色映射", f"不符项 {fails}")
    else:
        record("PASS", "rbac 3 权限点 + 角色映射", "admin 全 / ops_manager read+config / 其余 read，wecom_member 无")


# ---------------------------------------------------------------------------
# 回归：data_scope 五态 + 存档员工交集（sender OR receiver 语义）
# ---------------------------------------------------------------------------
def test_data_scope_chatarchive():
    print("== 回归 data_scope 五态 + 存档员工交集 ==")
    init_tables()
    from sqlalchemy import text
    from app.data_scope import VisibleScope, apply_chat_archive_scope
    from app.models import WeComChatArchiveMember

    # 验证 apply_chat_archive_scope 生成的 SQL 语义：OR(sender IN subq, receiver IN subq)
    sender_col = WeComChatArchiveMsg.sender_member_id
    receiver_col = WeComChatArchiveMsg.receiver_member_id
    subq = select(WeComChatArchiveMember.member_id).where(WeComChatArchiveMember.status == 1)
    scope_all = VisibleScope(level="ALL", dept_ids=None, member_ids=None, wecom_userids=None)
    stmt = apply_chat_archive_scope(select(WeComChatArchiveMsg.id), scope_all, sender_col, receiver_col, subq)
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    if " OR " not in compiled:
        record("FAIL", "data_scope 存档交集 OR 语义", f"SQL 缺 OR: {compiled}")
    else:
        record("PASS", "data_scope 存档员工 OR 交集", "SQL 含 sender OR receiver ∈ 存档员工子查询")

    # 五态：ALL/SUB/DEPT/SELF/NONE 档位均能正常构建（NONE 用空集合哨兵）
    for lvl, members in [("ALL", None), ("SUB", {1, 2}), ("DEPT", {3}), ("SELF", {4}), ("NONE", frozenset())]:
        sc = VisibleScope(level=lvl, dept_ids=None, member_ids=members, wecom_userids=None)
        s = apply_chat_archive_scope(select(WeComChatArchiveMsg.id), sc, sender_col, receiver_col, subq)
        c = str(s.compile(compile_kwargs={"literal_binds": True}))
        if lvl == "NONE" and "-1" not in c:
            record("FAIL", "data_scope NONE 哨兵", f"SQL 未含 -1 哨兵: {c}")
    record("PASS", "data_scope 五态构建", "ALL/SUB/DEPT/SELF/NONE 均可编译（NONE 用 -1 哨兵）")


# ---------------------------------------------------------------------------
# 回归：同步引擎 mock（游标推进/msgid 幂等/死信/多版本选钥/崩溃恢复）
# ---------------------------------------------------------------------------
def test_engine_idempotency():
    print("== 回归 同步引擎 msgid 幂等 ==")
    reset_db()
    pub, priv = generate_rsa_keypair()
    plain = {"msgid": "dup1", "action": "send", "from": "a", "tolist": ["b"],
             "msgtime": 1700000000000, "msgtype": "text", "text": {"content": "重复"}}
    page0 = {"chatdata": [build_item(0, "dup1", 1, pub, plain)], "next_seq": 1}
    with SessionLocal() as db:
        tid = _new_task(db)
        asyncio.run(run_chatarchive(db, MockClient({0: page0}), tid, {1: priv}))
        db.commit()
        # 重置游标再跑一次同页 → 应 skip 不重复插入
        from app.models import WeComChatArchiveCursor
        cur = db.execute(select(WeComChatArchiveCursor)).scalars().first()
        cur.seq = 0
        db.commit()
        tid2 = _new_task(db)
        asyncio.run(run_chatarchive(db, MockClient({0: page0}), tid2, {1: priv}))
        db.commit()
        n = db.execute(select(WeComChatArchiveMsg).where(WeComChatArchiveMsg.msgid == "dup1")).scalars().all()
        if len(n) == 1:
            record("PASS", "同步引擎 msgid 幂等", "重复拉取同 msgid 仅 1 行（skip）")
        else:
            record("FAIL", "同步引擎 msgid 幂等", f"期望 1 行实际 {len(n)}")


def test_engine_deadletter_and_multikey():
    print("== 回归 同步引擎 死信 + 多版本选钥 ==")
    reset_db()
    pub1, priv1 = generate_rsa_keypair()
    pub2, priv2 = generate_rsa_keypair()

    def _plain(msgid: str) -> dict:
        return {"msgid": msgid, "action": "send", "from": "a", "tolist": ["b"],
                "msgtime": 1700000000000, "msgtype": "text", "text": {"content": "好"}}

    page = {
        "chatdata": [
            build_item(0, "ok1", 1, pub1, _plain("ok1")),   # 版本 1 → priv1 解密成功
            build_item(1, "ok2", 2, pub2, _plain("ok2")),   # 版本 2 → priv2 解密成功
            build_item(2, "bad1", 99, pub1, _plain("bad1")),  # 版本 99 → 缺私钥 → 死信
        ],
        "next_seq": 3,
    }
    client = MockClient({0: page})
    with SessionLocal() as db:
        tid = _new_task(db)
        status = asyncio.run(run_chatarchive(db, client, tid, {1: priv1, 2: priv2}))
        db.commit()
        msgs = db.execute(select(WeComChatArchiveMsg)).scalars().all()
        dls = db.execute(select(WeComChatArchiveDeadletter)).scalars().all()
        msgids = {m.msgid for m in msgs}
        dlt = {d.msgid: d.fail_reason for d in dls}
        from app.models import WeComChatArchiveCursor
        cur = db.execute(select(WeComChatArchiveCursor)).scalars().first()
        cur_seq = cur.seq if cur else None

    ok = True
    if msgids != {"ok1", "ok2"}:
        record("FAIL", "多版本选钥", f"期望解密 ok1/ok2 实际 {msgids}")
        ok = False
    if dlt.get("bad1") != "private_key_missing":
        record("FAIL", "死信 private_key_missing", f"实际 {dlt}")
        ok = False
    if cur_seq != 3:
        record("FAIL", "死信仍推进游标", f"期望 3 实际 {cur_seq}")
        ok = False
    if status not in ("partial",):
        record("FAIL", "死信任务状态 partial", f"实际 {status}")
        ok = False
    if ok:
        record("PASS", "同步引擎 死信 + 多版本选钥", "ver1/ver2 各解密成功，ver99 死信，游标推进 3，任务 partial")


def test_engine_crash_recovery():
    print("== 回归 同步引擎 崩溃恢复 ==")
    reset_db()
    with SessionLocal() as db:
        tid = _new_task(db, "chatarchive", "running")
        n = recover_chatarchive_crashed(db)
        db.commit()
        t = db.get(WeComSyncTask, tid)
        if n >= 1 and t.status == "failed":
            record("PASS", "崩溃恢复", f"残留 running 任务 {n} 个置 failed")
        else:
            record("FAIL", "崩溃恢复", f"n={n} status={t.status if t else None}")


# ---------------------------------------------------------------------------
# 中文注释抽查
# ---------------------------------------------------------------------------
def test_chinese_comments():
    print("== 中文注释抽查（P1/P2 改动处）==")
    src = (PROJECT_DIR / "app" / "sync" / "chatarchive.py").read_text(encoding="utf-8")
    p1_block = src[src.index("content = plaintext.get(msg_type)"):src.index("content = plaintext.get(msg_type)") + 400]
    p2_block = src[src.index("raw_next_seq = page.get"):src.index("raw_next_seq = page.get") + 500]
    ok = True
    if not any("\u4e00" <= ch <= "\u9fff" for ch in p1_block):
        record("FAIL", "P1 处中文注释", "类型键归一化处无中文注释")
        ok = False
    if not any("\u4e00" <= ch <= "\u9fff" for ch in p2_block):
        record("FAIL", "P2 处中文注释", "next_seq 兜底处无中文注释")
        ok = False
    if ok:
        record("PASS", "中文注释抽查", "P1 类型键归一化 / P2 兜底防死循环均有中文注释")


def main() -> int:
    print("W11 会话存档 QA 第 2 轮回归验证（P1/P2 修复验收）")
    test_p1_parse_message()
    test_p2_missing_next_seq()
    test_p2_next_seq_no_progress()
    test_compile_and_import()
    test_sqlite_34_tables()
    test_alembic_offline_sql()
    test_crypto_archive_decrypt()
    test_rbac_chatarchive_perms()
    test_data_scope_chatarchive()
    test_engine_idempotency()
    test_engine_deadletter_and_multikey()
    test_engine_crash_recovery()
    test_chinese_comments()

    passed = sum(1 for s, _, _ in results if s == "PASS")
    failed = sum(1 for s, _, _ in results if s == "FAIL")
    print("=" * 72)
    print(f"结果：{passed} PASS / {failed} FAIL")
    for status, name, msg in results:
        if status != "PASS":
            print(f"  [{status}] {name} —— {msg}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
