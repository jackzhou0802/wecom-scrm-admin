# -*- coding: utf-8 -*-
"""成员操作日志查询接口（M2，/api/v1/wecom/oper-log，OPER_LOG_tech §6）。

数据源口径：
- 聚合（overview/trend/types）= 日汇总表 wecom_member_oper_log_daily（看板聚合
  唯一数据源，明细表仅补拉追溯用）；明细表查询（/detail）走 (oper_time) 索引分页
- 预警（/alerts）= wecom_oper_log_alert，全公司口径 userid 为哨兵 __company__
  → 前端显示「全公司」，不 JOIN 成员快照
- 成员姓名 = LEFT JOIN 独立快照表 wecom_member_oper_log_member（历史行保留，
  离职成员仍显示最后快照；无快照回退原 userid）

行级权限：userid ∈ scope.wecom_userids（get_visible_scope，与 stats 同口径——
ALL 档不限定、其余档按可见成员的企微 userid 过滤）。全部接口
require_perm(PERM_OPERLOG_READ)；同步触发（wecom_sync POST /oper-log）
另要求 PERM_SYNC_TRIGGER（已在挂载点实现）。
"""
import os
from datetime import date, datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app import schemas
from app.data_scope import VisibleScope, get_visible_scope
from app.db import get_db
from app.models import (
    WeComDepartment,
    WeComMember,
    WeComMemberOperLog,
    WeComMemberOperLogDaily,
    WeComMemberOperLogMember,
    WeComOperLogAlert,
)
from app.rbac import (
    PERM_ALERTCENTER_MANAGE,
    PERM_ALERTCENTER_READ,
    PERM_ALERT_HANDLE,
    PERM_OPERLOG_READ,
    LoginUser,
    require_auth,
    require_perm,
)
from app.sync.member_oper_log import (
    ALERT_DEL_COMPANY_DAILY_DEFAULT,
    ALERT_DEL_MEMBER_DAILY_DEFAULT,
    ALERT_DEVICE_LOCK_USERS_DEFAULT,
    ALERT_NEW_DEVICE_DAILY_DEFAULT,
    RULE_DEL_COMPANY,
    RULE_DEL_MEMBER,
    RULE_DEVICE_LOCK,
    RULE_KEYS,
    RULE_NEW_DEVICE,
)

router = APIRouter(prefix="/api/v1/wecom/oper-log", tags=["oper-log"])

# 全公司口径哨兵（与 app.sync.member_oper_log.ALERT_RULE_SENTINEL_USER 一致）
SENTINEL_COMPANY = "__company__"

# HO 归属哨兵（2026-12-04）：store_dept_id=0 表示「未匹配到门店」的成员（HO=Head Office）。
# 真实门店为本地部门 id（>0）；门店下拉由 /store-options 返回 HO 选项。
STORE_HO_DEPT_ID = 0
STORE_HO_NAME = "HO"


def _store_filter_userids(
    db: Session, scope: VisibleScope, store_dept_id: Optional[int]
) -> Optional[set]:
    """门店筛选 → 成员 userid 集合（与 stats 门店下钻同口径）。

    返回 None=不限门店；set()=无匹配成员（调用方直接空响应/恒空条件）。
    - store_dept_id=0 → HO：未匹配任何门店（部门树上溯 is_store=1 无命中）的成员
    - store_dept_id>0 → 该门店成员；域外门店（_group_store_guard 哨兵 -1）→ set()
    - 行级可见域不在此收敛：调用方原有 scope 过滤继续生效（二者取交集）
    helpers 延迟导入防 routers 循环依赖（同 /detail 既有模式）。
    """
    if store_dept_id is None:
        return None
    from app.routers.stats import _group_store_guard, _member_store_ids_cached

    m2stores = _member_store_ids_cached(db)
    if store_dept_id == STORE_HO_DEPT_ID:
        matched_ids = {mid for mid, sids in m2stores.items() if sids}
        all_ids = set(db.execute(select(WeComMember.id)).scalars())
        target_ids = all_ids - matched_ids
    else:
        effective = _group_store_guard(db, scope, store_dept_id)
        if effective == -1:
            return set()
        target_ids = {mid for mid, sids in m2stores.items() if effective in sids}
    if not target_ids:
        return set()
    return set(
        db.execute(
            select(WeComMember.wecom_userid).where(WeComMember.id.in_(target_ids))
        ).scalars()
    )


def _page_store_names(db: Session, userids) -> dict:
    """当页 userid → 门店名展示（多门店「、」连接；未匹配门店 → HO）。

    供 /alerts、/detail 响应补充 store_name 列；哨兵 __company__ 由调用方处理
    （全公司口径，不 JOIN 门店）。有门店但名称缺失（门店部门被删等）→ ""，不误标 HO。
    """
    from app.routers.stats import _member_store_ids_cached, _store_names

    userids = set(userids or [])
    if not userids:
        return {}
    m2stores = _member_store_ids_cached(db)
    id2uid = dict(
        db.execute(
            select(WeComMember.id, WeComMember.wecom_userid).where(
                WeComMember.wecom_userid.in_(userids)
            )
        ).all()
    )
    uid2stores = {
        id2uid[mid]: sids for mid, sids in m2stores.items() if mid in id2uid
    }
    name_map = _store_names(
        db, {sid for sids in uid2stores.values() for sid in sids}
    )
    out = {}
    for uid in userids:
        sids = uid2stores.get(uid) or set()
        names = [name_map[sid] for sid in sorted(sids) if sid in name_map]
        if sids and names:
            out[uid] = "、".join(names)
        elif sids:
            out[uid] = ""
        else:
            out[uid] = STORE_HO_NAME
    return out


def _scoped_user_filter(stmt, scope: VisibleScope, user_col):
    """行级过滤：非 ALL 档按可见成员 userid 收敛（与 stats 口径一致的 userid 版）。"""
    if scope.unrestricted:
        return stmt
    return stmt.where(user_col.in_(scope.wecom_userids))


def _range_days(start: date, end: date) -> int:
    return max(1, (end - start).days + 1)


def _prev_window(start: date, end: date):
    """等长环比窗口：(start-Δ, start-1)，闭区间长度与当前窗口一致。"""
    delta = _range_days(start, end)
    return start - timedelta(days=delta), start - timedelta(days=1)


@router.get(
    "/overview",
    summary="操作日志指标卡片（总次数/操作人数/预警数/高风险数/人均 + 等长环比）",
)
def oper_log_overview(
    start: Optional[date] = Query(default=None, description="起始日期（含，默认近 7 天）"),
    end: Optional[date] = Query(default=None, description="截止日期（含，默认昨日）"),
    store_dept_id: Optional[int] = Query(
        default=None,
        ge=0,
        description="门店下钻（本地部门 id；0=HO 未匹配门店成员；缺省=不限）",
    ),
    login: LoginUser = Depends(require_perm(PERM_OPERLOG_READ)),
    db: Session = Depends(get_db),
):
    scope = get_visible_scope(login, db)
    # 门店筛选（含 HO）：聚合与预警共用同一成员集合；set() → in_([]) 恒空
    store_users = _store_filter_userids(db, scope, store_dept_id)
    today = date.today()
    end_d = end or (today - timedelta(days=1))   # T-1 口径：昨日为最新统计日
    start_d = start or (end_d - timedelta(days=6))
    if start_d > end_d:
        start_d = end_d

    def _agg(s: date, e: date):
        stmt = (
            select(
                func.coalesce(func.sum(WeComMemberOperLogDaily.cnt), 0),
                func.count(func.distinct(WeComMemberOperLogDaily.userid)),
            ).where(
                WeComMemberOperLogDaily.oper_date >= s,
                WeComMemberOperLogDaily.oper_date <= e,
            )
        )
        if not scope.unrestricted:
            stmt = stmt.where(WeComMemberOperLogDaily.userid.in_(scope.wecom_userids))
        if store_users is not None:
            stmt = stmt.where(WeComMemberOperLogDaily.userid.in_(store_users))
        row = db.execute(stmt).one()
        return int(row[0] or 0), int(row[1] or 0)

    total, member_cnt = _agg(start_d, end_d)
    p_start, p_end = _prev_window(start_d, end_d)
    prev_total, prev_members = _agg(p_start, p_end)

    # 预警数/高风险数：预警表本身不挂 userid 行级（全司哨兵 + 成员），统一按
    # 可见 userid 过滤后并入哨兵行；明细页口径一致
    alert_stmt = select(
        func.count().label("alert_cnt"),
        func.coalesce(func.sum(
            case((WeComOperLogAlert.level == "high", 1), else_=0)
        ), 0).label("high_cnt"),
    ).where(
        WeComOperLogAlert.oper_date >= start_d, WeComOperLogAlert.oper_date <= end_d
    )
    if not scope.unrestricted:
        users = set(scope.wecom_userids) | {SENTINEL_COMPANY}
        alert_stmt = alert_stmt.where(WeComOperLogAlert.userid.in_(users))
    if store_users is not None:
        # 门店/HO 筛选下「全公司」哨兵不归属任何门店，自然排除
        alert_stmt = alert_stmt.where(WeComOperLogAlert.userid.in_(store_users))
    arow = db.execute(alert_stmt).one()
    alert_cnt = int(arow.alert_cnt or 0)
    high_cnt = int(arow.high_cnt or 0)

    def _mom(cur: int, prev: int):
        if prev <= 0:
            return None
        return round((cur - prev) / prev * 100, 1)

    return {
        "start_date": start_d,
        "end_date": end_d,
        "total_cnt": total,
        "member_cnt": member_cnt,
        "per_user_avg": round(total / member_cnt, 1) if member_cnt else 0,
        "alert_cnt": alert_cnt,
        "high_cnt": high_cnt,
        "mom_total": _mom(total, prev_total),
        "mom_member": _mom(member_cnt, prev_members),
        "prev_window": {"start_date": p_start, "end_date": p_end, "total_cnt": prev_total},
    }


@router.get(
    "/trend",
    summary="操作日志逐日趋势（all_cnt=操作次数 / risk_cnt=预警数 双序列）",
)
def oper_log_trend(
    start: Optional[date] = Query(default=None, description="起始日期（含，默认近 7 天）"),
    end: Optional[date] = Query(default=None, description="截止日期（含，默认昨日）"),
    store_dept_id: Optional[int] = Query(
        default=None,
        ge=0,
        description="门店下钻（本地部门 id；0=HO 未匹配门店成员；缺省=不限）",
    ),
    login: LoginUser = Depends(require_perm(PERM_OPERLOG_READ)),
    db: Session = Depends(get_db),
):
    scope = get_visible_scope(login, db)
    store_users = _store_filter_userids(db, scope, store_dept_id)
    end_d = end or (date.today() - timedelta(days=1))
    start_d = start or (end_d - timedelta(days=6))
    if start_d > end_d:
        start_d = end_d

    cnt_stmt = select(
        WeComMemberOperLogDaily.oper_date,
        func.sum(WeComMemberOperLogDaily.cnt).label("all_cnt"),
        func.count(func.distinct(WeComMemberOperLogDaily.userid)).label("member_cnt"),
    ).where(
        WeComMemberOperLogDaily.oper_date >= start_d,
        WeComMemberOperLogDaily.oper_date <= end_d,
    )
    if not scope.unrestricted:
        cnt_stmt = cnt_stmt.where(WeComMemberOperLogDaily.userid.in_(scope.wecom_userids))
    if store_users is not None:
        cnt_stmt = cnt_stmt.where(WeComMemberOperLogDaily.userid.in_(store_users))
    cnt_rows = db.execute(
        cnt_stmt.group_by(WeComMemberOperLogDaily.oper_date)
    ).all()
    cnt_map = {r.oper_date: (int(r.all_cnt or 0), int(r.member_cnt or 0)) for r in cnt_rows}

    alert_stmt = select(
        WeComOperLogAlert.oper_date,
        func.count().label("risk_cnt"),
    ).where(
        WeComOperLogAlert.oper_date >= start_d, WeComOperLogAlert.oper_date <= end_d
    )
    if not scope.unrestricted:
        alert_stmt = alert_stmt.where(
            WeComOperLogAlert.userid.in_(set(scope.wecom_userids) | {SENTINEL_COMPANY})
        )
    if store_users is not None:
        alert_stmt = alert_stmt.where(WeComOperLogAlert.userid.in_(store_users))
    risk_map = {
        r.oper_date: int(r.risk_cnt or 0)
        for r in db.execute(alert_stmt.group_by(WeComOperLogAlert.oper_date)).all()
    }

    items = []
    cur = start_d
    while cur <= end_d:
        all_cnt, member_cnt = cnt_map.get(cur, (0, 0))
        items.append({
            "oper_date": cur,
            "all_cnt": all_cnt,
            "member_cnt": member_cnt,
            "risk_cnt": risk_map.get(cur, 0),
        })
        cur += timedelta(days=1)
    return {"start_date": start_d, "end_date": end_d, "items": items}


@router.get(
    "/types",
    summary="操作类型分布（GROUP BY oper_type：次数 + 涉及人数；显示企微官方中文名）",
)
def oper_log_types(
    start: Optional[date] = Query(default=None, description="起始日期（含，默认近 7 天）"),
    end: Optional[date] = Query(default=None, description="截止日期（含，默认昨日）"),
    store_dept_id: Optional[int] = Query(
        default=None,
        ge=0,
        description="门店下钻（本地部门 id；0=HO 未匹配门店成员；缺省=不限）",
    ),
    login: LoginUser = Depends(require_perm(PERM_OPERLOG_READ)),
    db: Session = Depends(get_db),
):
    scope = get_visible_scope(login, db)
    store_users = _store_filter_userids(db, scope, store_dept_id)
    end_d = end or (date.today() - timedelta(days=1))
    start_d = start or (end_d - timedelta(days=6))
    if start_d > end_d:
        start_d = end_d
    stmt = select(
        WeComMemberOperLogDaily.oper_type,
        func.sum(WeComMemberOperLogDaily.cnt).label("cnt"),
        func.count(func.distinct(WeComMemberOperLogDaily.userid)).label("user_cnt"),
    ).where(
        WeComMemberOperLogDaily.oper_date >= start_d,
        WeComMemberOperLogDaily.oper_date <= end_d,
    )
    if not scope.unrestricted:
        stmt = stmt.where(WeComMemberOperLogDaily.userid.in_(scope.wecom_userids))
    if store_users is not None:
        stmt = stmt.where(WeComMemberOperLogDaily.userid.in_(store_users))
    rows = db.execute(
        stmt.group_by(WeComMemberOperLogDaily.oper_type)
        .order_by(func.sum(WeComMemberOperLogDaily.cnt).desc())
    ).all()
    total = sum(int(r.cnt or 0) for r in rows)
    return {
        "start_date": start_d,
        "end_date": end_d,
        "total_cnt": total,
        "items": [
            {"oper_type": int(r.oper_type), "cnt": int(r.cnt or 0), "user_cnt": int(r.user_cnt or 0)}
            for r in rows
        ],
    }


@router.get(
    "/alerts",
    summary="预警列表分页（status/level/月份/门店筛选；全司哨兵显示「全公司」）",
)
def oper_log_alerts(
    start: Optional[date] = Query(default=None, description="起始日期（含，默认近 7 天）"),
    end: Optional[date] = Query(default=None, description="截止日期（含，默认昨日）"),
    month: Optional[str] = Query(default=None, pattern="^\\d{4}-\\d{2}$", description="月份筛选（YYYY-MM，覆盖 start/end）"),
    status: Optional[str] = Query(default=None, pattern="^(pending|claimed|done|ignored)?$", description="处理状态（pending/claimed/done/ignored，空=全部；V1.05 四态）"),
    level: Optional[str] = Query(default=None, pattern="^(high|mid)?$", description="预警级别（空串=全部）"),
    store_dept_id: Optional[int] = Query(default=None, ge=0, description="门店下钻（本地部门 id，按成员归属门店过滤；0=HO 未匹配门店；域外返回空数据）"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    login: LoginUser = Depends(require_perm(PERM_OPERLOG_READ)),
    db: Session = Depends(get_db),
):
    scope = get_visible_scope(login, db)
    if month:
        # 月份筛选优先：YYYY-MM → 该月首尾（覆盖 start/end）
        try:
            y, m = int(month[:4]), int(month[5:7])
            start_d = date(y, m, 1)
            end_d = date(y + (m // 12), (m % 12) + 1, 1) - timedelta(days=1)
        except ValueError:
            raise HTTPException(status_code=422, detail="月份格式非法，应为 YYYY-MM")
    else:
        end_d = end or (date.today() - timedelta(days=1))
        start_d = start or (end_d - timedelta(days=6))
        if start_d > end_d:
            start_d = end_d

    conds = [
        WeComOperLogAlert.oper_date >= start_d,
        WeComOperLogAlert.oper_date <= end_d,
    ]
    if status:
        conds.append(WeComOperLogAlert.status == status)
    if level:
        conds.append(WeComOperLogAlert.level == level)
    # 门店下钻（含 HO=0）：与 /detail 同口径 _store_filter_userids；域外门店 →
    # 恒空响应（不报错，设计 §8.4 双保险）；「全公司」哨兵不归属门店自然排除
    store_users = _store_filter_userids(db, scope, store_dept_id)
    if store_users is not None and not store_users:
        return {"total": 0, "page": page, "page_size": page_size, "items": []}
    if store_users is not None:
        conds.append(WeComOperLogAlert.userid.in_(store_users))
    base = select(WeComOperLogAlert).where(*conds)
    if not scope.unrestricted:
        base = base.where(
            WeComOperLogAlert.userid.in_(set(scope.wecom_userids) | {SENTINEL_COMPANY})
        )
    total = db.execute(
        select(func.count()).select_from(base.subquery())
    ).scalar() or 0

    # 姓名解析：成员 JOIN 快照；全司哨兵 → 「全公司」
    rows = db.execute(
        base.order_by(WeComOperLogAlert.oper_date.desc(), WeComOperLogAlert.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ).scalars().all()
    userids = {a.userid for a in rows if a.userid != SENTINEL_COMPANY}
    name_map = {}
    if userids:
        name_map = {
            m.userid: (m.name or "", m.dept_names or "")
            for m in db.execute(
                select(WeComMemberOperLogMember).where(
                    WeComMemberOperLogMember.userid.in_(userids)
                )
            ).scalars().all()
        }
    # 当页门店名（含 HO 归属）：哨兵 → ""
    store_name_map = _page_store_names(db, userids)

    items = []
    for a in rows:
        is_company = a.userid == SENTINEL_COMPANY
        info = name_map.get(a.userid, ("", ""))
        items.append({
            "id": a.id,
            "oper_date": a.oper_date,
            "rule_code": a.rule_code,
            "userid": a.userid,
            "member_name": "全公司" if is_company else (info[0] or ""),
            "dept_names": "" if is_company else info[1],
            "store_name": "" if is_company else store_name_map.get(a.userid, ""),
            "level": a.level,
            "detail": a.detail,
            "status": a.status,
            "handled_by": a.handled_by,
            "handled_at": a.handled_at,
            "handle_note": a.handle_note,
        })
    return {"total": int(total), "page": page, "page_size": page_size, "items": items}


@router.get(
    "/detail",
    summary="操作明细分页（日期/类型/成员/姓名关键字/门店筛选；(oper_time) 索引倒序分页）",
)
def oper_log_detail(
    start: Optional[date] = Query(default=None, description="起始日期（含，默认近 7 天）"),
    end: Optional[date] = Query(default=None, description="截止日期（含，默认昨日）"),
    oper_type: Optional[int] = Query(default=None, ge=0, description="操作类型码"),
    userid: Optional[str] = Query(default=None, max_length=64, description="成员 userid"),
    keyword: Optional[str] = Query(default=None, max_length=64, description="成员姓名关键字（快照 LIKE）"),
    store_dept_id: Optional[int] = Query(
        default=None, ge=0,
        description="门店下钻（本地部门 id，按成员归属门店过滤；0=HO 未匹配门店；域外返回空数据）"
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    login: LoginUser = Depends(require_perm(PERM_OPERLOG_READ)),
    db: Session = Depends(get_db),
):
    scope = get_visible_scope(login, db)
    end_d = end or (date.today() - timedelta(days=1))
    start_d = start or (end_d - timedelta(days=6))
    if start_d > end_d:
        start_d = end_d

    conds = [
        WeComMemberOperLog.oper_date >= start_d,
        WeComMemberOperLog.oper_date <= end_d,
    ]
    if oper_type is not None:
        conds.append(WeComMemberOperLog.oper_type == oper_type)
    if userid:
        conds.append(WeComMemberOperLog.userid == userid)
    if keyword:
        like = f"%{keyword}%"
        conds.append(WeComMemberOperLog.userid.in_(
            select(WeComMemberOperLogMember.userid).where(
                WeComMemberOperLogMember.name.like(like)
            )
        ))
    # 门店下钻（含 HO=0，2026-12-04）：与 /alerts 同口径 _store_filter_userids——
    # 成员归属门店解析（_member_store_ids_cached 部门树上溯 is_store=1，TTL 缓存）；
    # 门店 ∩ 可见域守卫（_group_store_guard）：域外门店 id → 哨兵 -1 → 恒空
    # 响应（不报错，设计 §8.4 双保险）。helpers 延迟导入防 routers 循环依赖。
    store_users = _store_filter_userids(db, scope, store_dept_id)
    if store_users is not None and not store_users:
        return {"total": 0, "page": page, "page_size": page_size, "items": []}
    if store_users is not None:
        conds.append(WeComMemberOperLog.userid.in_(store_users))
    base = select(
        WeComMemberOperLog,
        WeComMemberOperLogMember.name,
        WeComMemberOperLogMember.dept_names,
    ).join(
        WeComMemberOperLogMember,
        WeComMemberOperLogMember.userid == WeComMemberOperLog.userid,
        isouter=True,
    ).where(*conds)
    if not scope.unrestricted:
        base = base.where(WeComMemberOperLog.userid.in_(scope.wecom_userids))

    total = db.execute(
        select(func.count()).select_from(base.order_by(None).subquery())
    ).scalar() or 0
    rows = db.execute(
        base.order_by(WeComMemberOperLog.oper_time.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ).all()

    # 门店分类列（当页 userids 批量解析，共用 _page_store_names）：未匹配门店 → HO；
    # 有门店但名称缺失 → ""；同成员多门店「、」连接
    page_userids = {r[0].userid for r in rows}
    store_names_by_userid = _page_store_names(db, page_userids)

    items = [
        {
            "id": r[0].id,
            "oper_time": r[0].oper_time,
            "oper_date": r[0].oper_date,
            "userid": r[0].userid,
            "member_name": r[1] or "",
            "dept_names": r[2] or "",
            "store_name": store_names_by_userid.get(r[0].userid, ""),
            "oper_type": r[0].oper_type,
            "payload": r[0].payload,
        }
        for r in rows
    ]
    return {"total": int(total), "page": page, "page_size": page_size, "items": items}


@router.get(
    "/store-options",
    summary="操作明细「所属门店」筛选选项（scope 感知；权限=操作日志查看）",
)
def oper_log_store_options(
    login: LoginUser = Depends(require_perm(PERM_OPERLOG_READ)),
    db: Session = Depends(get_db),
):
    """门店下拉数据源（操作日志域专用，不复用 groups/store-options——
    那里守卫按群/统计权限点，操作日志角色未必具备）。scope 感知：
    ALL 档返回全部 is_store=1 门店；其余档仅可见部门内的门店。
    2026-12-04：首项固定返回 HO（dept_id=0）——未匹配任何门店的成员归入 HO，
    与 /overview /trend /types /alerts /detail 的 store_dept_id=0 口径一致。"""
    from app.routers.stats import _visible_store_ids

    scope = get_visible_scope(login, db)
    stmt = select(
        WeComDepartment.id, WeComDepartment.store_name, WeComDepartment.name
    ).where(WeComDepartment.is_store == 1).order_by(
        WeComDepartment.order_no, WeComDepartment.wecom_dept_id
    )
    visible = _visible_store_ids(db, scope)
    items = [{"dept_id": STORE_HO_DEPT_ID, "name": STORE_HO_NAME}]
    for dept_id, store_name, name in db.execute(stmt).all():
        if visible is not None and dept_id not in visible:
            continue
        items.append({"dept_id": int(dept_id), "name": store_name or name})
    return {"items": items}


@router.get(
    "/members",
    summary="成员快照下拉数据源（筛选器；scope 过滤）",
)
def oper_log_members(
    login: LoginUser = Depends(require_perm(PERM_OPERLOG_READ)),
    db: Session = Depends(get_db),
):
    scope = get_visible_scope(login, db)
    stmt = select(
        WeComMemberOperLogMember.userid,
        WeComMemberOperLogMember.name,
        WeComMemberOperLogMember.dept_names,
    ).order_by(WeComMemberOperLogMember.userid.asc())
    if not scope.unrestricted:
        stmt = stmt.where(WeComMemberOperLogMember.userid.in_(scope.wecom_userids))
    rows = db.execute(stmt).all()
    return {
        "items": [
            {"userid": r[0], "name": r[1] or "", "dept_names": r[2] or ""}
            for r in rows
        ]
    }


# ---------------------------------------------------------------------------
# P1 轻量操作预警（2026-11-30）：阈值只读 + 处理状态流转
# 权限分离：查看 PERM_ALERTCENTER_READ / 处理 PERM_ALERTCENTER_MANAGE；
# 评估逻辑不在此处（每日同步内独立 try/except，见 app/sync/member_oper_log.py）。


def _alert_threshold(env_key: str, default: int) -> int:
    """读取阈值 env（与 app.sync.member_oper_log._threshold 同口径，只读展示用）。"""
    raw = os.environ.get(env_key)
    if not raw:
        return default
    try:
        return max(1, int(str(raw).strip()))
    except (TypeError, ValueError):
        return default


@router.get(
    "/alert-rules",
    summary="操作预警规则只读展示（契约 4 条操作域规则当前生效阈值，来自 env）",
)
def oper_log_alert_rules(
    login: LoginUser = Depends(require_perm(PERM_ALERTCENTER_READ)),
):
    """契约第一节 4 条操作域规则（docs/ALERT_BOARD_CONTRACT.md）。

    旧 R2（单成员单日同类型）/ R3（单类型全司单日总量）已按契约**整体取消**，
    不再展示；oper_type=1（添加客户）与低频类型一律不预警。阈值语义一律
    「> 阈值」（即 >= 阈值+1），由 env 覆盖后重启生效。
    """
    rules = [
        {
            "rule_code": RULE_DEL_MEMBER,
            "rule_key": RULE_KEYS[RULE_DEL_MEMBER],
            "name": "员工主动删除客户 · 单员工",
            "dimension": "member",
            "level": "high",
            "compare": ">",
            "threshold": _alert_threshold(
                "SCRM_OPERLOG_ALERT_DEL_MEMBER_DAILY", ALERT_DEL_MEMBER_DAILY_DEFAULT
            ),
            "env_key": "SCRM_OPERLOG_ALERT_DEL_MEMBER_DAILY",
            "caliber": "操作日志 type=2 数 − 交接数（剔除离职继承/管理员分配）",
            "enabled": True,
        },
        {
            "rule_code": RULE_DEL_COMPANY,
            "rule_key": RULE_KEYS[RULE_DEL_COMPANY],
            "name": "员工主动删除客户 · 全司",
            "dimension": "company",
            "level": "high",
            "compare": ">",
            "threshold": _alert_threshold(
                "SCRM_OPERLOG_ALERT_DEL_COMPANY_DAILY", ALERT_DEL_COMPANY_DAILY_DEFAULT
            ),
            "env_key": "SCRM_OPERLOG_ALERT_DEL_COMPANY_DAILY",
            "caliber": "全司 type=2 汇总 − 交接数（剔除离职继承/管理员分配）",
            "enabled": True,
        },
        {
            "rule_code": RULE_NEW_DEVICE,
            "rule_key": RULE_KEYS[RULE_NEW_DEVICE],
            "name": "新设备登录 · 单员工",
            "dimension": "member",
            "level": "low",
            "compare": ">",
            "threshold": _alert_threshold(
                "SCRM_OPERLOG_ALERT_NEW_DEVICE_DAILY", ALERT_NEW_DEVICE_DAILY_DEFAULT
            ),
            "env_key": "SCRM_OPERLOG_ALERT_NEW_DEVICE_DAILY",
            "caliber": "操作日志 type=4（新设备登录）次数",
            "enabled": True,
        },
        {
            "rule_code": RULE_DEVICE_LOCK,
            "rule_key": RULE_KEYS[RULE_DEVICE_LOCK],
            "name": "锁定设备 · 全司",
            "dimension": "company",
            "level": "low",
            "compare": ">",
            "threshold": _alert_threshold(
                "SCRM_OPERLOG_ALERT_DEVICE_LOCK_USERS", ALERT_DEVICE_LOCK_USERS_DEFAULT
            ),
            "env_key": "SCRM_OPERLOG_ALERT_DEVICE_LOCK_USERS",
            "caliber": "操作日志 type=21 的**去重成员数**（非操作次数）",
            "enabled": True,
        },
    ]
    return {
        "rules": rules,
        "adjust_hint": "阈值经环境变量调整：修改 conf/.env 中对应键后重启服务生效（本页为只读展示）",
    }


@router.patch(
    "/alerts/{alert_id}",
    summary="操作预警处理状态流转（pending↔done；行级按可见范围收敛）",
)
def oper_log_alert_set_status(
    alert_id: int,
    body: schemas.OperLogAlertStatusUpdate,
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
):
    # V1.05 FR-ALERT-001：处置权限 any-of（wecom:alert:handle 或既有 alertcenter:manage）
    if not (login.has_perm(PERM_ALERT_HANDLE) or login.has_perm(PERM_ALERTCENTER_MANAGE)):
        raise HTTPException(status_code=403, detail="无处置权限（需 wecom:alert:handle）")
    if body.status == "ignored" and not (body.note or "").strip():
        raise HTTPException(status_code=400, detail="忽略必须填写原因")
    scope = get_visible_scope(login, db)
    alert = db.get(WeComOperLogAlert, alert_id)
    if alert is None:
        raise HTTPException(status_code=404, detail="预警记录不存在")
    if (
        not scope.unrestricted
        and alert.userid != SENTINEL_COMPANY
        and alert.userid not in scope.wecom_userids
    ):
        # 统一按「不存在」返回 404（与 moments / customers / exports / contactway
        # 的防探测口径一致）：403 会泄露「该 alert_id 存在」，低权限账号可用
        # 403/404 差异枚举预警记录（QA 报告 P2-2）。
        raise HTTPException(status_code=404, detail="预警记录不存在")
    if alert.status == body.status:
        return {"id": alert.id, "status": alert.status, "changed": False}
    alert.status = body.status
    if body.status == "pending":
        # 重置待处置：清处置留痕（同 app/alert_disposition.reset_pending 口径）
        alert.handled_by = None
        alert.handled_at = None
        alert.handle_note = None
    else:
        alert.handled_by = login.username
        alert.handled_at = datetime.now()
        alert.handle_note = (body.note or "").strip() or None
    db.commit()
    return {"id": alert.id, "status": alert.status, "changed": True}
