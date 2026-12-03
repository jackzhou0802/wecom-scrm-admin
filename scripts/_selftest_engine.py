# -*- coding: utf-8 -*-
"""会话存档引擎 mock 集成自测（不连真实企微/MySQL）。"""
import asyncio
import base64
import json
import os
import time
from datetime import datetime

os.environ.setdefault("SCRM_KEK", base64.b64encode(os.urandom(32)).decode())

from cryptography.hazmat.primitives import padding as sym_padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db import Base
import app.models  # noqa
from app.crypto import EnvelopeCipher
from app.crypto_archive import AES_BLOCK_SIZE, AES_KEY_SIZE, generate_rsa_keypair
from app.models import (
    WeComAccessConfig, WeComChatArchiveConfig, WeComChatArchiveCursor,
    WeComChatArchiveDeadletter, WeComChatArchiveMsg, WeComChatArchiveStatDaily,
    WeComMember, WeComSyncTask,
)
from app.sync.chatarchive import recover_chatarchive_crashed, run_chatarchive

engine = create_engine("sqlite://")
Base.metadata.create_all(engine)
db = sessionmaker(bind=engine)()

cipher = EnvelopeCipher()
pub, priv = generate_rsa_keypair()

# 企微接入配置（corpid 来源）
db.add(WeComAccessConfig(config_name="主环境", corp_id="corp_abc", contact_secret_enc=cipher.encrypt("cs")))
# 会话存档配置 ver=1（有私钥）
db.add(WeComChatArchiveConfig(config_name="主环境", publickey_ver=1,
    archive_secret_enc=cipher.encrypt("archive_secret"), rsa_public_key=pub,
    rsa_private_key_enc=cipher.encrypt(priv), status=1))
# 成员
db.add_all([WeComMember(wecom_userid="u1", name="张三"), WeComMember(wecom_userid="u2", name="李四")])
db.commit()
u1 = db.execute(select(WeComMember.id).where(WeComMember.wecom_userid == "u1")).scalar_one()
u2 = db.execute(select(WeComMember.id).where(WeComMember.wecom_userid == "u2")).scalar_one()

def mock_encrypt(plaintext: str, ver: int):
    pk = serialization.load_pem_public_key(pub.encode())
    rk = os.urandom(AES_KEY_SIZE)
    enc_rk = pk.encrypt(rk, asym_padding.PKCS1v15())
    iv = rk[:AES_BLOCK_SIZE]
    pad = sym_padding.PKCS7(128).padder()
    padded = pad.update(plaintext.encode()) + pad.finalize()
    enc_msg = Cipher(algorithms.AES(rk), modes.CBC(iv)).encryptor().update(padded)
    return {"seq": None, "msgid": None, "publickey_ver": ver,
            "encrypt_random_key": base64.b64encode(enc_rk).decode(),
            "encrypt_chat_msg": base64.b64encode(enc_msg).decode()}

def make_item(seq, msgid, ver):
    plaintext = json.dumps({"msgid": msgid, "action": "send", "from": "u1", "tolist": ["u2"],
                            "msgtime": int(time.time() * 1000), "msgtype": "text", "content": "你好"})
    it = mock_encrypt(plaintext, ver)
    it["seq"], it["msgid"] = seq, msgid
    return it

class MockClient:
    async def getchatdata(self, seq):
        if seq == 0:
            return {"errcode": 0, "chatdata": [make_item(0, "m1", 1), make_item(1, "m2", 2)], "next_seq": 2}
        return {"errcode": 0, "chatdata": [], "next_seq": seq}
    async def getmedia(self, sdkfileid):
        return b"media"

task = WeComSyncTask(task_type="chatarchive", trigger_type="manual", status="running", start_time=datetime.now())
db.add(task); db.commit(); db.refresh(task)

status = asyncio.run(run_chatarchive(db, MockClient(), task.id))

# 校验
msgs = db.execute(select(WeComChatArchiveMsg)).scalars().all()
dl = db.execute(select(WeComChatArchiveDeadletter)).scalars().all()
cursor = db.execute(select(WeComChatArchiveCursor)).scalars().first()
stat = db.execute(select(WeComChatArchiveStatDaily)).scalars().all()

assert len(msgs) == 1, f"期望 1 条消息，实际 {len(msgs)}"
assert msgs[0].msgid == "m1"
assert msgs[0].sender_member_id == u1 and msgs[0].receiver_member_id == u2
assert msgs[0].content_hash is not None
assert len(dl) == 1 and dl[0].fail_reason == "private_key_missing", f"死信异常 {[(d.fail_reason) for d in dl]}"
assert cursor.seq == 2, f"游标应推进到 2，实际 {cursor.seq}"
assert status == "partial", f"任务应为 partial，实际 {status}"
assert len(stat) >= 1, "应聚合出当日统计"
print("聊天存档引擎 mock 集成自测 PASS：解密→落库→游标推进→死信→统计聚合 全链路")

# 崩溃恢复自测
stale = WeComSyncTask(task_type="chatarchive", status="running", start_time=datetime.now())
db.add(stale); db.commit()
n = recover_chatarchive_crashed(db)
db.refresh(stale)
assert n == 1 and stale.status == "failed"
print("崩溃恢复自测 PASS：残留 running -> failed")
