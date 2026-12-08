# -*- coding: utf-8 -*-
"""各导出类型的后端实现（feat/async-export-center，2026-12-08）。

每个导出器都遵循同一契约（见 engine.Exporter）：
- ``count``：预估总行数（提交时展示「待导出数据范围」）
- ``iter_batches``：**游标分批**产出已加工好的字符串行（禁止 OFFSET 深翻页）
- 口径与对应列表接口**完全一致**：能复用路由层 helper 的一律复用，
  避免「列表看到的」与「导出的」两份实现漂移

已接管的导出类型（对应改造前 6 处前端循环分页导出）：
| 类型 | 改造前前端位置 | 数据量级 |
|---|---|---|
| customers | btn-cust-export-filter（循环拉页 + 前端拼 CSV） | 62 万行，最卡 |
| loss_detail | lossExportExcel（1 万行上限）/ storeExportCsv('loss') | 万级 |
| member_rank | storeExportCsv('rank') | 千级 |
| group_owner_rank | storeExportCsv('owner') | 千级 |
| oper_log | operExportCsv（5000 行上限） | 十万级 |
| moment_store_daily | msdExportCsv（5000 行上限） | 千级 |
"""
import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from app.data_scope import VisibleScope, apply_follow_member_scope
from app.exports.engine import (
    Exporter,
    _csv_safe,
    add_way_label,
    fmt_time,
    follow_state_label,
    keyset_batches,
    mask_euid,
    register,
)
from app.loss_classify import LOSS_TYPE_UNKNOWN, loss_type_name
from app.models import (
    WeComCustomer,
    WeComCustomerFollow,
    WeComCustomerRuleTag,
    WeComCustomerTag,
    WeComFollowLossEvent,
    WeComGroupStatDaily,
    WeComMember,
    WeComMemberOperLog,
    WeComMemberOperLogMember,
    WeComMomentAlert,
    WeComMomentStoreDaily,
    WeComStatDaily,
)
from app.oper_types import oper_type_name
from app.rbac import (
    PERM_CUSTOMER_READ,
    PERM_OPERLOG_READ,
    PERM_STAT_READ,
)

logger = logging.getLogger("wecom.export.exporters")


# ---------------------------------------------------------------------------
# 参数解析工具
# ---------------------------------------------------------------------------
def _as_date(v: Any) -> Optional[date]:
    if not v:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except (ValueError, TypeError):
        return None


def _as_int(v: Any) -> Optional[int]:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (ValueError, TypeError):
        return None


def _as_str(v: Any, max_len: int = 64) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s[:max_len] if s else None


def _date_tag(params: Dict[str, Any], *keys: str) -> str:
    """文件名日期标签：优先取入参日期区间，否则用当天。"""
    vals = [_as_date(params.get(k)) for k in keys]
    vals = [v for v in vals if v]
    if len(vals) >= 2:
        return f"{vals[0]}~{vals[1]}"
    if len(vals) == 1:
        return str(vals[0])
    return datetime.now().strftime("%Y-%m-%d")


# ===========================================================================
# 1. 客户列表导出（62 万行主战场）
# ===========================================================================
CUSTOMER_HEADERS = [
    "客户", "external_userid", "企业标签", "跟进成员", "企微备注", "规则组标签",
    "个人标签", "所属门店", "跟进状态", "添加来源", "添加时间", "最近同步",
]


def _customer_scope_stmt(db: Session, scope: VisibleScope, params: Dict[str, Any]):
    """复用列表的筛选口径（build_customer_query），保证导出与列表逐条一致。"""
    from app.routers.customers import build_customer_query

    return build_customer_query(
        db, scope,
        keyword=_as_str(params.get("keyword")),
        follow_userid=_as_str(params.get("follow_userid")),
        store_dept_id=_as_int(params.get("store_dept_id")),
        tag_id=_as_str(params.get("tag_id")),
        follow_state=_as_str(params.get("follow_state")),
        add_way=_as_int(params.get("add_way")),
        add_time_start=_as_date(params.get("add_time_start")),
        add_time_end=_as_date(params.get("add_time_end")),
        status=_as_int(params.get("status")),
    )


def _customer_count(db: Session, scope: VisibleScope, params: Dict[str, Any]) -> int:
    stmt, _ = _customer_scope_stmt(db, scope, params)
    if stmt is None:
        return 0
    return int(db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0)


def _customer_rows(
    db: Session, scope: VisibleScope, params: Dict[str, Any], batch_size: int
) -> Iterator[List[List[str]]]:
    """游标分批取客户并加工成导出行。

    加工口径与前端 custExportPick 逐列对齐（改造前前端就是这么拼的），
    只是搬到后端执行——**排序按主键游标（id desc）**，与列表「最早跟进时间 desc」
    的展示序不同，但**行集合完全一致**（导出不需要与页面同序，且按时间排序
    无法走游标，62 万行会退化成全表物化）。
    """
    from app.routers.customers import _build_customer_items

    stmt, _ = _customer_scope_stmt(db, scope, params)
    if stmt is None:
        return
    for rows in keyset_batches(db, stmt, id_column=WeComCustomer.id, batch_size=batch_size):
        items = _build_customer_items(db, rows, scope)
        out: List[List[str]] = []
        for c in items:
            ent_list = [t for t in (c.tags or []) if not str(t.tag_id or "").startswith("st")]
            ent_names = "；".join((t.tag_name or t.tag_id or "") for t in ent_list)
            rule_names = [t.tag_name for t in (c.rule_tags or []) if t.tag_name]
            personal_names = [
                (f"{t.group_name}·" if t.group_name else "") + (t.tag_name or "")
                for t in (c.personal_tags or [])
            ]
            follows = c.follows or []
            out.append([
                c.name or "未设置昵称",
                mask_euid(c.external_userid),
                f"{ent_names or '—'}（{len(ent_list)}）",
                "、".join((f.member_name or f.wecom_userid or "") for f in follows),
                c.wecom_remark or "—",
                f"{'；'.join(rule_names) or '—'}（{len(rule_names)}）",
                f"{'；'.join(personal_names) or '—'}（{len(personal_names)}）",
                "、".join(c.store_names or []),
                follow_state_label(follows[0].follow_state) if follows else "—",
                add_way_label(c.add_way),
                fmt_time(c.add_time),
                fmt_time(c.sync_time),
            ])
        if out:
            yield out


register(Exporter(
    export_type="customers",
    label="客户列表",
    headers=CUSTOMER_HEADERS,
    filename=lambda p: f"客户_筛选结果_{_date_tag(p, 'add_time_start', 'add_time_end')}.csv",
    count=_customer_count,
    iter_batches=_customer_rows,
    perm=PERM_CUSTOMER_READ,
))


# ===========================================================================
# 2. 客户流失明细导出
# ===========================================================================
LOSS_HEADERS = [
    "客户", "external_userid", "跟进成员", "跟进成员userid", "所属门店",
    "流失类型", "判定置信度", "判定依据", "流失日期", "跟进状态", "添加时间",
]


def _loss_stmt(db: Session, scope: VisibleScope, params: Dict[str, Any]):
    """流失明细筛选（与 stats.stat_loss_detail 同口径）。"""
    from app.routers.stats import _group_store_guard, _member_store_ids_cached

    stmt = apply_follow_member_scope(
        select(WeComFollowLossEvent), scope, WeComFollowLossEvent.member_id,
    )
    member_userid = _as_str(params.get("member_userid"))
    keyword = _as_str(params.get("keyword"))
    d1 = _as_date(params.get("loss_date_start"))
    d2 = _as_date(params.get("loss_date_end"))
    if member_userid:
        stmt = stmt.where(WeComFollowLossEvent.wecom_userid == member_userid)
    if keyword:
        stmt = stmt.where(
            WeComFollowLossEvent.external_userid.in_(
                select(WeComCustomer.external_userid).where(
                    WeComCustomer.name.like(f"%{keyword}%")
                )
            )
        )
    if d1 is not None:
        stmt = stmt.where(WeComFollowLossEvent.loss_time >= datetime.combine(d1, time.min))
    if d2 is not None:
        stmt = stmt.where(WeComFollowLossEvent.loss_time <= datetime.combine(d2, time.max))
    store_dept_id = _as_int(params.get("store_dept_id"))
    if store_dept_id is not None:
        effective = _group_store_guard(db, scope, store_dept_id)
        m2stores = _member_store_ids_cached(db)
        in_store = [
            mid for mid, sids in m2stores.items()
            if effective in sids and (scope.member_ids is None or mid in scope.member_ids)
        ]
        if not in_store:
            return None
        stmt = stmt.where(WeComFollowLossEvent.member_id.in_(in_store))
    return stmt


def _loss_count(db: Session, scope: VisibleScope, params: Dict[str, Any]) -> int:
    stmt = _loss_stmt(db, scope, params)
    if stmt is None:
        return 0
    return int(db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0)


def _loss_rows(
    db: Session, scope: VisibleScope, params: Dict[str, Any], batch_size: int
) -> Iterator[List[List[str]]]:
    from app.routers.stats import _member_store_ids_cached, _store_names

    stmt = _loss_stmt(db, scope, params)
    if stmt is None:
        return
    m2stores = _member_store_ids_cached(db)
    for rows in keyset_batches(
        db, stmt, id_column=WeComFollowLossEvent.id, batch_size=batch_size
    ):
        ext_ids = [r.external_userid for r in rows]
        userids = [r.wecom_userid for r in rows]
        customer_map = {
            uid: (name or "")
            for uid, name in db.execute(
                select(WeComCustomer.external_userid, WeComCustomer.name).where(
                    WeComCustomer.external_userid.in_(ext_ids)
                )
            ).all()
        } if ext_ids else {}
        member_map: Dict[str, str] = {}
        store_map: Dict[str, str] = {}
        if userids:
            mrows = db.execute(
                select(WeComMember.wecom_userid, WeComMember.name, WeComMember.department_id)
                .where(WeComMember.wecom_userid.in_(userids))
            ).all()
            dept_names = _store_names(db, [r[2] for r in mrows])
            for uid, name, dept_id in mrows:
                member_map[uid] = name or ""
                if dept_id is not None:
                    store_map[uid] = dept_names.get(dept_id, "")
        # 读取时交接兜底（与列表同口径）：unknown 且客户当前被其他成员以 201/202 持有
        transfer_holders: Dict[str, Set[str]] = {}
        if ext_ids:
            for euid, uid in db.execute(
                select(
                    WeComCustomerFollow.external_userid, WeComCustomerFollow.wecom_userid
                ).where(
                    WeComCustomerFollow.status == 1,
                    WeComCustomerFollow.add_way.in_((201, 202)),
                    WeComCustomerFollow.external_userid.in_(ext_ids),
                )
            ).all():
                transfer_holders.setdefault(euid, set()).add(uid)

        out: List[List[str]] = []
        for r in rows:
            code = str(r.loss_type or LOSS_TYPE_UNKNOWN)
            detail = r.match_detail or ""
            if code == LOSS_TYPE_UNKNOWN and (transfer_holders.get(r.external_userid) or set()) - {r.wecom_userid}:
                code = "transfer"
                detail = detail or "读取时兜底：客户当前被其他成员以交接来源持有"
            out.append([
                customer_map.get(r.external_userid) or "未命名客户",
                r.external_userid,
                member_map.get(r.wecom_userid) or r.wecom_userid,
                r.wecom_userid,
                store_map.get(r.wecom_userid, ""),
                loss_type_name(code),
                r.match_confidence or "",
                detail,
                fmt_time(r.loss_time),
                _csv_safe(r.follow_state),
                fmt_time(r.add_time),
            ])
        if out:
            yield out


register(Exporter(
    export_type="loss_detail",
    label="客户流失明细",
    headers=LOSS_HEADERS,
    filename=lambda p: f"客户流失明细_{_date_tag(p, 'loss_date_start', 'loss_date_end')}.csv",
    count=_loss_count,
    iter_batches=_loss_rows,
    perm=PERM_STAT_READ,
))


# ===========================================================================
# 3. 成员排行导出（聚合结果，成员量级 ~2K，一次查询后分批产出）
# ===========================================================================
MEMBER_RANK_HEADERS = [
    "成员", "userid", "门店", "新增客户", "删除/拉黑", "聊天总数",
    "消息总数", "回复率", "平均回复时长(秒)",
]

_RANK_ORDER_COL = {
    "new_contact": "new", "negative_feedback": "negative", "chat": "chat",
    "message": "message", "reply": "reply", "reply_time": "reply_time",
}


def _member_rank_agg(
    db: Session, scope: VisibleScope, params: Dict[str, Any]
) -> Dict[str, dict]:
    """成员排行聚合（与 stats.stat_member_rank 同口径：官方聚合 + 本地真实新增）。"""
    from app.calibers import ADD_WAY_ACTIVE
    from app.routers.stats import (
        _group_store_guard,
        _member_store_ids_cached,
        _scoped_stat_stmt,
    )

    end = _as_date(params.get("end_date")) or date.today()
    start = _as_date(params.get("start_date")) or (end - timedelta(days=29))
    store_dept_id = _as_int(params.get("store_dept_id"))

    base = _scoped_stat_stmt(scope).where(
        WeComStatDaily.stat_date >= start, WeComStatDaily.stat_date <= end
    )
    effective_store = _group_store_guard(db, scope, store_dept_id)
    if effective_store is not None:
        base = base.where(WeComStatDaily.store_dept_id == effective_store)

    agg: Dict[str, dict] = {}
    for r in db.execute(
        base.group_by(WeComStatDaily.member_userid).with_only_columns(
            WeComStatDaily.member_userid,
            func.sum(WeComStatDaily.negative_feedback_cnt),
            func.sum(WeComStatDaily.chat_cnt),
            func.sum(WeComStatDaily.message_cnt),
            func.avg(WeComStatDaily.reply_percentage),
            func.avg(WeComStatDaily.avg_reply_time),
            func.max(WeComStatDaily.store_dept_id),
        )
    ).all():
        agg[r[0]] = {
            "negative": int(r[1] or 0), "chat": int(r[2] or 0),
            "message": int(r[3] or 0),
            "reply": (float(r[4]) if r[4] is not None else None),
            "reply_time": (float(r[5]) if r[5] is not None else None),
            "store": r[6], "new": 0,
        }

    if effective_store is None or effective_store != -1:
        new_stmt = select(WeComCustomerFollow.wecom_userid, func.count()).where(
            WeComCustomerFollow.add_time >= datetime.combine(start, time.min),
            WeComCustomerFollow.add_time < datetime.combine(end, time.min) + timedelta(days=1),
            WeComCustomerFollow.add_way.in_(ADD_WAY_ACTIVE),
        )
        if effective_store is not None:
            m2s = _member_store_ids_cached(db)
            mids = [mid for mid, ss in m2s.items() if effective_store in ss]
            store_uids = list(db.execute(
                select(WeComMember.wecom_userid).where(WeComMember.id.in_(mids or {-1}))
            ).scalars())
            new_stmt = new_stmt.where(
                WeComCustomerFollow.wecom_userid.in_(store_uids or {"__none__"})
            )
        for uid, cnt in db.execute(
            apply_follow_member_scope(
                new_stmt.group_by(WeComCustomerFollow.wecom_userid),
                scope, WeComCustomerFollow.member_id,
            )
        ).all():
            if uid in agg:
                agg[uid]["new"] = int(cnt or 0)
            else:
                agg[uid] = {
                    "negative": 0, "chat": 0, "message": 0, "reply": None,
                    "reply_time": None, "store": None, "new": int(cnt or 0),
                }
    return agg


def _member_rank_count(db: Session, scope: VisibleScope, params: Dict[str, Any]) -> int:
    return len(_member_rank_agg(db, scope, params))


def _member_rank_rows(
    db: Session, scope: VisibleScope, params: Dict[str, Any], batch_size: int
) -> Iterator[List[List[str]]]:
    from app.routers.stats import _store_names

    agg = _member_rank_agg(db, scope, params)
    order_by = params.get("order_by") or "new_contact"
    order_dir = params.get("order_dir") or "desc"
    key = _RANK_ORDER_COL.get(order_by, "new")

    all_rows = list(agg.items())
    non_null = [x for x in all_rows if x[1][key] is not None]
    null_rows = [x for x in all_rows if x[1][key] is None]
    non_null.sort(key=lambda x: x[0])
    non_null.sort(key=lambda x: x[1][key], reverse=(order_dir == "desc"))
    ordered = non_null + null_rows

    uids = [uid for uid, _ in ordered]
    name_map = {
        uid: (name or "")
        for uid, name in db.execute(
            select(WeComMember.wecom_userid, WeComMember.name).where(
                WeComMember.wecom_userid.in_(uids)
            )
        ).all()
    } if uids else {}
    dept_names = _store_names(db, [d["store"] for _, d in ordered if d["store"] is not None])

    for i in range(0, len(ordered), batch_size):
        chunk = ordered[i:i + batch_size]
        yield [
            [
                name_map.get(uid, "") or uid,
                uid,
                dept_names.get(d["store"], "") if d["store"] is not None else "",
                _csv_safe(d["new"]),
                _csv_safe(d["negative"]),
                _csv_safe(d["chat"]),
                _csv_safe(d["message"]),
                f"{round(d['reply'], 2)}%" if d["reply"] is not None else "",
                _csv_safe(int(d["reply_time"])) if d["reply_time"] is not None else "",
            ]
            for uid, d in chunk
        ]


register(Exporter(
    export_type="member_rank",
    label="成员排行",
    headers=MEMBER_RANK_HEADERS,
    filename=lambda p: f"成员排行_{_date_tag(p, 'start_date', 'end_date')}.csv",
    count=_member_rank_count,
    iter_batches=_member_rank_rows,
    perm=PERM_STAT_READ,
))


# ===========================================================================
# 4. 群主排行导出
# ===========================================================================
OWNER_RANK_HEADERS = [
    "群主", "userid", "门店", "新增群数", "群总数", "新增群人数", "消息数", "有消息群",
]


def _owner_rank_stmt(db: Session, scope: VisibleScope, params: Dict[str, Any]):
    """群主排行聚合语句（与 stats.stat_group_owner_rank 同口径）。"""
    from app.routers.stats import _group_store_guard, _scoped_group_stmt

    end = _as_date(params.get("end_date")) or (date.today() - timedelta(days=1))
    start = _as_date(params.get("start_date")) or (end - timedelta(days=29))
    if start > end:
        start = end
    effective_store = _group_store_guard(db, scope, _as_int(params.get("store_dept_id")))
    base = _scoped_group_stmt(scope).where(
        WeComGroupStatDaily.stat_date >= start, WeComGroupStatDaily.stat_date <= end,
    )
    if effective_store is not None:
        base = base.where(WeComGroupStatDaily.store_dept_id == effective_store)
    stmt = base.group_by(WeComGroupStatDaily.owner_userid).with_only_columns(
        WeComGroupStatDaily.owner_userid,
        func.sum(WeComGroupStatDaily.new_chat_cnt).label("new_chat_cnt"),
        func.sum(WeComGroupStatDaily.new_member_cnt).label("new_member_cnt"),
        func.sum(WeComGroupStatDaily.msg_total).label("msg_total"),
        func.max(WeComGroupStatDaily.chat_total).label("chat_total"),
        func.max(WeComGroupStatDaily.chat_has_msg).label("active_chat_cnt"),
        func.max(WeComGroupStatDaily.store_dept_id).label("store_dept_id"),
    )
    return stmt


def _owner_rank_count(db: Session, scope: VisibleScope, params: Dict[str, Any]) -> int:
    stmt = _owner_rank_stmt(db, scope, params)
    return int(db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0)


def _owner_rank_rows(
    db: Session, scope: VisibleScope, params: Dict[str, Any], batch_size: int
) -> Iterator[List[List[str]]]:
    from app.routers.stats import _store_names

    order_by = params.get("order_by") or "new_chat"
    stmt = _owner_rank_stmt(db, scope, params)
    if order_by == "chat_total":
        stmt = stmt.order_by(func.max(WeComGroupStatDaily.chat_total).desc(),
                             WeComGroupStatDaily.owner_userid.asc())
    elif order_by == "new_member":
        stmt = stmt.order_by(func.sum(WeComGroupStatDaily.new_member_cnt).desc(),
                             WeComGroupStatDaily.owner_userid.asc())
    elif order_by == "msg":
        stmt = stmt.order_by(func.sum(WeComGroupStatDaily.msg_total).desc(),
                             WeComGroupStatDaily.owner_userid.asc())
    elif order_by == "active":
        stmt = stmt.order_by(func.max(WeComGroupStatDaily.chat_has_msg).desc(),
                             WeComGroupStatDaily.owner_userid.asc())
    else:
        stmt = stmt.order_by(func.sum(WeComGroupStatDaily.new_chat_cnt).desc(),
                             WeComGroupStatDaily.owner_userid.asc())

    rows = db.execute(stmt).all()
    owner_ids = [r[0] for r in rows]
    name_map = {
        uid: (name or "")
        for uid, name in db.execute(
            select(WeComMember.wecom_userid, WeComMember.name).where(
                WeComMember.wecom_userid.in_(owner_ids)
            )
        ).all()
    } if owner_ids else {}
    dept_names = _store_names(db, [r[6] for r in rows])

    for i in range(0, len(rows), batch_size):
        chunk = rows[i:i + batch_size]
        yield [
            [
                name_map.get(r[0], "") or r[0],
                r[0],
                dept_names.get(r[6], "") if r[6] is not None else "",
                _csv_safe(int(r[1] or 0)),
                _csv_safe(int(r[4] or 0)),
                _csv_safe(int(r[2] or 0)),
                _csv_safe(int(r[3] or 0)),
                _csv_safe(int(r[5] or 0)),
            ]
            for r in chunk
        ]


register(Exporter(
    export_type="group_owner_rank",
    label="群主排行",
    headers=OWNER_RANK_HEADERS,
    filename=lambda p: f"群主排行_{_date_tag(p, 'start_date', 'end_date')}.csv",
    count=_owner_rank_count,
    iter_batches=_owner_rank_rows,
    perm=PERM_STAT_READ,
))


# ===========================================================================
# 5. 操作日志明细导出（十万级，必须游标分批）
# ===========================================================================
OPER_LOG_HEADERS = [
    "操作时间", "成员姓名", "成员userid", "所属门店", "部门", "操作类型", "记录详情",
]


def _oper_log_stmt(db: Session, scope: VisibleScope, params: Dict[str, Any]):
    """操作明细筛选（与 oper_log.oper_log_detail 同口径）。"""
    from app.routers.oper_log import _store_filter_userids

    end_d = _as_date(params.get("end")) or (date.today() - timedelta(days=1))
    start_d = _as_date(params.get("start")) or (end_d - timedelta(days=6))
    if start_d > end_d:
        start_d = end_d

    conds = [
        WeComMemberOperLog.oper_date >= start_d,
        WeComMemberOperLog.oper_date <= end_d,
    ]
    oper_type = _as_int(params.get("oper_type"))
    if oper_type is not None:
        conds.append(WeComMemberOperLog.oper_type == oper_type)
    userid = _as_str(params.get("userid"))
    if userid:
        conds.append(WeComMemberOperLog.userid == userid)
    keyword = _as_str(params.get("keyword"))
    if keyword:
        conds.append(WeComMemberOperLog.userid.in_(
            select(WeComMemberOperLogMember.userid).where(
                WeComMemberOperLogMember.name.like(f"%{keyword}%")
            )
        ))
    store_users = _store_filter_userids(db, scope, _as_int(params.get("store_dept_id")))
    if store_users is not None and not store_users:
        return None
    if store_users is not None:
        conds.append(WeComMemberOperLog.userid.in_(store_users))

    stmt = select(WeComMemberOperLog).where(*conds)
    if not scope.unrestricted:
        stmt = stmt.where(WeComMemberOperLog.userid.in_(scope.wecom_userids or set()))
    return stmt


def _oper_log_count(db: Session, scope: VisibleScope, params: Dict[str, Any]) -> int:
    stmt = _oper_log_stmt(db, scope, params)
    if stmt is None:
        return 0
    return int(db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0)


def _oper_log_rows(
    db: Session, scope: VisibleScope, params: Dict[str, Any], batch_size: int
) -> Iterator[List[List[str]]]:
    from app.routers.oper_log import _page_store_names

    stmt = _oper_log_stmt(db, scope, params)
    if stmt is None:
        return
    for rows in keyset_batches(
        db, stmt, id_column=WeComMemberOperLog.id, batch_size=batch_size
    ):
        uids = {r.userid for r in rows}
        member_rows = db.execute(
            select(
                WeComMemberOperLogMember.userid,
                WeComMemberOperLogMember.name,
                WeComMemberOperLogMember.dept_names,
            ).where(WeComMemberOperLogMember.userid.in_(uids))
        ).all() if uids else []
        member_map = {r[0]: (r[1] or "", r[2] or "") for r in member_rows}
        store_names = _page_store_names(db, uids)
        yield [
            [
                fmt_time(r.oper_time),
                member_map.get(r.userid, ("", ""))[0],
                r.userid,
                store_names.get(r.userid, ""),
                member_map.get(r.userid, ("", ""))[1],
                oper_type_name(r.oper_type),
                _csv_safe(r.payload),
            ]
            for r in rows
        ]


register(Exporter(
    export_type="oper_log",
    label="操作明细",
    headers=OPER_LOG_HEADERS,
    filename=lambda p: f"操作明细_{_date_tag(p, 'start', 'end')}.csv",
    count=_oper_log_count,
    iter_batches=_oper_log_rows,
    perm=PERM_OPERLOG_READ,
))


# ===========================================================================
# 6. 朋友圈门店日报导出
# ===========================================================================
MSD_HEADERS = [
    "数据日期", "门店", "个人发表", "企业发表(曝光)", "发表员工", "可见", "企业可见",
    "个人可见", "送达", "未送达", "送达率%", "评论", "点赞", "命中预警",
]

_MSD_RULE_CODES = ("deliver_rate_low", "reach_drop", "reach_spike")


def _msd_stmt(db: Session, scope: VisibleScope, params: Dict[str, Any]):
    from app.routers.stats import _visible_store_ids

    start_d = _as_date(params.get("start_date"))
    end_d = _as_date(params.get("end_date"))
    if start_d is None or end_d is None:
        raise ValueError("start_date / end_date 必填")
    if start_d > end_d:
        raise ValueError("start_date 不能晚于 end_date")
    if (end_d - start_d).days + 1 > 366:
        raise ValueError("查询区间最长 366 天")
    visible_stores = _visible_store_ids(db, scope)
    store_dept_id = _as_int(params.get("store_dept_id"))
    if store_dept_id is not None and visible_stores is not None \
            and store_dept_id not in visible_stores:
        store_dept_id = -1  # 越权哨兵：查询恒空
    stmt = select(WeComMomentStoreDaily).where(
        WeComMomentStoreDaily.deleted == 0,
        WeComMomentStoreDaily.stat_date >= start_d,
        WeComMomentStoreDaily.stat_date <= end_d,
    )
    if store_dept_id is not None:
        stmt = stmt.where(WeComMomentStoreDaily.store_dept_id == store_dept_id)
    if visible_stores is not None:
        stmt = stmt.where(WeComMomentStoreDaily.store_dept_id.in_(visible_stores or {-1}))
    return stmt


def _msd_count(db: Session, scope: VisibleScope, params: Dict[str, Any]) -> int:
    stmt = _msd_stmt(db, scope, params)
    return int(db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0)


def _msd_rows(
    db: Session, scope: VisibleScope, params: Dict[str, Any], batch_size: int
) -> Iterator[List[List[str]]]:
    from app.routers.stats import _store_names, _visible_store_ids

    start_d = _as_date(params.get("start_date"))
    end_d = _as_date(params.get("end_date"))
    stmt = _msd_stmt(db, scope, params)
    # 命中预警（区间内门店级三规则；与 stats.stat_store_moment_daily 同口径）
    visible_stores = _visible_store_ids(db, scope)
    alert_stmt = select(WeComMomentAlert).where(
        WeComMomentAlert.deleted == 0,
        WeComMomentAlert.moment_task_id == 0,
        WeComMomentAlert.alert_date >= start_d,
        WeComMomentAlert.alert_date <= end_d,
        WeComMomentAlert.rule_code.in_(_MSD_RULE_CODES),
    )
    store_dept_id = _as_int(params.get("store_dept_id"))
    if store_dept_id is not None:
        alert_stmt = alert_stmt.where(WeComMomentAlert.store_dept_id == store_dept_id)
    if visible_stores is not None:
        alert_stmt = alert_stmt.where(
            WeComMomentAlert.store_dept_id.in_(visible_stores or {-1})
        )
    rules_by_key: Dict[Tuple[date, int], List[str]] = {}
    for a in db.execute(alert_stmt).scalars().all():
        rules_by_key.setdefault((a.alert_date, a.store_dept_id), []).append(a.rule_code)

    for rows in keyset_batches(
        db, stmt, id_column=WeComMomentStoreDaily.id, batch_size=batch_size
    ):
        name_map = _store_names(db, [r.store_dept_id for r in rows])
        out: List[List[str]] = []
        for r in rows:
            vis = int(r.visible_cnt or 0)
            delivered = int(r.delivered_cnt or 0)
            rate = round(delivered / vis * 100, 1) if vis > 0 else None
            out.append([
                _csv_safe(r.stat_date),
                name_map.get(r.store_dept_id, "") or f"#{r.store_dept_id}",
                _csv_safe(int(r.personal_cnt or 0)),
                _csv_safe(int(r.corp_cnt or 0)),
                _csv_safe(int(r.sender_cnt or 0)),
                _csv_safe(vis),
                _csv_safe(int(r.corp_visible or 0)),
                _csv_safe(int(r.personal_visible or 0)),
                _csv_safe(delivered),
                _csv_safe(int(r.undelivered_cnt or 0)),
                f"{rate}%" if rate is not None else "",
                _csv_safe(int(r.comment_cnt or 0)),
                _csv_safe(int(r.like_cnt or 0)),
                "、".join(sorted(set(rules_by_key.get((r.stat_date, r.store_dept_id)) or []))),
            ])
        if out:
            yield out


register(Exporter(
    export_type="moment_store_daily",
    label="朋友圈门店日报",
    headers=MSD_HEADERS,
    filename=lambda p: f"朋友圈门店日报_{_date_tag(p, 'start_date', 'end_date')}.csv",
    count=_msd_count,
    iter_batches=_msd_rows,
    perm=PERM_STAT_READ,
))
