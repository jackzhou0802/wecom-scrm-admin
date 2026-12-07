# -*- coding: utf-8 -*-
"""跟进关系解除原因判定（0025，2026-12-07）。

wecom_follow_loss_event 记录**一切** 1→0 解除，落库时无法区分原因。本模块按
可获得的两类证据把 loss_type 从 unknown 收敛为确定值：

判定优先级（与既有「交接剔除」口径保持一致，避免预警规则口径漂移）：
1. **transfer（内部交接）**——该客户当前仍被**其他成员**以 add_way∈{201,202}
   且 status=1 有效持有。与 app/routers/stats.py 的 `_is_handover`、
   app/sync/member_oper_log.py 的 `_transfer_counts` 完全同口径（常量取
   app.calibers.ADD_WAY_TRANSFER）。置信度 high。
2. **employee_delete（员工删除客户）**——企微 100178 成员操作日志 oper_type=2
   （删除外部联系人）在「同成员 + 时间窗」内存在记录，且 payload detail_info
   中的客户昵称与该客户主表 name 匹配。置信度 high（唯一命中）/ medium（多候选）。
3. **unknown（未判定）**——两类证据都没有。**不等于**「客户删除/拉黑员工」：
   企微侧 externalcontact/list 对客户删除/拉黑仍返回关系、详情无删除标识，
   官方只给成员级 negative_feedback_cnt 聚合，无法生成客户级标识，因此不做
   伪标识，只标 unknown + low 并写明原因。

硬约束（实证，2026-12-07）：
- oper_type=2 的 payload 只有 detail_info / ip / time / oper_type / userid，
  **不含 external_userid**，只能按「成员 + 昵称 + 时间窗」匹配。
- detail_info 形态：`微信联系人昵称：xxx`（13363/13476）、含全角逗号
  （55 条，如 `微信联系人昵称：宝马，曾镇龙`）、`企业微信联系人昵称:xxx, 联系人
  企业全称:yyy`（58 条，半角冒号）。解析时前缀兼容全/半角冒号，昵称候选同时
  取「整串」与「分隔符前段」，避免把含逗号的真实昵称截断失配。
- 时间窗：loss_time 是**发现**解除的同步时刻（增量每 4 小时），真实删除发生在
  之前，故取 [loss_time - 3 天, loss_time + 1 小时]。线上 213 条事件实证：
  207 条唯一命中（97.2%）、1 条多候选、5 条未命中（客户改名 / 无对应日志 /
  昵称为空或符号）。
- 客户重名严重（43.1 万客户仅 29.9 万不同昵称），改名会导致失配 → 落 unknown，
  不猜。

增量入口 `classify_pending`：unknown 事件 + 近 7 天事件（交接判定依赖**当前**
持有状态，删除日志次日 04:00 才同步，因此近期事件需反复重判）。
"""
import json
import logging
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.calibers import ADD_WAY_TRANSFER
from app.models import (
    WeComCustomer,
    WeComCustomerFollow,
    WeComFollowLossEvent,
    WeComMemberOperLog,
)

logger = logging.getLogger("wecom.loss_classify")

# loss_type 取值（与 migrations/versions/0025 注释一致）
LOSS_TYPE_TRANSFER = "transfer"
LOSS_TYPE_EMPLOYEE_DELETE = "employee_delete"
LOSS_TYPE_UNKNOWN = "unknown"

# 置信度
CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"

# 中文名（接口/前端展示单一出口）
LOSS_TYPE_NAMES: Dict[str, str] = {
    LOSS_TYPE_TRANSFER: "内部交接",
    LOSS_TYPE_EMPLOYEE_DELETE: "员工删除客户",
    LOSS_TYPE_UNKNOWN: "未判定",
}

# 删除日志匹配时间窗：真实删除早于发现时刻（增量每 4 小时），留 3 天覆盖
# 跨天/漏跑；发现后 1 小时兜底时钟漂移。
MATCH_WINDOW_BEFORE = timedelta(days=3)
MATCH_WINDOW_AFTER = timedelta(hours=1)

# 增量重判窗口：交接判定依赖当前持有状态、删除日志次日 04:00 才到，
# 近 7 天事件每轮重判（幂等覆盖）。
RECLASSIFY_DAYS = 7

# 单批事件上限（防长事务；调用方可循环直到返回 0）
BATCH_SIZE = 500

# 昵称分隔符：全角/半角逗号、分号。昵称本身可能含逗号，故候选同时保留整串。
_NICK_SEPARATORS = ("；", ";", "，", ",")
_NICK_PREFIXES = (
    "微信联系人昵称：",
    "微信联系人昵称:",
    "企业微信联系人昵称：",
    "企业微信联系人昵称:",
)


def extract_nicknames(detail_info: Optional[str]) -> List[str]:
    """从 oper_type=2 的 detail_info 解析客户昵称候选（整串优先）。

    返回去重后的候选列表（顺序：整串 → 分隔符前段）。无法解析返回空列表。
    """
    if not detail_info:
        return []
    text = detail_info.strip()
    for prefix in _NICK_PREFIXES:
        if text.startswith(prefix):
            raw = text[len(prefix):].strip()
            break
    else:
        return []
    if not raw:
        return []
    cands = [raw]
    for sep in _NICK_SEPARATORS:
        if sep in raw:
            head = raw.split(sep, 1)[0].strip()
            if head and head not in cands:
                cands.append(head)
    return cands


def _nickname_from_payload(payload: Optional[str]) -> List[str]:
    if not payload:
        return []
    try:
        detail = json.loads(payload).get("detail_info")
    except (ValueError, AttributeError, TypeError):
        return []
    return extract_nicknames(detail)


def _chunked(seq: Sequence[str], size: int) -> Iterable[List[str]]:
    for i in range(0, len(seq), size):
        yield list(seq[i:i + size])


def classify_events(db: Session, event_ids: Sequence[int]) -> Dict[str, int]:
    """对给定事件 id 批量判定并回写 loss_type / match_confidence / match_detail。

    幂等：同输入重复执行结果一致（判定只依赖当前数据状态）。
    返回 {loss_type: 数量} 统计。不 commit，由调用方决定事务边界。
    """
    stats: Dict[str, int] = {
        LOSS_TYPE_TRANSFER: 0,
        LOSS_TYPE_EMPLOYEE_DELETE: 0,
        LOSS_TYPE_UNKNOWN: 0,
    }
    if not event_ids:
        return stats

    events = (
        db.execute(
            select(WeComFollowLossEvent).where(WeComFollowLossEvent.id.in_(list(event_ids)))
        )
        .scalars()
        .all()
    )
    if not events:
        return stats

    ext_ids = sorted({e.external_userid for e in events if e.external_userid})
    userids = sorted({e.wecom_userid for e in events if e.wecom_userid})

    # ① 客户名（昵称匹配基准）
    name_map: Dict[str, str] = {}
    for chunk in _chunked(ext_ids, 500):
        for euid, name in db.execute(
            select(WeComCustomer.external_userid, WeComCustomer.name).where(
                WeComCustomer.external_userid.in_(chunk)
            )
        ).all():
            if name:
                name_map[str(euid)] = str(name)

    # ② 交接持有者：客户当前被哪些成员以 201/202 有效持有
    holders: Dict[str, Set[str]] = {}
    for chunk in _chunked(ext_ids, 500):
        for euid, uid in db.execute(
            select(
                WeComCustomerFollow.external_userid,
                WeComCustomerFollow.wecom_userid,
            ).where(
                WeComCustomerFollow.status == 1,
                WeComCustomerFollow.add_way.in_(ADD_WAY_TRANSFER),
                WeComCustomerFollow.external_userid.in_(chunk),
            )
        ).all():
            holders.setdefault(str(euid), set()).add(str(uid))

    # ③ 删除日志候选：按成员 + 全局时间窗一次性取（无 N+1）
    loss_times = [e.loss_time for e in events if e.loss_time]
    oper_rows: Dict[str, List[Tuple[int, datetime, List[str]]]] = {}
    if userids and loss_times:
        win_start = min(loss_times) - MATCH_WINDOW_BEFORE
        win_end = max(loss_times) + MATCH_WINDOW_AFTER
        for uid, oid, otime, payload in db.execute(
            select(
                WeComMemberOperLog.userid,
                WeComMemberOperLog.id,
                WeComMemberOperLog.oper_time,
                WeComMemberOperLog.payload,
            ).where(
                WeComMemberOperLog.oper_type == 2,
                WeComMemberOperLog.userid.in_(userids),
                WeComMemberOperLog.oper_time >= win_start,
                WeComMemberOperLog.oper_time <= win_end,
            )
        ).all():
            nicks = _nickname_from_payload(payload)
            if nicks:
                oper_rows.setdefault(str(uid), []).append((int(oid), otime, nicks))

    for ev in events:
        euid = str(ev.external_userid or "")
        uid = str(ev.wecom_userid or "")
        name = name_map.get(euid)

        # 优先级 1：内部交接（其他成员以 201/202 有效持有）
        other_holders = (holders.get(euid) or set()) - {uid}
        if other_holders:
            ev.loss_type = LOSS_TYPE_TRANSFER
            ev.match_confidence = CONFIDENCE_HIGH
            ev.match_detail = (
                f"客户当前被其他成员以交接来源持有：{','.join(sorted(other_holders))[:180]}"
            )
            stats[LOSS_TYPE_TRANSFER] += 1
            continue

        # 优先级 2：员工删除客户（同成员删除日志 + 昵称匹配 + 时间窗）
        matched: List[int] = []
        if name and ev.loss_time:
            lo = ev.loss_time - MATCH_WINDOW_BEFORE
            hi = ev.loss_time + MATCH_WINDOW_AFTER
            for oid, otime, nicks in oper_rows.get(uid, []):
                if otime is None or otime < lo or otime > hi:
                    continue
                if name in nicks:
                    matched.append(oid)
        if matched:
            ev.loss_type = LOSS_TYPE_EMPLOYEE_DELETE
            if len(matched) == 1:
                ev.match_confidence = CONFIDENCE_HIGH
                ev.match_detail = f"命中成员删除外部联系人日志 oper_log_id={matched[0]}"
            else:
                ev.match_confidence = CONFIDENCE_MEDIUM
                ev.match_detail = (
                    f"命中 {len(matched)} 条同名删除日志："
                    f"{','.join(str(x) for x in sorted(matched))[:180]}"
                )
            stats[LOSS_TYPE_EMPLOYEE_DELETE] += 1
            continue

        # 优先级 3：未判定（不猜客户侧原因）
        ev.loss_type = LOSS_TYPE_UNKNOWN
        ev.match_confidence = CONFIDENCE_LOW
        if not name:
            reason = "客户主表无昵称，无法与删除日志匹配"
        elif not ev.loss_time:
            reason = "缺少解除发现时间"
        else:
            reason = "时间窗内无同成员同名删除日志（客户改名/无日志/昵称不可解析）"
        if ev.add_way in ADD_WAY_TRANSFER:
            reason += "；该关系本身为交接来源且当前无其他持有人"
        ev.match_detail = reason[:255]
        stats[LOSS_TYPE_UNKNOWN] += 1

    return stats


def classify_pending(db: Session, limit: int = BATCH_SIZE) -> Dict[str, int]:
    """增量判定：unknown 事件 + 近 RECLASSIFY_DAYS 天事件（需重判），单批。

    返回 {loss_type: 数量}；调用方负责 commit。limit 达上限时说明还有积压，
    调用方可循环调用直到返回总数为 0。
    """
    now = datetime.now()
    recent_since = now - timedelta(days=RECLASSIFY_DAYS)
    rows = db.execute(
        select(WeComFollowLossEvent.id)
        .where(
            (WeComFollowLossEvent.loss_type == LOSS_TYPE_UNKNOWN)
            | (WeComFollowLossEvent.loss_time >= recent_since)
        )
        .order_by(WeComFollowLossEvent.id.desc())
        .limit(limit)
    ).scalars().all()
    if not rows:
        return {}
    return classify_events(db, [int(r) for r in rows])


def run_classify_pending(db: Session, max_batches: int = 20) -> Dict[str, int]:
    """循环 classify_pending 直到无待判事件或达 max_batches，末尾 commit。

    供同步任务尾部与手动回填脚本调用；异常由调用方兜底（不影响主任务）。
    """
    total: Dict[str, int] = {}
    for _ in range(max_batches):
        stats = classify_pending(db)
        if not stats:
            break
        db.commit()
        for k, v in stats.items():
            total[k] = total.get(k, 0) + v
        if sum(stats.values()) < BATCH_SIZE:
            break
    if total:
        logger.info("流失原因判定完成：%s", total)
    return total


def loss_type_name(loss_type: Optional[str]) -> str:
    """loss_type → 中文名（接口/前端展示唯一出口，未知值兜底「未判定」）。"""
    return LOSS_TYPE_NAMES.get(str(loss_type or ""), LOSS_TYPE_NAMES[LOSS_TYPE_UNKNOWN])
