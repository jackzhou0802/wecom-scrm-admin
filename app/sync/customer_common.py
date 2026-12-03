# -*- coding: utf-8 -*-
"""客户数据落库共享层（W10 T2 抽取，w10_design.md §1.3.2）。

从 app/sync/customers.py ④⑤⑥⑦ 段原样抽取（行为逐行不变，W4 套件全绿为硬验收），
供三条落库路径共用（禁止旁路手写 upsert——保证 unionid 加密盲索引/软删 status=0/
占位成员 _resolve_member 口径三处一致，设计 §六.6）：

- upsert_contact_details：batch 详情 → 客户主表 + 跟进关系 upsert
- release_stale_follows：快照解除 + 全解除客户主表软失效
- refresh_customer_tags：客户级标签聚合刷新

调用方：
- app/sync/customers.py（W4 全量同步，④⑤⑥⑦ 改为调用本模块）
- app/sync/customer_init.py（W10 初始化引擎，shard 级事务复用）
- app/sync/customer_delta.py（W10 定时增量，解除对显式模式复用）
"""
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from app.crypto import blind_index, encrypt_sensitive
from app.models import (
    WeComCustomer,
    WeComCustomerFollow,
    WeComCustomerTag,
    WeComFollowLossEvent,
    WeComMember,
)
from app.sync.contacts import _TaskTracker

logger = logging.getLogger("wecom.sync.customer_common")

# 对象类型（wecom_sync_log.object_type；与 customers.py 原常量同值）
OBJECT_CUSTOMER = "customer"
OBJECT_FOLLOW = "follow"

OPERATOR = "admin"


# ---------------------------------------------------------------------------
# 字段归一工具（原 customers.py 原样抽取）
# ---------------------------------------------------------------------------
def _ts_to_dt(value: Any) -> Optional[datetime]:
    """企微 unix 秒时间戳 → datetime（数据库设计 §4.6：统一转 DATETIME 存储）。"""
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value))
    except (TypeError, ValueError, OSError):
        return None


def _clean_avatar(raw: Any) -> Optional[str]:
    """客户头像只接受 http(s) URL。

    企微偶发在 avatar 字段返回非 URL 脏值（线上实测：某客户 avatar 是一段含 GBK
    残字节的乱码，导致整页响应解码失败）。此类值落库无意义且会让前端出现裂图，
    统一置 None。
    """
    if not raw:
        return None
    value = str(raw)
    return value[:512] if value.startswith(("http://", "https://")) else None


def _parse_contact_fields(ec: Dict[str, Any]) -> Dict[str, Any]:
    """归一 external_contact 字段；unionid 列级加密 + 盲索引（不落明文）。"""
    unionid = ec.get("unionid")
    return {
        "name": (str(ec["name"])[:128] if ec.get("name") else None),
        "avatar": _clean_avatar(ec.get("avatar")),
        "type": int(ec["type"]) if ec.get("type") is not None else None,
        "gender": int(ec["gender"]) if ec.get("gender") is not None else None,
        "unionid_enc": encrypt_sensitive(unionid),
        "unionid_blind": blind_index(unionid),
        "corp_name": (str(ec.get("corp_name"))[:128] or None) if ec.get("corp_name") else None,
        "corp_full_name": (str(ec.get("corp_full_name"))[:255] or None) if ec.get("corp_full_name") else None,
    }


def _follow_tag_ids(fi: Dict[str, Any]) -> List[str]:
    """跟进信息里的标签 id 列表（去重、排序）。

    官方格式（batch/get_by_user，2026-11-25 线上实证）：
        ``follow_info.tag_id: ["etXXX", "etYYY"]``  —— 字符串数组
    兼容：``follow_info.tags``（字符串数组，或 ``[{"tag_id": ...}]`` 对象数组——历史 mock 形态）。
    此前只读 ``tags`` 键，而企微实际返回的是 ``tag_id`` → 61.7 万条关系的标签恒为空。
    """
    raw = fi.get("tag_id")
    if not isinstance(raw, list):
        raw = fi.get("tags")
    ids: Set[str] = set()
    for t in raw or []:
        if isinstance(t, dict):
            t = t.get("tag_id") or t.get("id")
        if t:
            ids.add(str(t))
    return sorted(ids)


def _parse_follow_fields(fi: Dict[str, Any]) -> Dict[str, Any]:
    """归一 follow_info 字段（批量接口仅返回 tag_id，无标签名）。"""
    tag_ids = _follow_tag_ids(fi)
    return {
        "follow_state": (str(fi.get("state"))[:64] if fi.get("state") is not None else None),
        "add_way": int(fi["add_way"]) if fi.get("add_way") is not None else None,
        "add_time": _ts_to_dt(fi.get("createtime")),
        "wecom_remark": (str(fi.get("remark"))[:255] or None) if fi.get("remark") else None,
        "oper_userid": (str(fi.get("oper_userid"))[:64] or None) if fi.get("oper_userid") else None,
        "tag_ids": json.dumps(tag_ids, ensure_ascii=False) if tag_ids else None,
    }


def _ensure_members(db: Session, userids: List[str], now: datetime) -> Dict[str, int]:
    """批量解析跟进成员本地 id（原 _resolve_member 批量形态，占位口径不变）。

    成员未入库（通讯录未同步/新成员）时批量建占位行（status=1 name=''，下次
    通讯录同步按 wecom_userid upsert 补全），行级数据权限（apply_follow_member_scope）
    按 member_id 过滤不失效。

    差异备案（QA 确认点③）：批量版对本次 relations 涉及的全部 uid 预建——脏数据
    场景（follow 行存在但 member 无行）会比原逐行版多建占位行，已审查允许。
    """
    if not userids:
        return {}
    member_map: Dict[str, int] = {}
    for i in range(0, len(userids), _BULK_CHUNK):
        rows = db.execute(
            select(WeComMember.id, WeComMember.wecom_userid)
            .where(WeComMember.wecom_userid.in_(userids[i:i + _BULK_CHUNK]))
        ).all()
        for mid, uid in rows:
            member_map[uid] = mid
    missing = [uid for uid in userids if uid not in member_map]
    if missing:
        stubs = [
            WeComMember(wecom_userid=uid, name="", status=1, sync_time=now,
                        creator=OPERATOR, updater=OPERATOR)
            for uid in missing
        ]
        db.add_all(stubs)
        db.flush()
        for stub in stubs:
            member_map[stub.wecom_userid] = stub.id
    return member_map


# 批量分块大小：SQLite in 变量上限 999 安全边界内（主表 in / tuple in / 成员 in 通用）
_BULK_CHUNK = 500


def entries_to_maps(
    entries: Sequence[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[Tuple[str, str], Dict[str, Any]], Dict[str, List[str]]]:
    """batch/get_by_user 的 external_contact_list entries → 共享 upsert 入参三元组。

    返回 (contact_map, follow_info_map, relations)：
    - contact_map: external_userid -> external_contact
    - follow_info_map: (wecom_userid, external_userid) -> follow_info
    - relations: wecom_userid -> [external_userid, ...]（顺序保留）
    初始化/增量引擎的 shard entries 经此归一后进入统一落库口径。
    """
    contact_map: Dict[str, Dict[str, Any]] = {}
    follow_info_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    relations: Dict[str, List[str]] = {}
    for entry in entries:
        ec = entry.get("external_contact") or {}
        fi = entry.get("follow_info") or {}
        euid = ec.get("external_userid")
        if not euid:
            continue
        euid = str(euid)
        contact_map[euid] = ec
        fuid = fi.get("userid")
        if fuid:
            fuid = str(fuid)
            follow_info_map[(fuid, euid)] = fi
            relations.setdefault(fuid, [])
            if euid not in relations[fuid]:
                relations[fuid].append(euid)
    return contact_map, follow_info_map, relations


# ---------------------------------------------------------------------------
# ④⑤ batch 详情 → 客户主表 + 跟进关系 upsert（原 customers.py 原样抽取）
# ---------------------------------------------------------------------------
def upsert_contact_details(
    db: Session,
    tracker: _TaskTracker,
    contact_map: Dict[str, Dict[str, Any]],
    follow_info_map: Dict[Tuple[str, str], Dict[str, Any]],
    relations: Dict[str, List[str]],
    now: datetime,
) -> Dict[str, Any]:
    """客户主表（external_userid 唯一）+ 跟进关系（wecom_userid+external_userid 唯一）upsert。

    返回 {"customer_ids": {euid: id}, "customer_actions": {euid: action}, "seen_pairs": set}。
    行为与 W4 customers.py 原段逐行一致（幂等：无变化 skip 不重写）。

    批量化形态（T5，QA 审查通过：只改查询与写入形态，不改任何判定逻辑）：
    - 主表/关系/成员逐行 select → 分块（500）in / tuple in 预读；
    - insert 行收集后统一 flush（insertmanyvalues 批量 RETURNING 取 id）；
    - 逐行判定（insert/update/skip 分类、变更检测字段集、add_way 聚合、
      skip 仅刷 sync_time/add_way 两列防密文漂移、follow skip 不补 member_id、
      update 分支 member_id 惰性补全）与原版逐行一致；
    - tracker.log 逐行记账（动作分类计数账不漂）；
    - 遍历顺序不变（sorted(all_euids) 外层），log 顺序可复现；
    - 函数出口统一 flush：保证后续 release_stale_follows / refresh_customer_tags
      同事务可见（红线 8）。
    """
    customer_ids: Dict[str, int] = {}
    customer_actions: Dict[str, str] = {}
    all_euids: Set[str] = set()
    for uid_list in relations.values():
        all_euids.update(uid_list)
    sorted_euids = sorted(all_euids)

    # 倒排索引（T5 提速，行为等价）：euid -> [(uid, follow_info)]，一次 O(pairs)
    # 构建，替代下方 customer/follow 两处「for uid in relations if euid in
    # relations[uid]」的 O(成员数×列表长) 重复扫描。append 顺序 = relations 插入序
    # （外层 sorted_euids 遍历顺序不变，log 顺序可复现）。
    follows_by_euid: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    for uid, uid_list in relations.items():
        for euid in uid_list:
            follows_by_euid.setdefault(euid, []).append(
                (uid, follow_info_map.get((uid, euid), {}))
            )

    # ---------------- ④ 主表：分块预读 + 逐行判定 ----------------
    existing_customers: Dict[str, WeComCustomer] = {}
    for i in range(0, len(sorted_euids), _BULK_CHUNK):
        rows = db.execute(
            select(WeComCustomer)
            .where(WeComCustomer.external_userid.in_(sorted_euids[i:i + _BULK_CHUNK]))
        ).scalars().all()
        for r in rows:
            existing_customers[r.external_userid] = r

    customer_rows: Dict[str, WeComCustomer] = {}
    for euid in sorted_euids:
        ec = contact_map.get(euid)
        follows: List[Tuple[str, Dict[str, Any]]] = follows_by_euid.get(euid, [])
        if ec is None and not follows:
            continue  # list 与批量均无此客户（异常数据），跳过
        fields: Dict[str, Any] = {}
        if ec is not None:
            fields = _parse_contact_fields(ec)
        # add_way：取跟进关系中最新一条非空 add_way（按 add_time 降序取第一个）
        add_way = None
        for _, fi in sorted(follows, key=lambda x: x[1].get("createtime") or 0, reverse=True):
            if fi.get("add_way") is not None:
                add_way = int(fi["add_way"])
                break
        row = existing_customers.get(euid)
        if row is None:
            row = WeComCustomer(
                external_userid=euid,
                add_way=add_way,
                status=1,
                sync_time=now,
                creator=OPERATOR, updater=OPERATOR,
                **fields,
            )
            db.add(row)
            action = "insert"
        else:
            # 变更检测不含 sync_time / add_way（add_way 取最新即可直接写）；
            # unionid_enc 为随机密文（每次加密独立 DEK/nonce，恒不相等），
            # 等值判断改用确定性盲索引 unionid_blind
            compare_fields = {k: v for k, v in fields.items() if k != "unionid_enc"}
            changed = any(getattr(row, k) != v for k, v in compare_fields.items()) or \
                row.add_way != add_way or row.status != 1
            if changed:
                for k, v in fields.items():
                    setattr(row, k, v)
                row.add_way = add_way
                row.status = 1
                row.sync_time = now
                row.updater = OPERATOR
                db.add(row)
                action = "update"
            else:
                action = "skip"
                # 红线 1/2：skip 仍刷 sync_time + add_way（仅两列 setattr，
                # 不整行 UPDATE——防 unionid_enc 密文漂移）
                row.sync_time = now
                row.add_way = add_way
                db.add(row)
        customer_rows[euid] = row
        customer_actions[euid] = action
        tracker.add_total(1)
        tracker.log(OBJECT_CUSTOMER, euid, action, ok=True)

    if customer_rows:
        # 统一 flush：insert 行经 insertmanyvalues 批量 RETURNING 填 id；
        # update/skip 的 dirty 列一并执行（下轮询/commit 可见）
        db.flush()
    for euid, row in customer_rows.items():
        customer_ids[euid] = row.id

    # ---------------- ⑤ 跟进关系：分块预读 + 逐行判定 ----------------
    # 遍历顺序与原版一致（sorted(all_euids) 外层 + relations 插入序内层）
    pairs: List[Tuple[str, str]] = []
    seen_pairs: Set[Tuple[str, str]] = set()
    for euid in sorted_euids:
        if euid not in customer_ids:
            continue
        for uid, _fi in follows_by_euid.get(euid, []):
            pairs.append((uid, euid))
            seen_pairs.add((uid, euid))

    follow_rows: Dict[Tuple[str, str], WeComCustomerFollow] = {}
    for i in range(0, len(pairs), _BULK_CHUNK):
        rows = db.execute(
            select(WeComCustomerFollow).where(
                tuple_(WeComCustomerFollow.wecom_userid,
                       WeComCustomerFollow.external_userid).in_(pairs[i:i + _BULK_CHUNK])
            )
        ).scalars().all()
        for r in rows:
            follow_rows[(r.wecom_userid, r.external_userid)] = r

    member_map = _ensure_members(db, sorted(relations), now)

    follow_actions: Dict[Tuple[str, str], str] = {}
    for uid, euid in pairs:
        fi = follow_info_map.get((uid, euid), {})
        ff = _parse_follow_fields(fi)
        frow = follow_rows.get((uid, euid))
        if frow is None:
            frow = WeComCustomerFollow(
                customer_id=customer_ids[euid],
                external_userid=euid,
                wecom_userid=uid,
                member_id=member_map[uid],
                status=1,
                sync_time=now,
                creator=OPERATOR, updater=OPERATOR,
                **ff,
            )
            db.add(frow)
            action = "insert"
        else:
            changed = any(getattr(frow, k) != v for k, v in ff.items()) or \
                frow.status != 1 or frow.customer_id != customer_ids[euid]
            if changed:
                for k, v in ff.items():
                    setattr(frow, k, v)
                frow.customer_id = customer_ids[euid]
                # 确认点②：member_id 惰性补全（仅空时补，非无条件覆盖）
                frow.member_id = frow.member_id or member_map[uid]
                frow.status = 1
                frow.sync_time = now
                frow.updater = OPERATOR
                db.add(frow)
                action = "update"
            else:
                action = "skip"
                # 红线 1/2：skip 仅刷 sync_time（不补 member_id——原版 skip
                # 分支不触发 _resolve_member）
                frow.sync_time = now
                db.add(frow)
        tracker.add_total(1)
        tracker.log(OBJECT_FOLLOW, f"{uid}:{euid}"[:64], action, ok=True)
        follow_actions[(uid, euid)] = action

    if pairs:
        # 统一 flush：follow insert 批量执行；保证后续 release_stale_follows
        # 同事务可见（红线 8）
        db.flush()

    return {
        "customer_ids": customer_ids,
        "customer_actions": customer_actions,
        "seen_pairs": seen_pairs,
        "follow_actions": follow_actions,
    }


# ---------------------------------------------------------------------------
# ⑥ 快照解除 + 全解除客户主表软失效（原 customers.py 原样抽取，双模式）
# ---------------------------------------------------------------------------
def release_stale_follows(
    db: Session,
    tracker: _TaskTracker,
    whitelist_or_pairs: Any,
    now: datetime,
    seen_pairs: Optional[Set[Tuple[str, str]]] = None,
) -> Set[str]:
    """解除「本地有效但本次缺失」的跟进关系 + 全解除客户主表软失效。

    双模式（w10_design.md §1.3.2 whitelist_or_pairs）：
    - 全量模式（W4/customers.py）：传白名单成员集合 set[str] + seen_pairs（本次有效对），
      对白名单成员名下所有 status=1 关系做快照对比；
    - 显式模式（W10 delta/事件）：传解除对集合 set[tuple(uid, euid)]（seen_pairs 不传），
      直接对给定对做软删——单成员失败豁免由调用方决定传入哪些对。

    返回本次被软失效（status 1→0）的 external_userid 集合。
    """
    stale: List[WeComCustomerFollow] = []
    if seen_pairs is not None:
        # 全量模式：白名单成员名下有效关系，缺失即解除
        whitelist_set = set(whitelist_or_pairs)
        stale_follows: Sequence[WeComCustomerFollow] = db.execute(
            select(WeComCustomerFollow).where(
                WeComCustomerFollow.status == 1,
                WeComCustomerFollow.wecom_userid.in_(whitelist_set),
            )
        ).scalars().all()
        stale = [f for f in stale_follows if (f.wecom_userid, f.external_userid) not in seen_pairs]
    else:
        # 显式模式：直接给定的解除对（只处理 status=1 的有效行）
        pairs = set(whitelist_or_pairs)
        if pairs:
            uid_list = list({p[0] for p in pairs})
            rows = db.execute(
                select(WeComCustomerFollow).where(
                    WeComCustomerFollow.status == 1,
                    WeComCustomerFollow.wecom_userid.in_(uid_list),
                )
            ).scalars().all()
            stale = [f for f in rows if (f.wecom_userid, f.external_userid) in pairs]

    released_customers: Set[str] = set()
    if stale:
        tracker.add_total(len(stale))
    for frow in stale:
        frow.status = 0
        frow.sync_time = now
        frow.updater = OPERATOR
        db.add(frow)
        # 方案 C（2026-11-30）：解除事件流水——status 是「当前状态」，重新添加会覆盖
        # 回 1、历史证据丢失；在此（三路径唯一 1→0 落库点）同事务追加事件行。
        # 幂等：uk (wecom_userid, external_userid, loss_time)；任务重入时 status 已 0
        # 不会再进 stale，天然一次一事件。
        db.add(WeComFollowLossEvent(
            customer_id=frow.customer_id,
            external_userid=frow.external_userid,
            member_id=frow.member_id,
            wecom_userid=frow.wecom_userid,
            follow_state=frow.follow_state,
            add_way=frow.add_way,
            add_time=frow.add_time,
            loss_time=now,
            sync_task_id=tracker.task_id,
            creator=OPERATOR,
            updater=OPERATOR,
        ))
        tracker.log(OBJECT_FOLLOW, f"{frow.wecom_userid}:{frow.external_userid}"[:64], "delete", ok=True)
    # 显式 flush：本函数所在会话可能 autoflush=False（如单元测试），
    # 需保证下方 remaining 查询能看到已置 status=0 的解除关系
    if stale:
        db.flush()
    # 全部关系解除的客户 → 主表 status=0（软失效）
    # 候选集 = 本次被解除关系涉及的外部客户，
    # 只要这些客户名下再无任何有效跟进关系即软失效
    if stale:
        candidate_euids: Set[str] = {f.external_userid for f in stale}
        remaining = db.execute(
            select(WeComCustomerFollow.external_userid).where(
                WeComCustomerFollow.status == 1,
                WeComCustomerFollow.external_userid.in_(candidate_euids),
            )
        ).scalars().all()
        remaining_set = set(remaining)
        for euid in sorted(candidate_euids):
            if euid in remaining_set:
                continue
            crow = db.execute(
                select(WeComCustomer).where(WeComCustomer.external_userid == euid)
            ).scalar_one_or_none()
            if crow is not None and crow.status != 0:
                crow.status = 0
                crow.sync_time = now
                crow.updater = OPERATOR
                db.add(crow)
                released_customers.add(euid)
                tracker.add_total(1)
                tracker.log(OBJECT_CUSTOMER, euid, "update", ok=True)
    return released_customers


# ---------------------------------------------------------------------------
# ⑦ 客户级标签聚合刷新（原 customers.py 原样抽取）
# ---------------------------------------------------------------------------
def refresh_customer_tags(
    db: Session,
    customer_ids: Dict[str, int],
    now: datetime,
) -> None:
    """刷新 wecom_customer_tag（客户级标签聚合 = 各有效跟进关系 tag_ids 并集）。

    customer_ids: external_userid -> wecom_customer.id（仅对本次涉及客户刷新）。

    批量实现（T5 dry-run 实证瓶颈：逐客户 2 次 SELECT，60 万库 45 万客户 =
    90 万次查询需数小时）→ 分块流式聚合（~900 次分块查询，<10s）；行为等价
    （wanted/existing 集合运算口径与逐客户版一致），仅查询形态变更。
    """
    if not customer_ids:
        return
    euids = list(customer_ids.keys())
    cid_list = sorted(set(customer_ids.values()))

    # 分块拉取有效关系 tag_ids（wanted 并集；SQLite 变量上限 999 内取 500/块）
    wanted_by_cid: Dict[int, Set[str]] = {}
    for i in range(0, len(euids), 500):
        rows = db.execute(
            select(WeComCustomerFollow.external_userid, WeComCustomerFollow.tag_ids).where(
                WeComCustomerFollow.external_userid.in_(euids[i:i + 500]),
                WeComCustomerFollow.status == 1,
            )
        ).all()
        for euid, payload in rows:
            if not payload:
                continue
            cid = customer_ids.get(euid)
            if cid is None:
                continue
            try:
                wanted_by_cid.setdefault(cid, set()).update(
                    t for t in json.loads(payload) if t
                )
            except (ValueError, TypeError):
                continue

    # 分块拉取现有聚合行（existing 集合）
    existing_by_cid: Dict[int, Set[str]] = {}
    for i in range(0, len(cid_list), 500):
        rows = db.execute(
            select(WeComCustomerTag.customer_id, WeComCustomerTag.tag_id).where(
                WeComCustomerTag.customer_id.in_(cid_list[i:i + 500])
            )
        ).all()
        for cid, tag_id in rows:
            existing_by_cid.setdefault(cid, set()).add(tag_id)

    # 差集写（行为与逐客户版一致：删 wanted 外的、补 existing 外的）
    for cid in cid_list:
        wanted = wanted_by_cid.get(cid, set())
        existing = existing_by_cid.get(cid, set())
        for tag_id in existing - wanted:
            db.execute(
                WeComCustomerTag.__table__.delete().where(
                    WeComCustomerTag.customer_id == cid, WeComCustomerTag.tag_id == tag_id
                )
            )
        for tag_id in wanted - existing:
            db.add(WeComCustomerTag(customer_id=cid, tag_id=tag_id, sync_time=now))


def rebuild_customer_tags_from_follows(db: Session, now: datetime, batch: int = 2000) -> int:
    """用已落库的有效跟进关系，重算全部有效客户的标签聚合。不访问企业微信。

    增量只给新增关系拉详情。老客户身上的标签变了，要等每周日的客户全量
    把 tag_ids 写回来。这一步让解除关系、以及库里已经写下的 tag_ids，
    反映到标签人数上。按客户分批提交，返回重算过的客户数。
    """
    last_id = 0
    seen = 0
    while True:
        cids = db.execute(
            select(WeComCustomer.id).where(
                WeComCustomer.status == 1,
                WeComCustomer.id > last_id,
            ).order_by(WeComCustomer.id).limit(batch)
        ).scalars().all()
        if not cids:
            break
        last_id = int(cids[-1])
        pairs = db.execute(
            select(WeComCustomer.external_userid, WeComCustomer.id).where(
                WeComCustomer.id.in_(cids)
            )
        ).all()
        mapping = {euid: cid for euid, cid in pairs if euid and cid}
        refresh_customer_tags(db, mapping, now)
        db.commit()
        seen += len(mapping)
    logger.info("客户标签聚合已按本地跟进关系重算，客户 %s", seen)
    return seen
