# -*- coding: utf-8 -*-
"""会话内容存档独立拉取引擎（W11，方案 §7 / §8.5）。

形态说明：独立 runner，**不继承** SyncRunner._execute（方案 §8.5），自带 trigger/状态机/
凭证解析/崩溃恢复；仅复用 wecom_sync_task/wecom_sync_log 账本 + RateLimiter/TokenStore +
_TaskTracker/_error_of/call_with_retry。

流程（run_chatarchive）：
① resolve credentials（无启用配置 → 任务 failed）
② seq = 读 wecom_chat_archive_cursor.seq（无则 0）
③ loop: getchatdata(seq, limit) [call_with_retry]
    - errcode≠0 / 异常 → 不推进游标，任务 failed 并 break
    - chatdata 为空 → break
    ④ 逐条 decrypt_chatdata_item（按 publickey_ver 选 private_key；缺私钥 → 死信 private_key_missing）
    ⑤ 解析 plaintext JSON（msgid/action/from/tolist/roomid/msgtime/msgtype/content）
    ⑥ 判定 sender_type / 冗余 sender_member_id / receiver_member_id / sender_customer_id / receiver_customer_id
    ⑦ 按 msgid upsert wecom_chat_archive_msg（content_enc=encrypt_sensitive(明文JSON),
       content_hash=blind_index(msgid)）
    ⑧ 媒体类型(image/voice/video/file) → getmedia 窗口内拉取 → 加密落本地 → media_url
       （失败写死信 media_fetch_failed，不阻塞主游标）
    ⑨ 单条失败写死信、游标仍推进（防毒消息卡死，任务 partial）
    ⑩ 每页末：commit 消息 + 更新 cursor.seq = next_seq + last_pull_time（页级原子提交）
⑪ finally: _aggregate_stat_daily(db, today)（覆盖式 upsert，幂等）

安全：
- secret/私钥/正文明文/token 绝不落日志，统一 sanitize_errmsg
- 媒体字节加密后落本地目录，文件名用 sdkfileid 的 blind_index（不含明文 sdkfileid）
"""
import asyncio
import base64
import json
import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.crypto import DecryptError, EnvelopeCipher, blind_index, encrypt_sensitive, safe_decrypt
from app.crypto_archive import decrypt_chatdata_item
from app.sync.task_status import final_task_status
from app.db import SessionLocal
from app.models import (
    WeComAccessConfig,
    WeComChatArchiveConfig,
    WeComChatArchiveCursor,
    WeComChatArchiveDeadletter,
    WeComChatArchiveMember,
    WeComChatArchiveMsg,
    WeComChatArchiveStatDaily,
    WeComCustomer,
    WeComMember,
    WeComSyncTask,
)
from app.sync.contacts import _TaskTracker, _error_of
from app.sync.retry import call_with_retry
from app.sync.stats import _load_dept_index, _resolve_store_dept
from wecom_client.contacts import WeComApiError, sanitize_errmsg
from wecom_client.msgaudit import MsgAuditClient
from wecom_client.rate_limit import RateLimiter, get_shared_api_pacer

logger = logging.getLogger("wecom.sync.chatarchive")

# 任务类型（wecom_sync_task.task_type）
CHATARCHIVE_TASK_TYPE = "chatarchive"

# 会话存档接口频控参数（任务级并发信号量；速率走进程级共享节奏器 get_shared_api_pacer）
CHATARCHIVE_RATE_CONCURRENCY = int(os.getenv("SCRM_CHATARCHIVE_RATE_CONCURRENCY", "3"))

# 媒体存储目录（默认 data/media，相对项目根；SCRM_MEDIA_DIR 可配）
BASE_DIR = Path(__file__).resolve().parent.parent.parent
MEDIA_DIR_REL = os.getenv("SCRM_MEDIA_DIR", "data/media")
MEDIA_DIR = (BASE_DIR / MEDIA_DIR_REL).resolve() if not os.path.isabs(MEDIA_DIR_REL) \
    else Path(MEDIA_DIR_REL)

# 需要拉取媒体原始字节的消息类型（方案 §7.1）
MEDIA_TYPES = {"image", "voice", "video", "file"}

# 媒体类型 → 扩展名（最佳努力；媒体回显 T3 时按 content-type 再精确判定）
_MEDIA_EXT = {"image": ".img", "voice": ".amr", "video": ".mp4", "file": ".bin"}

# 消息类型 → 统计计数字段映射（其余类型只计入 msg_total）
_TYPE_COUNT_FIELD = {
    "text": "text_cnt",
    "image": "image_cnt",
    "voice": "voice_cnt",
    "video": "video_cnt",
    "file": "file_cnt",
    "link": "link_cnt",
}

# 同步对象日志 object_type
OBJECT_MSG = "chatarchive_msg"
OBJECT_MEDIA = "chatarchive_media"

# 死信 fail_reason 枚举（共享约定，chatarchive_backend_tasks.md §共享知识 7）
FAIL_PRIVATE_KEY_MISSING = "private_key_missing"
FAIL_DECRYPT_FAILED = "decrypt_failed"
FAIL_PARSE_FAILED = "parse_failed"
FAIL_MEDIA_FETCH_FAILED = "media_fetch_failed"


# ---------------------------------------------------------------------------
# 凭证解析 / 崩溃恢复 / 失败落库
# ---------------------------------------------------------------------------
def _resolve_credentials(db: Session) -> tuple:
    """解析会话存档凭证（独立读 wecom_chat_archive_config，非 wecom_access_config）。

    返回 (config, corp_id, secret, private_keys_by_ver)：
    - config：启用中的会话存档配置行（status=1, deleted=0；无则 None）
    - corp_id：启用中的 wecom_access_config.corp_id（会话存档 secret 同企业 corpid，
      用于 gettoken；无则空串）
    - secret：解密后的 archive_secret 明文（仅内存使用）
    - private_keys_by_ver：{publickey_ver: private_key_pem}——取**全部未删行**
      （status 1/0）解密私钥，支持多版本密钥共存轮换
    """
    config = db.execute(
        select(WeComChatArchiveConfig)
        .where(WeComChatArchiveConfig.status == 1, WeComChatArchiveConfig.deleted == 0)
        .order_by(WeComChatArchiveConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()

    access = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    corp_id = access.corp_id if access is not None else ""

    cipher = EnvelopeCipher()
    secret: Optional[str] = None
    if config is not None and config.archive_secret_enc:
        try:
            secret = safe_decrypt(cipher, config.archive_secret_enc)
        except DecryptError:
            logger.error("会话存档 secret 解密失败 config_id=%s（KEK 不匹配？）", config.id)

    # 全部未删行按 publickey_ver 建私钥索引（多版本共存）
    private_keys_by_ver: Dict[int, str] = {}
    rows = db.execute(
        select(WeComChatArchiveConfig).where(WeComChatArchiveConfig.deleted == 0)
    ).scalars().all()
    for row in rows:
        if not row.rsa_private_key_enc:
            continue
        try:
            private_keys_by_ver[row.publickey_ver] = safe_decrypt(cipher, row.rsa_private_key_enc)
        except DecryptError:
            logger.error("会话存档私钥解密失败 config_id=%s publickey_ver=%s",
                         row.id, row.publickey_ver)
    return config, corp_id, secret, private_keys_by_ver


def recover_chatarchive_crashed(db: Session) -> int:
    """会话存档崩溃恢复（独立于 customer_init，方案 §8.5 用户裁决「独立恢复」）。

    单进程架构：服务重启瞬间必然无活跃执行者，DB 中残留 task_type=chatarchive 且
    status=running 的任务均为崩溃残留——不恢复则永久卡死（has_running 恒 True，
    触发新同步永远 409/跳过）。置 failed 后可重新触发。

    返回恢复的任务数（供启动日志）。
    """
    now = datetime.now()
    rows = db.execute(
        select(WeComSyncTask).where(
            WeComSyncTask.task_type == CHATARCHIVE_TASK_TYPE,
            WeComSyncTask.status == "running",
        )
    ).scalars().all()
    for task in rows:
        task.status = "failed"
        task.end_time = now
        task.remark = "进程崩溃恢复（服务重启时残留 running，可重新触发）"
        db.add(task)
    if rows:
        db.commit()
        logger.warning("会话存档崩溃恢复：%s 个残留 running 任务置 failed", len(rows))
    return len(rows)


def _fail_task(db: Session, task_id: int, code: str, msg: Optional[str]) -> None:
    """任务级失败：回滚未提交变更后落失败状态（remark 脱敏）。"""
    db.rollback()
    task = db.get(WeComSyncTask, task_id)
    if task is None:
        return
    task.status = "failed"
    task.end_time = datetime.now()
    remark = f"[{code}] {sanitize_errmsg(msg, limit=200) or ''}"
    task.remark = remark[:255]
    db.add(task)
    db.commit()
    logger.error("会话存档同步任务 #%s 失败：%s", task_id, task.remark)


# ---------------------------------------------------------------------------
# 消息解析 / 冗余外键解析 / 媒体落库
# ---------------------------------------------------------------------------
def _parse_message(plaintext: Dict[str, Any]) -> Dict[str, Any]:
    """解析解密后的明文 JSON，返回消息落库字段字典。

    字段口径（chatarchive_backend_tasks.md §2.3 消息解析要点）：
    - msgid 去重键；action send/recall/switch；from 发送者；msgtime 毫秒时间戳
    - 有 roomid → 群聊（receiver_id 占位空串）；否则单聊（receiver_id = tolist[0]）
    - content_enc = encrypt_sensitive(json.dumps(content))；content_hash = blind_index(msgid)
    """
    msgid = str(plaintext.get("msgid") or "").strip()
    if not msgid:
        raise ValueError("明文缺少 msgid")
    action = str(plaintext.get("action") or "send")[:16]
    sender_userid = str(plaintext.get("from") or "")[:64]
    room_id = plaintext.get("roomid")
    tolist = plaintext.get("tolist") or []
    receiver_type = "group" if room_id else "single"
    if receiver_type == "group":
        receiver_id = ""  # 群聊占位空串（口径同 W8 dimension_key）
    else:
        receiver_id = str((tolist[0] if isinstance(tolist, list) and tolist else ""))[:64]

    msgtime = plaintext.get("msgtime")
    if msgtime is not None:
        try:
            msg_time = datetime.fromtimestamp(int(msgtime) / 1000.0)
        except (TypeError, ValueError, OverflowError, OSError):
            msg_time = datetime.now()
    else:
        msg_time = datetime.now()

    msg_type = str(plaintext.get("msgtype") or "text")[:16]
    # 企微解密后的明文 JSON 按 msgtype 使用「类型专属键」（官方结构），不存在通用 content 键：
    #   text → {"text":{"content":"..."}}；image/voice/video/file → {"image":{"sdkfileid":"..."}}
    #   link → {"link":{"title":...}}；weapp/emotion/revoke/agree/disagree/card/location 同理。
    # 因此这里按 msgtype 归一化取类型键值对象作为正文内容（content_enc 存该对象的 JSON，
    # 与既有 content_enc 语义一致，保证正文可查）。
    content = plaintext.get(msg_type)
    # sdkfileid 仅存在于 image/voice/video/file 等媒体类型键对象内，从类型键对象中提取；
    # 文本/链接等类型无此键，取 None（不影响后续仅对 MEDIA_TYPES 拉媒体的逻辑）。
    sdkfileid = None
    if isinstance(content, dict):
        raw_sdk = content.get("sdkfileid")
        if raw_sdk:
            sdkfileid = str(raw_sdk)[:256]

    content_enc = encrypt_sensitive(json.dumps(content, ensure_ascii=False)) \
        if content is not None else None
    return {
        "msgid": msgid[:64],
        "publickey_ver": 0,  # 由调用方回填（来自 chatdata 外层字段）
        "action": action,
        "msg_type": msg_type,
        "msg_time": msg_time,
        "sender_userid": sender_userid,
        "receiver_type": receiver_type,
        "receiver_id": receiver_id,
        "room_id": (str(room_id)[:64] if room_id else None),
        "tolist": (json.dumps(tolist, ensure_ascii=False) if receiver_type == "group" else None),
        "content_enc": content_enc,
        "content_hash": blind_index(msgid),
        "sdkfileid": sdkfileid,
        "media_url": None,
        "status": 1,
    }


def _resolve_party(
    db: Session,
    userid: str,
    member_cache: Dict[str, Optional[int]],
    customer_cache: Dict[str, Optional[int]],
) -> tuple:
    """解析发送/接收方冗余外键，返回 (party_type, member_id, customer_id)。

    - 命中 wecom_member.wecom_userid → (1, member_id, None) 内部成员
    - 命中 wecom_customer.external_userid → (2, None, customer_id) 外部联系人
    - 均未命中：external_userid 前缀 wm/wo → (2, None, None)；否则按内部 (1, None, None)
    """
    if not userid:
        return 1, None, None
    if userid in member_cache:
        return 1, member_cache[userid], None
    if userid in customer_cache:
        return 2, None, customer_cache[userid]

    member_id = db.execute(
        select(WeComMember.id).where(WeComMember.wecom_userid == userid)
    ).scalar_one_or_none()
    if member_id is not None:
        member_cache[userid] = member_id
        return 1, member_id, None

    customer_id = db.execute(
        select(WeComCustomer.id).where(WeComCustomer.external_userid == userid)
    ).scalar_one_or_none()
    if customer_id is not None:
        customer_cache[userid] = customer_id
        return 2, None, customer_id

    if userid.startswith(("wm", "wo")):
        return 2, None, None
    return 1, None, None


def _save_media(sdkfileid: str, media_bytes: bytes, msg_type: str) -> str:
    """媒体字节加密落本地目录，返回相对路径 media_url（文件名不含明文 sdkfileid）。

    - 文件名 = blind_index(sdkfileid) + 扩展名（HMAC 盲索引，不落明文 sdkfileid）
    - 内容 = encrypt_sensitive(base64(媒体字节))——复用本地 AES-GCM 信封体系
    """
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{blind_index(sdkfileid)}{_MEDIA_EXT.get(msg_type, '.bin')}"
    payload = encrypt_sensitive(base64.b64encode(media_bytes).decode("ascii"))
    (MEDIA_DIR / filename).write_text(payload, encoding="utf-8")
    return f"{MEDIA_DIR_REL}/{filename}"


def _write_deadletter(
    db: Session,
    item: Dict[str, Any],
    fail_reason: str,
    raw_payload: Optional[str] = None,
) -> None:
    """写死信：仅存 seq/msgid/publickey_ver 摘要（不含明文/密文），fail_reason 枚举。"""
    db.add(WeComChatArchiveDeadletter(
        seq=int(item.get("seq") or 0),
        msgid=(item.get("msgid") or None),
        publickey_ver=(item.get("publickey_ver") or None),
        fail_reason=fail_reason[:255],
        retry_cnt=0,
        resolved=0,
        raw_payload=raw_payload,
        creator="system",
        updater="system",
    ))


def _item_summary(item: Dict[str, Any]) -> str:
    """死信 raw_payload 摘要：只含 seq/msgid/publickey_ver（脱敏，不入日志）。"""
    return json.dumps(
        {
            "seq": item.get("seq"),
            "msgid": item.get("msgid"),
            "publickey_ver": item.get("publickey_ver"),
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
async def run_chatarchive(
    db: Session,
    client: Any,
    task_id: int,
    private_keys_by_ver: Optional[Dict[int, str]] = None,
) -> str:
    """执行会话存档拉取（阻塞至完成）。返回任务最终状态 success / partial / failed。

    - client：MsgAuditClient 或任意实现 getchatdata/getmedia 的可 mock 对象
    - private_keys_by_ver：{publickey_ver: private_key_pem}；None 时内部解析（供直接调用/测试）
    - 页级游标：每页消息与 cursor.seq 同事务提交（崩溃续拉不丢页）
    - 单条失败写死信、游标仍推进；严重接口错误不推进游标（failed）
    """
    tracker = _TaskTracker(db, task_id)
    if private_keys_by_ver is None:
        _, _, _, private_keys_by_ver = _resolve_credentials(db)
    private_keys_by_ver = private_keys_by_ver or {}

    # ⓪ 存档员工范围：启用名单（status=1）非空时仅同步名单内员工参与的会话；
    #   名单为空 → 不过滤（全量落库），保持历史行为兼容
    scope_userids: Optional[Set[str]] = set(
        db.execute(
            select(WeComChatArchiveMember.wecom_userid).where(
                WeComChatArchiveMember.status == 1,
                WeComChatArchiveMember.deleted == 0,
            )
        ).scalars().all()
    ) or None

    # ① 游标：单行，无则建 0
    cursor = db.execute(
        select(WeComChatArchiveCursor).order_by(WeComChatArchiveCursor.id).limit(1)
    ).scalars().first()
    if cursor is None:
        cursor = WeComChatArchiveCursor(seq=0, creator="system", updater="system")
        db.add(cursor)
        db.flush()
    seq = int(cursor.seq or 0)

    logger.info("会话存档同步开始 task_id=%s seq=%s", task_id, seq)
    member_cache: Dict[str, Optional[int]] = {}
    customer_cache: Dict[str, Optional[int]] = {}
    page_count = 0

    try:
        while True:
            # ③ getchatdata（API 级重试复用 retry.py；严重错误不推进游标）
            try:
                page = await call_with_retry(lambda s=seq: client.getchatdata(s))
            except WeComApiError as exc:
                _fail_task(db, task_id, *_error_of(exc))
                return "failed"
            except Exception as exc:  # noqa: BLE001
                logger.exception("会话存档 getchatdata 异常 task_id=%s", task_id)
                _fail_task(db, task_id, *_error_of(exc))
                return "failed"

            chatdata = page.get("chatdata") or []
            if not chatdata:
                break  # 空页：无新消息，游标不推进
            page_count += 1

            # ④~⑨ 逐条处理（单条失败写死信，游标仍推进）
            for item in chatdata:
                if not isinstance(item, dict):
                    continue
                await _process_item(
                    db, tracker, item, private_keys_by_ver,
                    member_cache, customer_cache, client,
                    scope_userids=scope_userids,
                )

            # ⑩ 页级原子提交：消息 + cursor.seq = next_seq + last_pull_time
            # 引擎层兜底（防死循环）：client 返回非空 chatdata 却缺 next_seq 时，
            # 取本页 max(seq)+1 推进游标；若计算后仍 ≤ 当前 seq，说明游标无法前进，
            # 必须 break，否则 while True 会以相同 seq 反复调 getchatdata 造成死循环。
            raw_next_seq = page.get("next_seq")
            if raw_next_seq is not None:
                next_seq = int(raw_next_seq)
            else:
                # 缺 next_seq：用本页消息的最大 seq + 1 作为兜底推进值
                max_item_seq = max(
                    (int(i.get("seq") or 0) for i in chatdata if isinstance(i, dict)),
                    default=seq,
                )
                next_seq = max_item_seq + 1
            if next_seq <= seq:
                # 兜底推进值仍无法越过当前游标，视为异常数据，记警告并终止拉取，
                # 避免以相同 seq 无限重试（本页已处理的消息/死信仍会在下方收尾统一提交）。
                logger.warning(
                    "会话存档 next_seq 无进展，终止拉取防死循环 task_id=%s seq=%s next_seq=%s",
                    task_id, seq, next_seq,
                )
                break
            cursor.seq = next_seq
            cursor.last_pull_time = tracker.now
            cursor.updater = "system"
            db.add(cursor)
            tracker.commit()
            seq = next_seq

        # 任务收尾（死信不阻断；V1.05 FR-OPS-002 统一阈值分档）
        task = tracker.task
        task.end_time = datetime.now()
        fail_cnt = task.fail or 0
        task.status = final_task_status(task.total, task.success, fail_cnt)
        if fail_cnt == 0:
            task.remark = f"拉取完成：{page_count} 页，游标 seq 推进至 {seq}"
        elif task.status == "failed":
            task.remark = f"拉取完成：{page_count} 页，{fail_cnt} 条死信（超阈值判失败，游标 seq 推进至 {seq}）"
        else:
            task.remark = f"拉取完成：{page_count} 页，{fail_cnt} 条死信（游标已推进至 {seq}）"
        db.add(task)
        tracker.commit()
        logger.info(
            "会话存档同步结束 task_id=%s status=%s seq=%s total=%s success=%s fail=%s",
            task_id, task.status, seq, task.total, task.success, task.fail,
        )
        return task.status
    finally:
        # ⑪ 统计聚合（失败/部分数据也聚合，宁缺勿漏；异常只记日志不反噬任务）
        try:
            _aggregate_stat_daily(db, date.today())
        except Exception:  # noqa: BLE001
            logger.exception("会话存档统计聚合异常（不影响同步任务结果）")


async def _process_item(
    db: Session,
    tracker: _TaskTracker,
    item: Dict[str, Any],
    private_keys_by_ver: Dict[int, str],
    member_cache: Dict[str, Optional[int]],
    customer_cache: Dict[str, Optional[int]],
    client: Any,
    scope_userids: Optional[Set[str]] = None,
) -> None:
    """处理单条 chatdata：选私钥解密 → 范围过滤 → 解析 → 冗余外键 → upsert → 媒体拉取 → 死信兜底。"""
    msgid = str(item.get("msgid") or "")
    object_key = (msgid or item.get("seq") or "?")[:64]
    tracker.add_total(1)

    # ④ 按 publickey_ver 选私钥；缺私钥 → 死信 private_key_missing
    ver = item.get("publickey_ver")
    private_key = private_keys_by_ver.get(ver)
    if not private_key:
        _write_deadletter(db, item, FAIL_PRIVATE_KEY_MISSING, _item_summary(item))
        tracker.log(OBJECT_MSG, object_key, "skip", ok=False,
                    error_code="PRIVATE_KEY", error_msg="publickey_ver 对应私钥缺失")
        return

    # ⑤ 解密 + 解析（失败 → 死信 decrypt_failed / parse_failed）
    try:
        record = decrypt_chatdata_item(item, private_key)
        plaintext = json.loads(record["plaintext"])
    except ValueError as exc:
        _write_deadletter(db, item, FAIL_DECRYPT_FAILED, _item_summary(item))
        tracker.log(OBJECT_MSG, object_key, "skip", ok=False,
                    error_code="DECRYPT", error_msg=str(exc))
        return
    except (json.JSONDecodeError, TypeError) as exc:
        _write_deadletter(db, item, FAIL_PARSE_FAILED, _item_summary(item))
        tracker.log(OBJECT_MSG, object_key, "skip", ok=False,
                    error_code="PARSE", error_msg="明文非 JSON")
        return

    try:
        fields = _parse_message(plaintext)
        fields["publickey_ver"] = int(ver or 0)
    except Exception as exc:  # noqa: BLE001
        _write_deadletter(db, item, FAIL_PARSE_FAILED, _item_summary(item))
        tracker.log(OBJECT_MSG, object_key, "skip", ok=False,
                    error_code="PARSE", error_msg=type(exc).__name__)
        return

    # ⑤.5 存档员工范围过滤：名单非空时，发送方或单聊接收方命中名单才落库；
    #   群聊仅按发送方判定（tolist 全量成员无法与名单求交集成本过高）。
    #   命中记 skip（ok=True，不计失败），游标照常推进。
    if scope_userids:
        sender_hit = fields["sender_userid"] in scope_userids
        receiver_hit = (
            fields["receiver_type"] == "single"
            and fields["receiver_id"] in scope_userids
        )
        if not (sender_hit or receiver_hit):
            tracker.log(OBJECT_MSG, object_key, "skip", ok=True,
                        error_code="SCOPE", error_msg="不在存档员工范围内，跳过")
            return

    # ⑥ 冗余外键解析（发送者 / 接收者）
    sender_type, sender_member_id, sender_customer_id = _resolve_party(
        db, fields["sender_userid"], member_cache, customer_cache
    )
    fields["sender_type"] = sender_type
    fields["sender_member_id"] = sender_member_id
    fields["sender_customer_id"] = sender_customer_id

    if fields["receiver_type"] == "single" and fields["receiver_id"]:
        rtype, rmember_id, rcustomer_id = _resolve_party(
            db, fields["receiver_id"], member_cache, customer_cache
        )
        fields["receiver_member_id"] = rmember_id
        fields["receiver_customer_id"] = rcustomer_id
    else:
        # 群聊接收方维度本期不展开（tolist JSON，方案 §4.3 P2-2）
        fields["receiver_member_id"] = None
        fields["receiver_customer_id"] = None

    # ⑧ 媒体类型：窗口内拉取 + 加密落本地（失败写死信 media_fetch_failed，不阻塞消息落库）
    if fields["msg_type"] in MEDIA_TYPES and fields["sdkfileid"]:
        media_url, media_err_code, media_err_msg = await _fetch_and_save_media(
            client, fields["sdkfileid"], fields["msg_type"]
        )
        if media_url is not None:
            fields["media_url"] = media_url
        else:
            _write_deadletter(db, item, FAIL_MEDIA_FETCH_FAILED, _item_summary(item))
            tracker.log(OBJECT_MEDIA, object_key, "skip", ok=False,
                        error_code=media_err_code, error_msg=media_err_msg)

    # ⑦ 按 msgid upsert（幂等：已存在跳过）
    row = db.execute(
        select(WeComChatArchiveMsg).where(WeComChatArchiveMsg.msgid == fields["msgid"])
    ).scalar_one_or_none()
    if row is None:
        db.add(WeComChatArchiveMsg(
            creator="system", updater="system", sync_time=tracker.now, **fields
        ))
        action = "insert"
    else:
        action = "skip"
    tracker.log(OBJECT_MSG, object_key, action, ok=True)


async def _fetch_and_save_media(
    client: Any, sdkfileid: str, msg_type: str
) -> tuple:
    """拉取并加密落库媒体，返回 (media_url, error_code, error_msg)。

    成功返回 (相对路径, None, None)；失败返回 (None, code, msg)（脱敏）。
    """
    try:
        media = await call_with_retry(lambda: client.getmedia(sdkfileid))
    except WeComApiError as exc:
        code, msg = _error_of(exc)
        logger.warning("会话存档媒体拉取失败（errcode=%s），落死信 media_fetch_failed", code)
        return None, code, msg
    except Exception as exc:  # noqa: BLE001
        logger.exception("会话存档媒体拉取异常")
        return None, None, type(exc).__name__
    if not media:
        return None, None, "媒体内容为空"
    try:
        media_url = _save_media(sdkfileid, media, msg_type)
        return media_url, None, None
    except Exception as exc:  # noqa: BLE001
        logger.exception("会话存档媒体落库异常")
        return None, None, type(exc).__name__


# ---------------------------------------------------------------------------
# 统计聚合（方案 §7.1「触发当日统计聚合」，覆盖式 upsert 幂等）
# ---------------------------------------------------------------------------
def _conversation_key(row: WeComChatArchiveMsg) -> str:
    """会话聚合 key：单聊 min(sender,receiver):max(...)，群聊 room_id（§8 待明确 #7 建议）。"""
    if row.receiver_type == "group":
        return f"g:{row.room_id or ''}"
    a, b = row.sender_userid, row.receiver_id or ""
    return f"s:{min(a, b)}:{max(a, b)}"


def _aggregate_stat_daily(db: Session, stat_date: date) -> None:
    """聚合当日会话存档消息 → wecom_chat_archive_stat_daily（覆盖式 upsert）。

    - 归属成员：内部发送者 sender_member_id 优先，否则内部接收者 receiver_member_id
      （外部→内部方向的消息归属到内部成员）；两者皆空跳过
    - chat_total：该成员当日涉及的会话去重数；msg_total + 类型计数
    - store_dept_id 复用 app/sync/stats.py 的门店上溯口径
    """
    start = datetime.combine(stat_date, datetime.min.time())
    end = start + timedelta(days=1)
    rows = db.execute(
        select(WeComChatArchiveMsg).where(
            WeComChatArchiveMsg.msg_time >= start,
            WeComChatArchiveMsg.msg_time < end,
            WeComChatArchiveMsg.deleted == 0,
        )
    ).scalars().all()
    if not rows:
        return

    member_map: Dict[int, str] = {
        mid: uid
        for mid, uid in db.execute(select(WeComMember.id, WeComMember.wecom_userid)).all()
    }

    agg: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        member_userid: Optional[str] = None
        if row.sender_type == 1 and row.sender_member_id:
            member_userid = member_map.get(row.sender_member_id)
        if member_userid is None and row.receiver_member_id:
            member_userid = member_map.get(row.receiver_member_id)
        if not member_userid:
            continue

        entry = agg.setdefault(member_userid, {
            "msg_total": 0, "text_cnt": 0, "image_cnt": 0, "voice_cnt": 0,
            "video_cnt": 0, "file_cnt": 0, "link_cnt": 0, "chats": set(),
        })
        entry["msg_total"] += 1
        field = _TYPE_COUNT_FIELD.get(row.msg_type)
        if field:
            entry[field] += 1
        entry["chats"].add(_conversation_key(row))

    dept_index = _load_dept_index(db)
    member_dept_cache: Dict[str, Optional[int]] = {}
    for userid, entry in agg.items():
        store_dept_id = _resolve_store_dept(db, userid, dept_index, member_dept_cache)
        row = db.execute(
            select(WeComChatArchiveStatDaily).where(
                WeComChatArchiveStatDaily.member_userid == userid,
                WeComChatArchiveStatDaily.stat_date == stat_date,
            )
        ).scalar_one_or_none()
        if row is None:
            db.add(WeComChatArchiveStatDaily(
                stat_date=stat_date,
                member_userid=userid,
                store_dept_id=store_dept_id,
                msg_total=entry["msg_total"],
                chat_total=len(entry["chats"]),
                text_cnt=entry["text_cnt"],
                image_cnt=entry["image_cnt"],
                voice_cnt=entry["voice_cnt"],
                video_cnt=entry["video_cnt"],
                file_cnt=entry["file_cnt"],
                link_cnt=entry["link_cnt"],
                creator="system",
                updater="system",
            ))
        else:
            row.store_dept_id = store_dept_id
            row.msg_total = entry["msg_total"]
            row.chat_total = len(entry["chats"])
            row.text_cnt = entry["text_cnt"]
            row.image_cnt = entry["image_cnt"]
            row.voice_cnt = entry["voice_cnt"]
            row.video_cnt = entry["video_cnt"]
            row.file_cnt = entry["file_cnt"]
            row.link_cnt = entry["link_cnt"]
            row.updater = "system"
            db.add(row)
    db.commit()


# ---------------------------------------------------------------------------
# 独立 Runner（模块级单例）
# ---------------------------------------------------------------------------
class ChatArchiveRunner:
    """会话存档独立触发器：建任务 → 后台执行 → 维护运行中集合（不继承 SyncRunner）。"""

    def __init__(self) -> None:
        self._running: set = set()

    def trigger(self, operator: str = "system", trigger_type: str = "manual") -> int:
        """创建 chatarchive 任务（running）并后台执行，立即返回 task_id。

        - 事件循环内（手动触发 API）：asyncio.create_task 后台执行
        - 无事件循环（调度工作线程）：新起事件循环同步执行完
        """
        with SessionLocal() as db:
            task = WeComSyncTask(
                task_type=CHATARCHIVE_TASK_TYPE,
                trigger_type=trigger_type,
                status="running",
                total=0, success=0, fail=0,
                start_time=datetime.now(),
                creator=operator[:64],
                updater=operator[:64],
            )
            db.add(task)
            db.commit()
            db.refresh(task)
            task_id = task.id

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            bg = loop.create_task(self._execute(task_id))
            self._running.add(task_id)
            bg.add_done_callback(lambda _: self._running.discard(task_id))
        else:
            self._running.add(task_id)
            try:
                asyncio.run(self._execute(task_id))
            finally:
                self._running.discard(task_id)
        logger.info("会话存档同步已触发 task_id=%s trigger=%s", task_id, trigger_type)
        return task_id

    def is_running(self, task_id: int) -> bool:
        """进程内运行态查询。"""
        return task_id in self._running

    @staticmethod
    def has_running() -> bool:
        """DB 为准：是否存在 running 中的 chatarchive 任务（防重复触发）。"""
        with SessionLocal() as db:
            count = db.execute(
                select(func.count()).select_from(WeComSyncTask).where(
                    WeComSyncTask.task_type == CHATARCHIVE_TASK_TYPE,
                    WeComSyncTask.status == "running",
                )
            ).scalar()
            return bool(count)

    async def _execute(self, task_id: int) -> None:
        """解析凭证 → 构建 MsgAuditClient → 执行 run_chatarchive；异常收敛为失败。"""
        db = SessionLocal()
        try:
            config, corp_id, secret, private_keys_by_ver = _resolve_credentials(db)
            if config is None or not secret:
                _fail_task(db, task_id, "CONFIG",
                           "未找到启用中的会话存档配置或 secret 缺失/解密失败")
                return
            # 任务级并发信号量 + 进程级共享节奏（性能审查 P0-1）
            rate_limiter = RateLimiter(
                max_concurrency=CHATARCHIVE_RATE_CONCURRENCY,
                pacer=get_shared_api_pacer(),
            )
            client = MsgAuditClient(
                config.id, corp_id, secret, rate_limiter=rate_limiter
            )
            status = await run_chatarchive(db, client, task_id, private_keys_by_ver)
            logger.info("会话存档后台同步完成 task_id=%s status=%s", task_id, status)
        except WeComApiError as exc:
            _fail_task(db, task_id,
                       str(exc.errcode) if exc.errcode is not None else "WECOM", exc.errmsg)
        except DecryptError as exc:
            _fail_task(db, task_id, "DECRYPT", str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("会话存档同步执行异常 task_id=%s", task_id)
            _fail_task(db, task_id, "INTERNAL", f"{type(exc).__name__}")
        finally:
            db.close()
            self._running.discard(task_id)


# 进程级单例（路由与调度挂载点共用；worker 进程拆分后各自持有实例）
chatarchive_runner = ChatArchiveRunner()
