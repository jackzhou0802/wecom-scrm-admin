# -*- coding: utf-8 -*-
"""客户群全量同步流程（同步引擎设计 §3.3，W6）。

流程：
① get_follow_user_list → 配置了客户联系权限的成员白名单（与客户同步同源）
② 白名单按 ≤100 群主分批（**81017 坑位**：不指定 owner_filter 且可见范围 >1000
   时企微报 81017，必须分批传入 owner_filter.userid_list）
③ 逐批 groupchat/list（cursor 分页，limit ≤1000）→ 该批群主名下的 chat_id 集合
④ 逐群 groupchat/get → 群详情（name/owner/create_time/notice/member_list）
⑤ upsert wecom_group_chat（chat_id 唯一；owner_member_id 冗余本地成员 id，
   未入库时建占位行——行级数据权限按此过滤）
⑥ upsert wecom_group_member（chat_id + member_userid 唯一；type 1 内部 / 2 外部，
   外部成员 unionid 列级加密 + 盲索引，同 W4 口径）
⑦ 快照对比：
   - 群消失：群主 ∈ 白名单但本次 list 未出现 → status=0（解散，软失效）
   - 成员消失：本次 member_list 未出现的有效成员 → status=0（退群/被移出）

防误判口径（与 W4 客户同步一致）：
- 某批 list 失败 → 该批群主的存量群**不参与**快照解散判定（避免误软失效），
  记失败日志后继续下一批（partial 兜底）
- 某群 get 失败 → 该群不参与成员快照判定（chat_id 已在 listed 中，
  也不会被误判解散）

成员级失败隔离（不中断同步）：某批群主 list 失败 → 二分降级到单群主，只把真正
失败的群主计入 failed_owners（豁免解散判定），同批其余群主照常同步；群主已离职/
不在可见范围（60111 等 member_gone 错误）→ 跳过且不计失败。

幂等：全部按业务唯一键 upsert；unionid 密文为随机值，变更检测用确定性盲索引。
安全：外部成员 unionid 列级加密（评估报告 §2.1.2），库内无明文；
错误信息经 sanitize_errmsg 脱敏。
"""
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.crypto import blind_index, encrypt_sensitive
from app.models import (
    WeComGroupChat,
    WeComGroupMember,
    WeComMember,
    WeComSyncLog,
    WeComSyncTask,
)
from app.sync.contacts import _TaskTracker, _error_of
from app.sync.retry import MEMBER_GONE_MSG, call_members_with_degrade, call_with_retry
from app.sync.task_status import apply_final_status
from wecom_client.contacts import WeComApiError, sanitize_errmsg
from wecom_client.groupchat import OWNER_FILTER_LIMIT

logger = logging.getLogger("wecom.sync.groups")

# 对象类型（wecom_sync_log.object_type）
OBJECT_GROUP = "group"
OBJECT_GROUP_MEMBER = "group_member"

OPERATOR = "admin"


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _task_failed(db: Session, task_id: int, error_code: Optional[str], error_msg: Optional[str]) -> None:
    """任务级失败（白名单拉取失败等）：落失败状态 + 一条整体失败日志（remark 脱敏）。"""
    db.rollback()
    task = db.get(WeComSyncTask, task_id)
    if task is None:
        return
    task.status = "failed"
    task.end_time = datetime.now()
    task.total = (task.total or 0) + 1
    task.fail = (task.fail or 0) + 1
    remark = f"[{error_code or 'ERROR'}] {sanitize_errmsg(error_msg, limit=200) or ''}"
    task.remark = remark[:255]
    db.add(task)
    db.add(
        WeComSyncLog(
            sync_task_id=task_id,
            object_type=OBJECT_GROUP,
            object_key="*",
            action="skip",
            status=0,
            error_code=str(error_code)[:32] if error_code is not None else None,
            error_msg=sanitize_errmsg(error_msg, limit=255),
            sync_time=datetime.now(),
        )
    )
    db.commit()
    logger.error("客户群同步任务 #%s 失败：%s", task_id, task.remark)


def _ts_to_dt(value: Any) -> Optional[datetime]:
    """企微 unix 秒时间戳 → datetime（数据库设计 §4.6：统一转 DATETIME 存储）。"""
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value))
    except (TypeError, ValueError, OSError):
        return None


def _resolve_member(db: Session, wecom_userid: str, now: datetime) -> int:
    """解析群主本地成员 id；成员未入库（通讯录未同步/新群主）时建占位行。

    占位行保证 owner_member_id 可解析，行级数据权限（apply_follow_member_scope）
    按 member_id 过滤不失效；下次通讯录同步会按 wecom_userid upsert 补全详情。
    """
    row = db.execute(
        select(WeComMember.id).where(WeComMember.wecom_userid == wecom_userid)
    ).scalar_one_or_none()
    if row is not None:
        return row
    stub = WeComMember(
        wecom_userid=wecom_userid, name="", status=1,
        sync_time=now, creator=OPERATOR, updater=OPERATOR,
    )
    db.add(stub)
    db.flush()
    return stub.id


def _parse_group_fields(gc: Dict[str, Any]) -> Dict[str, Any]:
    """归一 groupchat/get 的 group_chat 字段。"""
    member_list = gc.get("member_list")
    if not isinstance(member_list, list):
        member_list = []
    return {
        "name": (str(gc.get("name"))[:128] or None) if gc.get("name") else None,
        "owner": str(gc.get("owner") or "")[:64],
        "member_count": len(member_list),
        "notice": (str(gc.get("notice"))[:512] or None) if gc.get("notice") else None,
        "create_time": _ts_to_dt(gc.get("create_time")),
    }


def _parse_member_fields(m: Dict[str, Any]) -> Dict[str, Any]:
    """归一 member_list 条目；外部成员 unionid 列级加密 + 盲索引（不落明文）。"""
    member_type = int(m.get("type") or 1)
    unionid = m.get("unionid") if member_type == 2 else None
    unionid = str(unionid) if unionid else None
    return {
        "member_type": member_type,
        "join_time": _ts_to_dt(m.get("join_time")),
        # 密文为随机值（每次独立 DEK/nonce），等值判断改用确定性盲索引
        "unionid_enc": encrypt_sensitive(unionid),
        "unionid_blind": blind_index(unionid),
    }


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
async def run_groups_sync(db: Session, client: Any, task_id: int) -> str:
    """执行客户群全量同步（阻塞至完成）。返回任务最终状态。

    - client：GroupChatClient 或任意实现 get_follow_user_list / groupchat_list /
      groupchat_get 的可 mock 对象
    - 白名单拉取失败（授权/网络类）→ 任务直接 failed
    - 单批 list 失败 / 单群 get 失败 → 记对象级失败日志，继续（partial 兜底），
      且失败批次/群不参与快照软失效判定（防误判，口径同 W4）
    """
    tracker = _TaskTracker(db, task_id)
    logger.info("客户群同步开始 task_id=%s", task_id)

    # ---------------- ① 成员白名单 ----------------
    try:
        follow_users: List[Dict[str, Any]] = await call_with_retry(client.get_follow_user_list)
    except WeComApiError as exc:
        code, msg = _error_of(exc)
        _task_failed(db, task_id, code, msg)
        return "failed"
    except Exception as exc:  # noqa: BLE001
        code, msg = _error_of(exc)
        logger.exception("客户群白名单拉取异常 task_id=%s", task_id)
        _task_failed(db, task_id, code, msg)
        return "failed"

    whitelist: List[str] = [str(u.get("userid")) for u in follow_users if u.get("userid")]
    if not whitelist:
        task = tracker.task
        task.end_time = datetime.now()
        task.status = "success"
        task.remark = "客户联系成员白名单为空（未配置可见范围或无成员开通权限）"
        db.add(task)
        db.commit()
        logger.info("客户群同步结束（白名单为空）task_id=%s", task_id)
        return "success"

    # ---------------- ②③ 按 ≤100 群主分批 list（cursor 分页） ----------------
    # listed: 本次 list 阶段实际出现的 chat_id 集合（解散快照的判定基准；
    # 批次失败时该批群主的群不在 listed 中，存量群不被误判解散）
    # failed_owners: 拉取失败批次的群主集合——解散快照对其整体豁免
    # （该批群主的存量群本次未被枚举，缺失 ≠ 解散，口径同 W4 客户同步）
    listed: Set[str] = set()
    failed_owners: Set[str] = set()
    skipped_gone = 0  # 离职/不在可见范围而跳过的群主数（良性，不计失败）

    async def _fetch_owner_chat_ids(sub: List[str]) -> List[str]:
        """群主子集 → cursor 分页 groupchat/list → chat_id 列表（降级二分时按子集调用）。"""
        ids: List[str] = []
        cursor = ""
        while True:
            page = await call_with_retry(
                lambda b=sub, c=cursor: client.groupchat_list(owner_filter=b, cursor=c)
            )
            for item in page.get("group_chat_list") or []:
                cid = str(item.get("chat_id") or "")
                if cid:
                    ids.append(cid)
            cursor = page.get("next_cursor") or ""
            if not cursor:
                break
        return ids

    for i in range(0, len(whitelist), OWNER_FILTER_LIMIT):
        batch = whitelist[i:i + OWNER_FILTER_LIMIT]
        batch_key = f"batch{i // OWNER_FILTER_LIMIT + 1}:{batch[0]}"
        try:
            # 整批失败 → 二分降级：只把真正失败的群主计入 failed_owners，其余照常
            chat_ids, failed = await call_members_with_degrade(batch, _fetch_owner_chat_ids)
        except WeComApiError as exc:
            # 鉴权类错误 / 熔断（接口整体异常）：整批失败（不参与解散判定）
            code, msg = _error_of(exc)
            tracker.log(OBJECT_GROUP, batch_key, "skip", ok=False, error_code=code, error_msg=msg)
            failed_owners.update(batch)
            logger.warning("客户群同步：批次 %s 拉取失败，跳过该批（不参与解散判定）", batch_key)
            continue
        except Exception as exc:  # noqa: BLE001
            code, msg = _error_of(exc)
            logger.exception("客户群列表拉取异常 task_id=%s batch=%s", task_id, len(batch))
            tracker.log(OBJECT_GROUP, batch_key, "skip", ok=False, error_code=code, error_msg=msg)
            failed_owners.update(batch)
            logger.warning("客户群同步：批次 %s 拉取异常，跳过该批（不参与解散判定）", batch_key)
            continue
        for owner, exc in failed.items():
            code, msg = _error_of(exc)
            failed_owners.add(owner)
            if exc.member_gone:
                skipped_gone += 1
                tracker.log(OBJECT_GROUP, owner, "skip", ok=True,
                            error_code=code, error_msg=MEMBER_GONE_MSG)
                logger.warning("群主 %s 已离职或不在应用可见范围（%s），跳过", owner, code)
            else:
                tracker.log(OBJECT_GROUP, owner, "skip", ok=False, error_code=code, error_msg=msg)
                logger.warning("群主 %s 名下客户群列表拉取失败（%s），跳过（不参与解散判定）",
                               owner, code)
        listed.update(chat_ids)

    if not listed and (tracker.task.fail or 0) == 0:
        task = tracker.task
        task.end_time = datetime.now()
        task.status = "success"
        task.remark = f"白名单 {len(whitelist)} 个成员名下暂无客户群"
        db.add(task)
        db.commit()
        logger.info("客户群同步结束（无群）task_id=%s", task_id)
        return "success"

    # ---------------- ④⑤⑥ 逐群 get → upsert 群 + 成员 ----------------
    now = tracker.now
    for cid in sorted(listed):
        try:
            gc = await call_with_retry(lambda c=cid: client.groupchat_get(c))
        except WeComApiError as exc:
            code, msg = _error_of(exc)
            tracker.log(OBJECT_GROUP, cid, "skip", ok=False, error_code=code, error_msg=msg)
            continue
        except Exception as exc:  # noqa: BLE001
            code, msg = _error_of(exc)
            logger.exception("客户群详情拉取异常 task_id=%s chat_id=%s", task_id, cid)
            tracker.log(OBJECT_GROUP, cid, "skip", ok=False, error_code=code, error_msg=msg)
            continue
        if not isinstance(gc, dict) or not gc.get("chat_id"):
            tracker.log(OBJECT_GROUP, cid, "skip", ok=False, error_code="EMPTY",
                        error_msg="groupchat/get 返回空详情")
            continue

        fields = _parse_group_fields(gc)
        owner = fields["owner"] or (gc.get("owner") or "")
        if not owner:
            tracker.log(OBJECT_GROUP, cid, "skip", ok=False, error_code="NO_OWNER",
                        error_msg="群详情缺少群主 userid，跳过")
            continue

        # 群主表 upsert（chat_id 唯一；fields 含 owner，单独以 owner 变量传避免 kwarg 冲突）
        grow = db.execute(
            select(WeComGroupChat).where(WeComGroupChat.chat_id == cid)
        ).scalar_one_or_none()
        if grow is None:
            grow = WeComGroupChat(
                chat_id=cid,
                owner=owner,
                owner_member_id=_resolve_member(db, owner, now),
                status=1,
                sync_time=now,
                creator=OPERATOR, updater=OPERATOR,
                **{k: v for k, v in fields.items() if k != "owner"},
            )
            db.add(grow)
            db.flush()
            action = "insert"
        else:
            compare_fields = dict(fields)
            changed = any(getattr(grow, k) != v for k, v in compare_fields.items()) or \
                grow.owner != owner or grow.status != 1
            if changed:
                for k, v in fields.items():
                    setattr(grow, k, v)
                grow.owner = owner
                grow.owner_member_id = _resolve_member(db, owner, now)
                grow.status = 1
                grow.sync_time = now
                grow.updater = OPERATOR
                db.add(grow)
                action = "update"
            else:
                action = "skip"
                grow.sync_time = now
                db.add(grow)
        tracker.add_total(1)
        tracker.log(OBJECT_GROUP, cid, action, ok=True)

        # 成员表 upsert（chat_id + member_userid 唯一）
        member_list = gc.get("member_list")
        if not isinstance(member_list, list):
            member_list = []
        current_members: Set[str] = set()
        for m in member_list:
            if not isinstance(m, dict):
                continue
            muid = str(m.get("userid") or "")
            if not muid:
                continue
            current_members.add(muid)
            mfields = _parse_member_fields(m)
            mrow = db.execute(
                select(WeComGroupMember).where(
                    WeComGroupMember.chat_id == cid,
                    WeComGroupMember.member_userid == muid,
                )
            ).scalar_one_or_none()
            if mrow is None:
                mrow = WeComGroupMember(
                    chat_id=cid,
                    member_userid=muid,
                    status=1,
                    sync_time=now,
                    creator=OPERATOR, updater=OPERATOR,
                    **{k: v for k, v in mfields.items()},
                )
                db.add(mrow)
                db.flush()
                maction = "insert"
            else:
                # unionid_enc 为随机密文，等值判断用盲索引 unionid_blind
                compare = {k: v for k, v in mfields.items() if k != "unionid_enc"}
                mchanged = any(getattr(mrow, k) != v for k, v in compare.items()) or mrow.status != 1
                if mchanged:
                    for k, v in mfields.items():
                        setattr(mrow, k, v)
                    mrow.status = 1
                    mrow.sync_time = now
                    mrow.updater = OPERATOR
                    db.add(mrow)
                    maction = "update"
                else:
                    maction = "skip"
                    mrow.sync_time = now
                    db.add(mrow)
            tracker.add_total(1)
            tracker.log(OBJECT_GROUP_MEMBER, f"{cid}:{muid}"[:64], maction, ok=True)

        # 成员快照：本群有效成员中本次未出现 → status=0（退群/被移出，软失效）
        existing_members = db.execute(
            select(WeComGroupMember).where(
                WeComGroupMember.chat_id == cid,
                WeComGroupMember.status == 1,
            )
        ).scalars().all()
        for mrow in existing_members:
            if mrow.member_userid in current_members:
                continue
            mrow.status = 0
            mrow.sync_time = now
            mrow.updater = OPERATOR
            db.add(mrow)
            tracker.add_total(1)
            tracker.log(OBJECT_GROUP_MEMBER, f"{cid}:{mrow.member_userid}"[:64], "delete", ok=True)

    # ---------------- ⑦ 群快照：白名单群主的存量群未在本次 list 出现 → 解散 ----------------
    # 解散判定范围 = 白名单 - 拉取失败批次的群主（失败批次整体豁免，防误判）
    stale_owner_scope = set(whitelist) - failed_owners
    if stale_owner_scope:
        stale_groups = db.execute(
            select(WeComGroupChat).where(
                WeComGroupChat.status == 1,
                WeComGroupChat.owner.in_(stale_owner_scope),
            )
        ).scalars().all()
    else:
        stale_groups = []
    for grow in stale_groups:
        if grow.chat_id in listed:
            continue
        grow.status = 0
        grow.sync_time = now
        grow.updater = OPERATOR
        db.add(grow)
        tracker.add_total(1)
        tracker.log(OBJECT_GROUP, grow.chat_id, "delete", ok=True)

    tracker.commit()

    # ---------------- 任务收尾 ----------------
    task = tracker.task
    task.end_time = datetime.now()
    # V1.05 FR-OPS-002：统一阈值分档（见 app/sync/task_status.py）
    apply_final_status(task)
    if skipped_gone:
        task.remark = f"跳过离职/不可见群主 {skipped_gone}（名下存量群保持不变）"[:255]
    db.add(task)
    db.commit()
    logger.info(
        "客户群同步结束 task_id=%s status=%s total=%s success=%s fail=%s listed=%s",
        task_id, task.status, task.total, task.success, task.fail, len(listed),
    )
    return task.status
