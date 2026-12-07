# -*- coding: utf-8 -*-
"""统计查询 API 路由（前缀 /api/v1/wecom/stats，W8 + W11 客户群统计）。

| 接口 | 方法 | 说明 |
|---|---|---|
| /overview | GET | 指标卡片（客户总数/今日新增/今日流失/累计流失 + 近 N 日趋势序列） |
| /trend | GET | 近 N 天（≤180）每日新增 vs 删除/拉黑序列 + 环比；门店/成员下钻 |
| /store-loss | GET | 门店流失看板（当日新增/当日流失/累计流失/环比；仅可见门店） |
| /member-rank | GET | 成员排行（新增/流失/回复率排序，分页 + 日期范围） |
| /loss-detail | GET | 客户流失明细分页（快照解除口径，行级裁剪） |
| /group-overview | GET | 客户群指标卡片（群总数/新增群/新增群人数/消息数/活跃群 + 环比；W11/92133） |
| /group-trend | GET | 客户群近 N 天日趋势 + 门店维度区间合计序列（T-1 口径，≤180 天） |
| /group-owner-rank | GET | 群主排行（新增群/群总数/群人数/消息数排序，分页 + 日期范围） |

权限（PRD §2.2 统计看板）：wecom:stat:read 五角色（wecom_member ❌）。
行级数据权限（PRD §2.3）：统计行 ⟺ 统计成员 ∈ 可见成员集合——
- admin（ALL）全量；ops_manager（SUB）下属；store_leader（DEPT）本门店；
  ops_specialist/viewer（SELF）本人
- 注入方式：wecom_stat_daily.member_userid ∈ scope.wecom_userids（字面量 IN，
  与 W4 半连接口径一致）；门店下钻与可见部门集合取交集
- 客户总数（overview）：沿用 W4 口径——被可见成员跟进的有效客户数

数据来源（口径固化，PRD S-01/S-03）：
- 客户总数：wecom_customer 计数（本地镜像）
- 新增/流失：wecom_stat_daily（每日同步自 get_user_behavior_data，
  本地持久化不受企微 180 天限制；累计流失=全期 negative_feedback 求和）
- 今日新增（overview.today_new_local）：本地实时口径——跟进关系 add_time 落在今日
  （batch/get_by_user 的 follow_info.create_time，客户增量每 4 小时刷新）；
  企业微信 92132 只能查到前一天，日内「今日新增」卡片展示该值，流失仍等官方
- 流失明细：wecom_customer_follow 快照解除行（status=0）——企微批量统计不返回
  逐人明细，本地以「跟进关系消失」为流失证据（发现时间=解除行最近同步时间近似）
"""
import logging
import os
import threading
import time as _time
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional, Set, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app import schemas
from app.calibers import ADD_WAY_ACTIVE, ADD_WAY_TRANSFER
from app.data_scope import VisibleScope, apply_follow_member_scope, get_visible_scope
from app.db import get_db
from app.loss_classify import loss_type_name
from app.models import (
    WeComCustomer,
    WeComCustomerFollow,
    WeComDepartment,
    WeComFollowLossEvent,
    WeComGroupStatDaily,
    WeComMember,
    WeComMomentAlert,
    WeComMomentStoreDaily,
    WeComStatDaily,
    WeComSyncTask,
)
from app.rbac import PERM_STAT_READ, LoginUser, require_perm
from app.routers.groups import _member_store_depts

logger = logging.getLogger("wecom.stats")

router = APIRouter(prefix="/api/v1/wecom/stats", tags=["数据统计"])

# 客户增量同步的 task_type（与 runner/wecom_sync 路由字面量一致）
TASK_TYPE_CUSTOMER_DELTA = "customer_delta"

# 「新增客户」口径白名单（2026-12-04 修正）：企微 92132 的 new_contact_cnt 会
# 把在职/离职继承、管理员分配（add_way=201 内部共享 / 202 分配）计入新增，官方
# 不可剔除。本地 wecom_customer_follow.add_way 才是可靠依据——只认「主动添加」
# 来源（1~16）。常量 ADD_WAY_ACTIVE / ADD_WAY_TRANSFER 已收口到 app/calibers.py
# （stats 与 alerts 共用，防漂移）；流失不受影响，仍走官方 negative_feedback_cnt。

# ---------------------------------------------------------------------------
# 进程内 TTL 缓存（性能优化 2026-11-27）
# ---------------------------------------------------------------------------
# 缓存对象：随同步任务才变化的「慢聚合」——客户/跟进去重计数、全量成员→门店映射。
# - key 含 db.bind（engine 对象）：多库场景（测试逐用例独立 engine）互不串用
# - 失效：TTL 到期 / data_scope.invalidate_scope_cache()（各同步任务完成后统一调用）
# - TTL=0（env SCRM_STATS_CACHE_TTL_SECONDS=0，测试环境注入）→ 完全禁用，行为同直查
STATS_CACHE_TTL_SECONDS = int(os.getenv("SCRM_STATS_CACHE_TTL_SECONDS", "60") or 0)
_STATS_CACHE: dict = {}
_STATS_CACHE_LOCK = threading.Lock()


def _cached_value(cache_key: tuple, producer):
    """TTL 缓存读取：命中返回缓存值，未命中执行 producer 并回填（线程安全）。"""
    now = _time.monotonic()
    if STATS_CACHE_TTL_SECONDS > 0:
        with _STATS_CACHE_LOCK:
            hit = _STATS_CACHE.get(cache_key)
            if hit is not None and hit[0] > now:
                return hit[1]
    value = producer()
    if STATS_CACHE_TTL_SECONDS > 0:
        with _STATS_CACHE_LOCK:
            _STATS_CACHE[cache_key] = (now + STATS_CACHE_TTL_SECONDS, value)
    return value


def clear_stats_caches() -> None:
    """清空统计慢聚合缓存（同步任务完成后经 data_scope.invalidate_scope_cache 调用）。"""
    with _STATS_CACHE_LOCK:
        _STATS_CACHE.clear()


def _cache_get(cache_key: tuple):
    """TTL 缓存只读探测（供大端点「开头查缓存 / 末尾回填」模式使用，
    避免把整段主体缩进进 producer 闭包）。缓存值恒为 Response 对象、永不为 None。"""
    if STATS_CACHE_TTL_SECONDS <= 0:
        return None
    now = _time.monotonic()
    with _STATS_CACHE_LOCK:
        hit = _STATS_CACHE.get(cache_key)
    if hit is not None and hit[0] > now:
        return hit[1]
    return None


def _cache_put(cache_key: tuple, value) -> None:
    """TTL 缓存回填（失效机制同 _cached_value：TTL 到期 / 同步任务完成 clear_stats_caches）。"""
    if STATS_CACHE_TTL_SECONDS <= 0:
        return
    with _STATS_CACHE_LOCK:
        _STATS_CACHE[cache_key] = (_time.monotonic() + STATS_CACHE_TTL_SECONDS, value)


def _scope_cache_tail(scope: VisibleScope) -> tuple:
    """缓存 key 的可见域尾段：行级/部门域三元组（None=ALL 档，frozenset 可哈希）。
    与 overview-totals key（scope.member_ids, scope.wecom_userids）同一隔离思路，
    额外带上 dept_ids 覆盖门店域裁剪。"""
    return (scope.dept_ids, scope.member_ids, scope.wecom_userids)


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _scoped_stat_stmt(scope: VisibleScope):
    """统计表基础查询 + 行级（统计成员 ∈ 可见成员的企微 userid 集合）。"""
    stmt = select(WeComStatDaily)
    if scope.wecom_userids is not None:
        stmt = stmt.where(WeComStatDaily.member_userid.in_(scope.wecom_userids or set()))
    return stmt


def _apply_drilldown(stmt, store_dept_id: Optional[int], member_userid: Optional[str]):
    """门店/成员下钻过滤（与行级取交集）。"""
    if store_dept_id is not None:
        stmt = stmt.where(WeComStatDaily.store_dept_id == store_dept_id)
    if member_userid:
        stmt = stmt.where(WeComStatDaily.member_userid == member_userid)
    return stmt


def _visible_store_ids(db: Session, scope: VisibleScope) -> Optional[frozenset]:
    """可见门店（本地部门 id）集合：可见部门 ∩ is_store=1；None=不限（ALL）。"""
    if scope.dept_ids is None:
        return None
    rows = db.execute(
        select(WeComDepartment.id).where(
            WeComDepartment.id.in_(scope.dept_ids or set()),
            WeComDepartment.is_store == 1,
        )
    ).scalars()
    return frozenset(rows)


def _store_names(db: Session, dept_ids) -> Dict[int, str]:
    """门店部门 id → 门店名映射（store_name 优先，回退部门名）。"""
    ids = [d for d in (dept_ids or []) if d is not None]
    if not ids:
        return {}
    rows = db.execute(
        select(
            WeComDepartment.id, WeComDepartment.name, WeComDepartment.store_name
        ).where(WeComDepartment.id.in_(ids))
    ).all()
    return {rid: (store_name or name or "") for rid, name, store_name in rows}


def _mom(today: int, yesterday: int) -> Optional[float]:
    """环比（%）：昨日 0 且今日 >0 → None（无穷环比无意义，前端展示「新增」）。"""
    if yesterday == 0:
        return None if today > 0 else 0.0
    return round((today - yesterday) / yesterday * 100, 1)


def _today_data_ready(db: Session, today: date) -> bool:
    """今日成员统计数据是否已出（overview / store-loss 共用同一判定）。

    企业微信行为统计（92132）只能查到前一天的数据：日内拉到的今日行全为 0，
    次日 05:00 定时任务才把昨日真实值入库、今日仍是全 0 行。按全企业（不套
    可见域）判断今日是否已有任意非零值——避免某个可见域恰好为 0 被误判成未出数。
    """
    today_any = db.execute(
        select(
            func.coalesce(func.sum(WeComStatDaily.new_contact_cnt), 0)
            + func.coalesce(func.sum(WeComStatDaily.negative_feedback_cnt), 0)
        ).where(WeComStatDaily.stat_date == today)
    ).scalar() or 0
    return bool(int(today_any) > 0)


def _today_new_local(
    db: Session, scope: VisibleScope, today: date
) -> Tuple[int, Optional[datetime]]:
    """今日新增（本地实时口径）+ 对应最近一次成功客户增量的结束时间。

    企业微信行为统计（92132）只能查到前一天，「今日新增」日内没有官方值。
    本地跟进关系表的 add_time 来自 batch/get_by_user 的 follow_info.create_time，
    由客户增量（每 30 分钟）持续刷新；按该口径统计的日新增与官方数几乎一致
    （11-23：581 / 587；11-24：661 / 664；11-25：553 / 553）。

    口径：add_time 落在 [今日 0 点, 明日 0 点) 且 add_way ∈ 1..16（主动添加）的
    跟进关系行数（客户 × 跟进成员，不去重，同 92132 new_contact_cnt 的关系链口径）。
    排除 add_way=201/202（继承/分配）等流转来源——它们是老客户换归属、非真实新增。
    不按 status 过滤——今日添加后今日即解除的关系，官方口径同样计入新增。
    行级可见域同 follow_total。

    流失不走本地口径：batch/get_by_user 只返回仍有效的关系，没有删除时间，
    本地只能按「增量发现关系消失」近似，与官方数是否同口径未经对账。
    """
    day_start = datetime.combine(today, time.min)
    day_end = day_start + timedelta(days=1)
    cnt = db.execute(
        apply_follow_member_scope(
            select(func.count()).select_from(WeComCustomerFollow).where(
                WeComCustomerFollow.add_time >= day_start,
                WeComCustomerFollow.add_time < day_end,
                WeComCustomerFollow.add_way.in_(ADD_WAY_ACTIVE),
            ),
            scope,
            WeComCustomerFollow.member_id,
        )
    ).scalar() or 0
    sync_time: Optional[datetime] = db.execute(
        select(WeComSyncTask.end_time)
        .where(
            WeComSyncTask.task_type == TASK_TYPE_CUSTOMER_DELTA,
            WeComSyncTask.status.in_(("success", "partial")),
            WeComSyncTask.end_time.isnot(None),
        )
        .order_by(WeComSyncTask.id.desc())
    ).scalar()
    return int(cnt), sync_time


def _new_contact_daily_local(
    db: Session, scope: VisibleScope, start: date, end: date
) -> Dict[date, int]:
    """「真实新增」按日聚合 {date: count}（本地 follow 表口径，排除继承/分配）。

    官方 92132 new_contact_cnt 混入 add_way=201/202（继承/分配）——企微把「员工
    变更归属」也计为新增且不可剔除。此处改用本地 wecom_customer_follow：add_time
    落在 [start, end] 且 add_way ∈ 1..16（主动添加）的关系行数，行级可见域同
    follow_total。流失不在此处理，仍读官方表。
    """
    day_start = datetime.combine(start, time.min)
    day_end = datetime.combine(end, time.min) + timedelta(days=1)
    rows = db.execute(
        apply_follow_member_scope(
            select(
                func.date(WeComCustomerFollow.add_time).label("d"),
                func.count(),
            ).where(
                WeComCustomerFollow.add_time >= day_start,
                WeComCustomerFollow.add_time < day_end,
                WeComCustomerFollow.add_way.in_(ADD_WAY_ACTIVE),
            ).group_by(func.date(WeComCustomerFollow.add_time)),
            scope,
            WeComCustomerFollow.member_id,
        )
    ).all()
    return {r[0]: int(r[1] or 0) for r in rows if r[0] is not None}


def _new_contact_store_range_local(
    db: Session, scope: VisibleScope, start: date, end: date,
    store_dept_id: Optional[int] = None,
) -> Dict[int, int]:
    """「真实新增」按门店区间聚合 {store_dept_id: count}（本地 follow 表口径）。

    门店归属沿用 _member_store_ids_cached（成员 → 归属门店上溯 is_store=1）；
    未归属门店（HO）成员的新增不计入任一门店（门店看板只按 store_dept_id 维度，
    与官方表门店列行为一致）。store_dept_id 下钻收敛到该店成员。
    """
    day_start = datetime.combine(start, time.min)
    day_end = datetime.combine(end, time.min) + timedelta(days=1)
    stmt = select(
        WeComCustomerFollow.member_id,
        func.count(),
    ).where(
        WeComCustomerFollow.add_time >= day_start,
        WeComCustomerFollow.add_time < day_end,
        WeComCustomerFollow.add_way.in_(ADD_WAY_ACTIVE),
        WeComCustomerFollow.member_id.isnot(None),
    )
    if store_dept_id is not None:
        if store_dept_id == -1:  # 越权哨兵：恒空
            return {}
        m2s = _member_store_ids_cached(db)
        mids = [mid for mid, ss in m2s.items() if store_dept_id in ss]
        stmt = stmt.where(WeComCustomerFollow.member_id.in_(mids or {-1}))
    rows = db.execute(
        apply_follow_member_scope(
            stmt.group_by(WeComCustomerFollow.member_id),
            scope, WeComCustomerFollow.member_id,
        )
    ).all()
    m2stores = _member_store_ids_cached(db)
    out: Dict[int, int] = {}
    for mid, cnt in rows:
        for sid in m2stores.get(mid, ()):
            out[sid] = out.get(sid, 0) + int(cnt or 0)
    return out


def _new_contact_store_local(
    db: Session, scope: VisibleScope, day: date,
    store_dept_id: Optional[int] = None,
) -> Dict[int, int]:
    """「真实新增」按门店单日聚合（区间 helper 的 start==end 快捷方式）。"""
    return _new_contact_store_range_local(db, scope, day, day, store_dept_id)


def _new_contact_store_daily_local(
    db: Session, scope: VisibleScope, start: date, end: date,
    store_dept_id: Optional[int] = None,
) -> Dict[Tuple[Optional[int], date], int]:
    """「真实新增」按 (门店, 日) 聚合 {(store_dept_id, date): count}（本地 follow 表）。

    门店归属沿用 _member_store_ids_cached；未归属门店（HO）成员不计入任一门店。
    """
    day_start = datetime.combine(start, time.min)
    day_end = datetime.combine(end, time.min) + timedelta(days=1)
    stmt = select(
        WeComCustomerFollow.member_id,
        func.date(WeComCustomerFollow.add_time).label("d"),
        func.count(),
    ).where(
        WeComCustomerFollow.add_time >= day_start,
        WeComCustomerFollow.add_time < day_end,
        WeComCustomerFollow.add_way.in_(ADD_WAY_ACTIVE),
        WeComCustomerFollow.member_id.isnot(None),
    )
    if store_dept_id is not None:
        if store_dept_id == -1:
            return {}
        m2s = _member_store_ids_cached(db)
        mids = [mid for mid, ss in m2s.items() if store_dept_id in ss]
        stmt = stmt.where(WeComCustomerFollow.member_id.in_(mids or {-1}))
    rows = db.execute(
        apply_follow_member_scope(
            stmt.group_by(WeComCustomerFollow.member_id, "d"),
            scope, WeComCustomerFollow.member_id,
        )
    ).all()
    m2stores = _member_store_ids_cached(db)
    out: Dict[Tuple[Optional[int], date], int] = {}
    for mid, d, cnt in rows:
        if d is None:
            continue
        for sid in m2stores.get(mid, ()):
            key = (sid, d)
            out[key] = out.get(key, 0) + int(cnt or 0)
    return out


def _daily_series(
    db: Session, scope: VisibleScope,
    start: date, end: date,
    store_dept_id: Optional[int] = None,
    member_userid: Optional[str] = None,
) -> Dict[date, Dict[str, int]]:
    """按日聚合序列 {date: {"new": n, "negative": m}}（行级 + 下钻过滤）。

    - new：本地真实新增口径（wecom_customer_follow，add_way∈1..16 排除继承/分配）
    - negative：官方 92132 negative_feedback_cnt（流失口径不变）
    """
    # 官方流失 + 今日数据出数判定仍读 wecom_stat_daily
    neg_stmt = _apply_drilldown(
        _scoped_stat_stmt(scope), store_dept_id, member_userid
    ).where(
        WeComStatDaily.stat_date >= start, WeComStatDaily.stat_date <= end
    )
    neg_rows = db.execute(
        select(
            WeComStatDaily.stat_date,
            func.sum(WeComStatDaily.negative_feedback_cnt),
        ).where(neg_stmt.whereclause).group_by(WeComStatDaily.stat_date)
    ).all()
    negative_map = {d: int(neg or 0) for d, neg in neg_rows}

    # 本地真实新增：门店下钻需把 member_id 收敛到该店成员；成员下钻直取该成员
    new_stmt = select(
        func.date(WeComCustomerFollow.add_time).label("d"),
        func.count(),
    ).where(
        WeComCustomerFollow.add_time >= datetime.combine(start, time.min),
        WeComCustomerFollow.add_time < datetime.combine(end, time.min) + timedelta(days=1),
        WeComCustomerFollow.add_way.in_(ADD_WAY_ACTIVE),
    )
    if member_userid:
        new_stmt = new_stmt.where(WeComCustomerFollow.wecom_userid == member_userid)
    if store_dept_id is not None:
        m2stores = _member_store_ids_cached(db)
        sids = [
            mid for mid, store_ids in m2stores.items() if store_dept_id in store_ids
        ]
        new_stmt = new_stmt.where(WeComCustomerFollow.member_id.in_(sids or {-1}))
    new_stmt = apply_follow_member_scope(new_stmt, scope, WeComCustomerFollow.member_id)
    new_rows = db.execute(new_stmt.group_by(func.date(WeComCustomerFollow.add_time))).all()
    new_map = {r[0]: int(r[1] or 0) for r in new_rows if r[0] is not None}

    dates = set(negative_map) | set(new_map)
    return {
        d: {"new": new_map.get(d, 0), "negative": negative_map.get(d, 0)}
        for d in dates
    }


def _date_range(days: int) -> Tuple[date, date]:
    """近 N 日窗口 [start, today]（含今日）。"""
    end = date.today()
    start = end - timedelta(days=days - 1)
    return start, end


# ---------------------------------------------------------------------------
# GET /overview 指标卡片
# ---------------------------------------------------------------------------
@router.get(
    "/overview",
    response_model=schemas.StatOverviewResponse,
    summary="运营统计指标卡片（客户数去重/跟进关系数/今日新增/今日流失/累计流失 + 趋势序列）",
)
def stat_overview(
    days: int = Query(default=30, ge=1, le=schemas.TREND_DAYS_LIMIT, description="趋势序列天数（≤180）"),
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.StatOverviewResponse:
    scope = get_visible_scope(login, db)
    today = date.today()
    yesterday = today - timedelta(days=1)

    # 客户总数/跟进关系数：W4 口径（apply_follow_member_scope 半连接），同库同可见域的
    # 「缓慢变化量」→ TTL 缓存（性能优化 2026-11-27：customer_total 对 60 万+ 关系行
    # DISTINCT 是 overview 最重的一条，缓存随 invalidate_scope_cache/TTL 双重失效）
    def _load_overview_totals() -> Tuple[int, int]:
        follow_stmt = apply_follow_member_scope(
            select(WeComCustomerFollow.customer_id).where(
                WeComCustomerFollow.status == 1
            ).distinct(), scope, WeComCustomerFollow.member_id
        )
        _customer_total = db.execute(
            select(func.count()).select_from(follow_stmt.subquery())
        ).scalar() or 0
        # 跟进关系数：与 customer_total 同一可见域，但不按客户去重——数的是有效跟进
        # 关系行（客户 × 跟进成员）。同一客户被多个成员添加计多条，与企业微信「客户
        # 联系」统计按关系链计算的口径一致；status=0（已解除）的快照行不计。
        _follow_total = db.execute(
            apply_follow_member_scope(
                select(func.count()).select_from(WeComCustomerFollow).where(
                    WeComCustomerFollow.status == 1
                ), scope, WeComCustomerFollow.member_id
            )
        ).scalar() or 0
        return int(_customer_total), int(_follow_total)

    customer_total, follow_total = _cached_value(
        ("overview-totals", db.bind, scope.member_ids, scope.wecom_userids),
        _load_overview_totals,
    )

    # 今日/昨日/累计流失：合并为一条条件聚合（原 3 条独立 SUM 扫描 → 1 条，
    # 语义不变：total_loss 仍为全期求和、不设日期边界）。
    # 「新增」不再读官方 new_contact_cnt（混入继承/分配）——today_new/yesterday_new
    # 改由本地 wecom_customer_follow 按 add_way∈1..16 实时聚合（见 _new_contact_*）。
    agg_row = db.execute(
        _scoped_stat_stmt(scope).with_only_columns(
            func.coalesce(func.sum(case(
                (WeComStatDaily.stat_date == today,
                 WeComStatDaily.negative_feedback_cnt), else_=0)), 0),
            func.coalesce(func.sum(case(
                (WeComStatDaily.stat_date == yesterday,
                 WeComStatDaily.negative_feedback_cnt), else_=0)), 0),
            func.coalesce(func.sum(WeComStatDaily.negative_feedback_cnt), 0),
        )
    ).one()
    today_loss = int(agg_row[0] or 0)
    yesterday_loss = int(agg_row[1] or 0)
    total_loss = int(agg_row[2] or 0)
    # 真实新增（本地口径，排除继承/分配）
    new_map = _new_contact_daily_local(db, scope, yesterday, today)
    today_new = new_map.get(today, 0)
    yesterday_new = new_map.get(yesterday, 0)

    start, _ = _date_range(days)
    series = _daily_series(db, scope, start, today)
    trend_dates, trend_new, trend_loss = [], [], []
    cur = start
    while cur <= today:
        trend_dates.append(cur)
        point = series.get(cur, {"new": 0, "negative": 0})
        trend_new.append(point["new"])
        trend_loss.append(point["negative"])
        cur += timedelta(days=1)

    # 今日数据是否已出：企业微信行为统计次日才出数，日内拉到的今日行全为 0
    # （全企业口径判定，见 _today_data_ready）
    today_data_ready = _today_data_ready(db, today)
    # 昨日 / 前日：今日未出数时作为可比口径（series 已含可见域内逐日聚合）
    prev_day = yesterday - timedelta(days=1)
    prev_point = series.get(prev_day, {"new": 0, "negative": 0})

    # 今日新增（本地实时口径，见 _today_new_local）：官方未出数时 today_new 恒为 0，
    # 前端优先展示该值；环比 = 本地今日（进行中）vs 官方昨日（全天）
    today_new_local, today_new_sync_time = _today_new_local(db, scope, today)

    return schemas.StatOverviewResponse(
        stat_date=today,
        customer_total=int(customer_total),
        follow_total=int(follow_total),
        today_new=today_new,
        today_loss=today_loss,
        total_loss=int(total_loss),
        today_data_ready=today_data_ready,
        today_new_local=today_new_local,
        today_new_sync_time=today_new_sync_time,
        mom_new_local=_mom(today_new_local, yesterday_new),
        yesterday_new=yesterday_new,
        yesterday_loss=yesterday_loss,
        mom_new_prev=_mom(yesterday_new, prev_point["new"]),
        mom_loss_prev=_mom(yesterday_loss, prev_point["negative"]),
        trend_new=trend_new,
        trend_loss=trend_loss,
        trend_dates=trend_dates,
        mom_new=_mom(today_new, yesterday_new),
        mom_loss=_mom(today_loss, yesterday_loss),
    )


# ---------------------------------------------------------------------------
# GET /trend 趋势（含环比 + 下钻）
# ---------------------------------------------------------------------------
@router.get(
    "/trend",
    response_model=schemas.StatTrendResponse,
    summary="近 N 天每日新增 vs 删除/拉黑序列（含环比；门店/成员下钻）",
)
def stat_trend(
    days: int = Query(default=30, ge=1, le=schemas.TREND_DAYS_LIMIT),
    store_dept_id: Optional[int] = Query(default=None, description="门店下钻（本地部门 id）"),
    member_userid: Optional[str] = Query(default=None, max_length=64, description="成员下钻"),
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.StatTrendResponse:
    scope = get_visible_scope(login, db)
    # 门店下钻 ∩ 可见门店；成员下钻 ∩ 可见成员（域外 → 空结果，防越权探测口径）
    requested_store, requested_member = store_dept_id, member_userid
    if store_dept_id is not None:
        visible_stores = _visible_store_ids(db, scope)
        if visible_stores is not None and store_dept_id not in visible_stores:
            store_dept_id = -1  # 哨兵：域外门店，查询恒空
    if member_userid and scope.wecom_userids is not None:
        if member_userid not in (scope.wecom_userids or set()):
            member_userid = "__NONE__"  # 哨兵：域外成员

    start, end = _date_range(days)
    series = _daily_series(db, scope, start, end, store_dept_id, member_userid)
    points = []
    prev_new, prev_loss = 0, 0
    cur = start
    while cur <= end:
        point = series.get(cur, {"new": 0, "negative": 0})
        points.append(
            schemas.TrendPoint(
                stat_date=cur,
                new_contact_cnt=point["new"],
                negative_feedback_cnt=point["negative"],
                mom_new=_mom(point["new"], prev_new),
                mom_loss=_mom(point["negative"], prev_loss),
            )
        )
        prev_new, prev_loss = point["new"], point["negative"]
        cur += timedelta(days=1)
    return schemas.StatTrendResponse(
        days=days, start_date=start, end_date=end, points=points,
        store_dept_id=requested_store, member_userid=requested_member,
    )


# ---------------------------------------------------------------------------
# GET /store-loss 门店流失看板
# ---------------------------------------------------------------------------
@router.get(
    "/store-loss",
    response_model=schemas.StoreLossResponse,
    summary="门店流失看板（成员→部门→门店聚合；仅可见门店）",
)
def stat_store_loss(
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.StoreLossResponse:
    scope = get_visible_scope(login, db)
    cache_key = ("store-loss", db.bind, *_scope_cache_tail(scope))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    today = date.today()
    yesterday = today - timedelta(days=1)
    visible_stores = _visible_store_ids(db, scope)

    def _store_group_stmt(stat_date: Optional[date], metric_cols):
        stmt = _scoped_stat_stmt(scope).where(WeComStatDaily.store_dept_id.isnot(None))
        if visible_stores is not None:
            stmt = stmt.where(WeComStatDaily.store_dept_id.in_(visible_stores or {-1}))
        if stat_date is not None:
            stmt = stmt.where(WeComStatDaily.stat_date == stat_date)
        else:
            # W40：全期累计无日期边界，优化器倾向全表扫（实测 1.14s）；hint 走
            # 0020 覆盖索引 covering 扫描（实测 0.35s）。单日分支不加（等值另有最优索引）。
            stmt = stmt.with_hint(WeComStatDaily, "FORCE INDEX (idx_sd_cover)")
        stmt = stmt.group_by(WeComStatDaily.store_dept_id)
        return stmt.with_only_columns(WeComStatDaily.store_dept_id, *metric_cols)

    # 全期累计（行级+门店域注入）——官方表只取流失；新增改走本地真实口径
    # （_new_contact_store_local），官方 new_contact_cnt 混入继承/分配不可剔除
    total_rows = db.execute(
        _store_group_stmt(None, [func.sum(WeComStatDaily.negative_feedback_cnt)])
    ).all()
    # 当日
    today_rows = db.execute(
        _store_group_stmt(today, [func.sum(WeComStatDaily.negative_feedback_cnt)])
    ).all()
    # 昨日 / 前日（环比基数；企业微信行为统计次日才出数 → 页面以「昨日 vs 前日」
    # 作为当日可比口径，今日列在数据未出时显示待更新）
    yesterday_rows = db.execute(
        _store_group_stmt(yesterday, [func.sum(WeComStatDaily.negative_feedback_cnt)])
    ).all()
    prev_day = yesterday - timedelta(days=1)
    prev_rows = db.execute(
        _store_group_stmt(prev_day, [func.sum(WeComStatDaily.negative_feedback_cnt)])
    ).all()
    # 今日数据是否已出（判定口径见 _today_data_ready）
    today_data_ready = _today_data_ready(db, today)

    dept_ids = [r[0] for r in total_rows]
    name_map = _store_names(db, dept_ids)
    total_loss_map = {r[0]: int(r[1] or 0) for r in total_rows}
    today_loss_map = {r[0]: int(r[1] or 0) for r in today_rows}
    yesterday_loss_map = {r[0]: int(r[1] or 0) for r in yesterday_rows}
    prev_loss_map = {r[0]: int(r[1] or 0) for r in prev_rows}
    # 真实新增（本地 follow 表，add_way∈1..16）：今日/昨日/前日三次聚合，
    # 走 idx_cf_add_time 覆盖扫描（实测毫秒级）；未归属门店的成员不计入任一门店
    today_new_map = _new_contact_store_local(db, scope, today)
    yesterday_new_map = _new_contact_store_local(db, scope, yesterday)
    prev_new_map = _new_contact_store_local(db, scope, prev_day)

    items = [
        schemas.StoreLossItem(
            store_dept_id=dept_id,
            store_name=name_map.get(dept_id, ""),
            today_new=today_new_map.get(dept_id, 0),
            today_loss=today_loss_map.get(dept_id, 0),
            total_loss=total_loss_map.get(dept_id, 0),
            mom_loss=_mom(
                today_loss_map.get(dept_id, 0), yesterday_loss_map.get(dept_id, 0)
            ),
            yesterday_new=yesterday_new_map.get(dept_id, 0),
            yesterday_loss=yesterday_loss_map.get(dept_id, 0),
            prev_new=prev_new_map.get(dept_id, 0),
            prev_loss=prev_loss_map.get(dept_id, 0),
            mom_loss_prev=_mom(
                yesterday_loss_map.get(dept_id, 0), prev_loss_map.get(dept_id, 0)
            ),
            mom_new=_mom(
                today_new_map.get(dept_id, 0), yesterday_new_map.get(dept_id, 0)
            ),
            mom_new_prev=_mom(
                yesterday_new_map.get(dept_id, 0), prev_new_map.get(dept_id, 0)
            ),
        )
        for dept_id in sorted(dept_ids)
    ]
    resp = schemas.StoreLossResponse(
        stat_date=today, today_data_ready=today_data_ready, items=items
    )
    _cache_put(cache_key, resp)
    return resp


# ---------------------------------------------------------------------------
# 门店分析内部助手
# ---------------------------------------------------------------------------
def _member_store_ids_cached(db: Session) -> Dict[int, Set[int]]:
    """全量成员 → 归属门店本地 dept_id 集合映射（TTL 缓存，性能优化 2026-11-27）。

    原 _store_customer_snapshot 每次请求都拉全量成员并逐个沿部门树上溯
    （_member_store_depts 两次批量查询）；该映射只随通讯录同步变化 →
    进程内 TTL 复用，invalidate_scope_cache（通讯录同步完成后调用）连带失效。
    key 含 db.bind 防多库（测试独立 engine）串用。
    """
    def _build() -> Dict[int, Set[int]]:
        mids = [r[0] for r in db.execute(select(WeComMember.id)).all()]
        m2stores = _member_store_depts(db, mids)
        return {
            mid: {s["dept_id"] for s in stores}
            for mid, stores in m2stores.items()
        }
    return _cached_value(("member-store-map", db.bind), _build)


def _store_customer_snapshot(db: Session, scope: VisibleScope, store_dept_id: int):
    """门店客户存量快照：(客户关系总数, 纯客户数)。

    口径：该店成员（部门沿树上溯 is_store=1，复用 _member_store_depts）∩ 行级
    可见成员的**有效跟进关系**（wecom_customer_follow.status=1）；纯客户数按
    customer_id 去重（COUNT(DISTINCT)），走 idx_cf_member_status_customer 覆盖索引。
    门店菜单模式（前端指定 store_dept_id）才计算——单店一次聚合查询，成本可控。
    """
    m2stores = _member_store_ids_cached(db)
    ids = [mid for mid, store_ids in m2stores.items() if store_dept_id in store_ids]
    if scope.member_ids is not None:
        ids = [mid for mid in ids if mid in scope.member_ids]
    if not ids:
        return 0, 0
    row = db.execute(
        select(
            func.count(),
            func.count(func.distinct(WeComCustomerFollow.customer_id)),
        ).where(
            WeComCustomerFollow.status == 1,
            WeComCustomerFollow.member_id.in_(ids),
        )
    ).one()
    return int(row[0] or 0), int(row[1] or 0)


def _store_daily_range(
    db: Session,
    scope: VisibleScope,
    visible_stores,
    store_dept_id: Optional[int],
    start_date: date,
    end_date: date,
    latest: Optional[date],
) -> schemas.StoreDailyResponse:
    """区间模式：流量类=区间合计（环比 vs 上一等长周期），群快照类=区间末日值
    （无数据日回退最近有数据日），趋势=区间逐日点（缺日补 0）。

    窗口查询一次拉 [start-len, end]（覆盖环比基期），区间合计与环比均在
    Python 侧汇总——单店模式仅扫该店索引区间，避免多次分组查询。
    """
    len_days = (end_date - start_date).days + 1
    prev_start = start_date - timedelta(days=len_days)
    prev_end = start_date - timedelta(days=1)
    snap_date = min(end_date, latest) if latest else end_date

    def _guard(stmt, col):
        """行级可见域之上叠加门店过滤（单店模式命中 (store_dept_id, stat_date) 索引）。"""
        if store_dept_id is not None:
            stmt = stmt.where(col == store_dept_id)
        if visible_stores is not None:
            stmt = stmt.where(col.in_(visible_stores or {-1}))
        return stmt

    # —— 成员行为表：全窗口逐日聚合（官方表只取流失/活跃列；
    #    「新增」改本地真实口径 _new_contact_store_daily_local，见下方合并）——
    mem_rows = db.execute(
        _guard(
            _scoped_stat_stmt(scope).where(
                WeComStatDaily.stat_date.between(prev_start, end_date)
            ),
            WeComStatDaily.store_dept_id,
        ).with_only_columns(
            WeComStatDaily.store_dept_id,
            WeComStatDaily.stat_date,
            func.sum(WeComStatDaily.negative_feedback_cnt).label("negative_feedback"),
            func.sum(WeComStatDaily.message_cnt).label("message_cnt"),
            func.sum(WeComStatDaily.chat_cnt).label("chat_cnt"),
            func.sum(case((WeComStatDaily.chat_cnt > 0, 1), else_=0)).label("active_members"),
        ).group_by(WeComStatDaily.store_dept_id, WeComStatDaily.stat_date)
    ).all()
    mem_daily: Dict[Tuple[Optional[int], date], Dict[str, int]] = {}
    for r in mem_rows:
        mem_daily.setdefault((r[0], r[1]), {}).update(
            negative_feedback=int(r[2] or 0),
            message_cnt=int(r[3] or 0),
            chat_cnt=int(r[4] or 0),
            active_members=int(r[5] or 0),
        )
    # 本地真实新增（add_way∈1..16，排除继承/分配）按 (门店, 日) 并入；
    # 窗口含 prev（环比基数需要）；未归属门店成员不计入任一门店
    for (sid, d), cnt in _new_contact_store_daily_local(
        db, scope, prev_start, end_date, store_dept_id
    ).items():
        mem_daily.setdefault((sid, d), {})["new_contact"] = cnt
    # 平均回复率：区间 AVG 需按周期切分，单独两条分组查询
    reply_map = {}
    for label, a, b in (("cur", start_date, end_date), ("prev", prev_start, prev_end)):
        rows = db.execute(
            _guard(
                _scoped_stat_stmt(scope).where(WeComStatDaily.stat_date.between(a, b)),
                WeComStatDaily.store_dept_id,
            ).with_only_columns(
                WeComStatDaily.store_dept_id,
                func.avg(WeComStatDaily.reply_percentage).label("reply_pct"),
            ).group_by(WeComStatDaily.store_dept_id)
        ).all()
        reply_map[label] = {r[0]: (float(r[1]) if r[1] is not None else None) for r in rows}

    # —— 客户群表：全窗口逐日聚合 + 快照末日值 ——
    grp_rows = db.execute(
        _guard(
            _scoped_group_stmt(scope).where(
                WeComGroupStatDaily.stat_date.between(prev_start, end_date)
            ),
            WeComGroupStatDaily.store_dept_id,
        ).with_only_columns(
            WeComGroupStatDaily.store_dept_id,
            WeComGroupStatDaily.stat_date,
            func.sum(WeComGroupStatDaily.new_chat_cnt).label("new_chat"),
            func.sum(WeComGroupStatDaily.new_member_cnt).label("new_member"),
            func.sum(WeComGroupStatDaily.msg_total).label("msg_total"),
            func.sum(WeComGroupStatDaily.chat_total).label("group_total"),
            func.sum(WeComGroupStatDaily.member_total).label("member_total"),
            func.sum(WeComGroupStatDaily.chat_has_msg).label("active_groups"),
        ).group_by(WeComGroupStatDaily.store_dept_id, WeComGroupStatDaily.stat_date)
    ).all()
    grp_daily: Dict[Tuple[Optional[int], date], Dict[str, int]] = {}
    for r in grp_rows:
        grp_daily.setdefault((r[0], r[1]), {}).update(
            new_chat=int(r[2] or 0),
            new_member=int(r[3] or 0),
            msg_total=int(r[4] or 0),
            group_total=int(r[5] or 0),
            member_total=int(r[6] or 0),
            active_groups=int(r[7] or 0),
        )
    snap_rows = db.execute(
        _guard(
            _scoped_group_stmt(scope).where(WeComGroupStatDaily.stat_date == snap_date),
            WeComGroupStatDaily.store_dept_id,
        ).with_only_columns(
            WeComGroupStatDaily.store_dept_id,
            func.sum(WeComGroupStatDaily.chat_total).label("group_total"),
            func.sum(WeComGroupStatDaily.member_total).label("member_total"),
            func.sum(WeComGroupStatDaily.chat_has_msg).label("active_groups"),
        ).group_by(WeComGroupStatDaily.store_dept_id)
    ).all()
    snap_map = {
        r[0]: {
            "group_total": int(r[1] or 0),
            "member_total": int(r[2] or 0),
            "active_groups": int(r[3] or 0),
        }
        for r in snap_rows
    }

    def _sum_window(daily, dept_id, a, b, keys):
        """逐日 map 在 [a, b] 的合计（缺日按 0）。"""
        out = {k: 0 for k in keys}
        d = a
        while d <= b:
            raw = daily.get((dept_id, d), {})
            for k in keys:
                out[k] += raw.get(k, 0)
            d += timedelta(days=1)
        return out

    # —— 合并门店集合（逐日 map 键是 (store, date) 元组，取第一元素；单店模式强制含目标店）——
    dept_ids = (
        {k[0] for k in mem_daily} | {k[0] for k in grp_daily} | set(snap_map)
    )
    if store_dept_id is not None:
        if store_dept_id == -1:  # 越权哨兵：恒空
            return schemas.StoreDailyResponse(
                stat_date=snap_date, latest_date=latest or snap_date,
                mode="range", start_date=start_date, end_date=end_date, items=[],
            )
        dept_ids.add(store_dept_id)
    name_map = _store_names(db, [d for d in dept_ids if d is not None])

    cur_keys = ["new_contact", "negative_feedback", "message_cnt", "chat_cnt", "active_members"]
    items = []
    for dept_id in sorted(dept_ids, key=lambda d: (d is None, d if d is not None else 0)):
        cur = _sum_window(mem_daily, dept_id, start_date, end_date, cur_keys)
        prev = _sum_window(mem_daily, dept_id, prev_start, prev_end, cur_keys)
        g_cur = _sum_window(grp_daily, dept_id, start_date, end_date,
                            ["new_chat", "new_member", "msg_total"])
        g_prev = _sum_window(grp_daily, dept_id, prev_start, prev_end,
                             ["new_chat", "new_member", "msg_total"])
        snap = snap_map.get(dept_id, {})
        # 区间逐日趋势点（缺日补 0）
        pts = []
        d = start_date
        while d <= end_date:
            m_raw = mem_daily.get((dept_id, d), {})
            g_raw = grp_daily.get((dept_id, d), {})
            pts.append(schemas.StoreDailyTrendPoint(
                stat_date=d,
                new_contact=m_raw.get("new_contact", 0),
                negative_feedback=m_raw.get("negative_feedback", 0),
                msg_total=g_raw.get("msg_total", 0),
                active_members=m_raw.get("active_members", 0),
                new_chat=g_raw.get("new_chat", 0),
                new_member=g_raw.get("new_member", 0),
                group_total=g_raw.get("group_total", 0),
                member_total=g_raw.get("member_total", 0),
                active_groups=g_raw.get("active_groups", 0),
            ))
            d += timedelta(days=1)
        # 客户存量快照（仅单店模式计算；与日期区间无关）
        follow_total = customer_total = 0
        if store_dept_id is not None:
            follow_total, customer_total = _store_customer_snapshot(db, scope, store_dept_id)
        items.append(schemas.StoreDailyItem(
            store_dept_id=dept_id,
            store_name=name_map.get(dept_id, "") if dept_id is not None else "",
            new_contact=cur["new_contact"],
            negative_feedback=cur["negative_feedback"],
            chat_cnt=cur["chat_cnt"],
            message_cnt=cur["message_cnt"],
            reply_percentage=reply_map["cur"].get(dept_id),
            active_members=cur["active_members"],
            group_total=snap.get("group_total", 0),
            new_chat=g_cur["new_chat"],
            new_member=g_cur["new_member"],
            member_total=snap.get("member_total", 0),
            msg_total=g_cur["msg_total"],
            active_groups=snap.get("active_groups", 0),
            follow_total=follow_total,
            customer_total=customer_total,
            mom_new_contact=_mom(cur["new_contact"], prev["new_contact"]),
            mom_negative_feedback=_mom(cur["negative_feedback"], prev["negative_feedback"]),
            mom_new_chat=_mom(g_cur["new_chat"], g_prev["new_chat"]),
            mom_new_member=_mom(g_cur["new_member"], g_prev["new_member"]),
            mom_msg_total=_mom(g_cur["msg_total"], g_prev["msg_total"]),
            mom_active_members=_mom(cur["active_members"], prev["active_members"]),
            trend=pts,
        ))
    return schemas.StoreDailyResponse(
        stat_date=snap_date, latest_date=latest or snap_date,
        mode="range", start_date=start_date, end_date=end_date, items=items,
    )




# ---------------------------------------------------------------------------
# GET /store-moment-daily 朋友圈门店日报看板（feat/moment-store-daily，2026-11-30）
# ---------------------------------------------------------------------------
# 门店日报明细可排序列 → base 查询列下标（store_name/deliver_rate 为派生列，单独处理）
_MSD_SORT_COLS = {
    "stat_date": 1, "personal_cnt": 2, "corp_cnt": 3, "sender_cnt": 4,
    "visible_cnt": 5, "corp_visible": 6, "personal_visible": 7,
    "delivered_cnt": 8, "undelivered_cnt": 9, "comment_cnt": 10, "like_cnt": 11,
}


@router.get(
    "/store-moment-daily",
    response_model=schemas.MomentStoreDailyResponse,
    summary="朋友圈门店日报（区间 12 指标汇总+环比+逐日趋势+分页明细+命中预警；仅可见门店）",
)
def stat_store_moment_daily(
    start_date: date,
    end_date: date,
    store_dept_id: Optional[int] = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    sort_by: str = Query(default="stat_date", max_length=32),
    sort_dir: str = Query(default="desc", pattern="^(asc|desc)$"),
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.MomentStoreDailyResponse:
    """朋友圈门店日报看板（数据源 wecom_moment_store_daily，门店×日聚合，每日 08:50 拉取）。

    - 与 /store-daily 同前缀/同权限（wecom:stat:read）/同行级过滤：越权门店
      传参得空（哨兵 -1，与 store-daily 双保险语义一致）
    - 区间 ≤366 天；12 指标区间合计 + 等长环比（送达率）+ 日均触达变化
      （剔除 0 值日、前均值≥100 才输出，参考任务 warn_calc 同口径）
    - 明细分页：内存排序（sort_by/sort_dir 列排序，默认 stat_date 降序），同值翻页稳定
    - 派生列（送达率/触达变化）实时算不入库；external_userid 不落库无 PII
    """
    if start_date > end_date:
        raise HTTPException(status_code=400, detail="start_date 不能晚于 end_date")
    if (end_date - start_date).days + 1 > 366:
        raise HTTPException(status_code=400, detail="查询区间最长 366 天")

    scope = get_visible_scope(login, db)
    visible_stores = _visible_store_ids(db, scope)
    # 越权哨兵（与 /store-daily 同语义）
    if store_dept_id is not None and visible_stores is not None \
            and store_dept_id not in visible_stores:
        store_dept_id = -1

    def _guard(stmt):
        if store_dept_id is not None:
            stmt = stmt.where(WeComMomentStoreDaily.store_dept_id == store_dept_id)
        if visible_stores is not None:
            stmt = stmt.where(WeComMomentStoreDaily.store_dept_id.in_(visible_stores or {-1}))
        return stmt

    base = _guard(
        select(
            WeComMomentStoreDaily.store_dept_id,
            WeComMomentStoreDaily.stat_date,
            WeComMomentStoreDaily.personal_cnt,
            WeComMomentStoreDaily.corp_cnt,
            WeComMomentStoreDaily.sender_cnt,
            WeComMomentStoreDaily.visible_cnt,
            WeComMomentStoreDaily.corp_visible,
            WeComMomentStoreDaily.personal_visible,
            WeComMomentStoreDaily.delivered_cnt,
            WeComMomentStoreDaily.undelivered_cnt,
            WeComMomentStoreDaily.comment_cnt,
            WeComMomentStoreDaily.like_cnt,
        ).where(
            WeComMomentStoreDaily.deleted == 0,
            WeComMomentStoreDaily.stat_date >= start_date,
            WeComMomentStoreDaily.stat_date <= end_date,
        )
    )

    def _sum_row(rows) -> Dict[str, int]:
        out = {k: 0 for k in ("personal_cnt", "corp_cnt", "sender_cnt", "visible_cnt",
                              "corp_visible", "personal_visible", "delivered_cnt",
                              "undelivered_cnt", "comment_cnt", "like_cnt")}
        for r in rows:
            for i, k in enumerate(("personal_cnt", "corp_cnt", "sender_cnt", "visible_cnt",
                                   "corp_visible", "personal_visible", "delivered_cnt",
                                   "undelivered_cnt", "comment_cnt", "like_cnt")):
                out[k] += int(r[2 + i] or 0)
        return out

    rows = db.execute(base).all()
    cur = _sum_row(rows)

    # 等长环比窗口
    span = (end_date - start_date).days + 1
    prev_end = start_date - timedelta(days=1)
    prev_start = prev_end - timedelta(days=span - 1)
    prev_rows = db.execute(_guard(
        select(
            WeComMomentStoreDaily.stat_date,
            WeComMomentStoreDaily.visible_cnt,
            WeComMomentStoreDaily.delivered_cnt,
        ).where(
            WeComMomentStoreDaily.deleted == 0,
            WeComMomentStoreDaily.stat_date >= prev_start,
            WeComMomentStoreDaily.stat_date <= prev_end,
        )
    )).all()
    prev_visible = sum(int(r[1] or 0) for r in prev_rows)
    prev_delivered = sum(int(r[2] or 0) for r in prev_rows)

    def _rate(delivered: int, visible: int) -> float:
        return round(delivered / visible * 100, 1) if visible > 0 else 0.0

    # 日均触达变化：剔除 0 值日的日均对比（前均值≥100 才输出，参考口径）
    prev_nonzero = [int(r[1] or 0) for r in prev_rows if (r[1] or 0) > 0]
    cur_nonzero = [int(r[5] or 0) for r in rows if (r[5] or 0) > 0]
    reach_change = None
    if prev_nonzero and cur_nonzero:
        prev_avg = sum(prev_nonzero) / len(prev_nonzero)
        if prev_avg >= 100:
            cur_avg = sum(cur_nonzero) / len(cur_nonzero)
            reach_change = round((cur_avg - prev_avg) / prev_avg * 100, 1)

    # today_data_ready：end_date 当日已有落库行（全企业判定，不套可见域）
    today_ready = db.execute(
        select(WeComMomentStoreDaily.id).where(
            WeComMomentStoreDaily.stat_date == end_date,
            WeComMomentStoreDaily.deleted == 0,
        ).limit(1)
    ).scalar_one_or_none() is not None

    summary = schemas.MomentStoreDailySummary(
        **cur,
        deliver_rate=_rate(cur["delivered_cnt"], cur["visible_cnt"]),
        prev_deliver_rate=_rate(prev_delivered, prev_visible) if prev_visible > 0 else None,
        prev_visible_cnt=prev_visible if len(prev_rows) > 0 else None,
        reach_change_pct=reach_change,
        today_data_ready=today_ready,
    )

    # 逐日趋势（区间内按日聚合，一次 GROUP BY）
    trend_rows = db.execute(
        _guard(select(
            WeComMomentStoreDaily.stat_date,
            func.sum(WeComMomentStoreDaily.visible_cnt),
            func.sum(WeComMomentStoreDaily.delivered_cnt),
            func.sum(WeComMomentStoreDaily.corp_cnt),
            func.sum(WeComMomentStoreDaily.personal_cnt),
        ).where(
            WeComMomentStoreDaily.deleted == 0,
            WeComMomentStoreDaily.stat_date >= start_date,
            WeComMomentStoreDaily.stat_date <= end_date,
        ).group_by(WeComMomentStoreDaily.stat_date))
    ).all()
    trend_map = {
        r[0]: schemas.MomentStoreDailyTrendPoint(
            stat_date=r[0],
            visible_cnt=int(r[1] or 0),
            delivered_cnt=int(r[2] or 0),
            deliver_rate=_rate(int(r[2] or 0), int(r[1] or 0)),
            corp_cnt=int(r[3] or 0),
            personal_cnt=int(r[4] or 0),
        )
        for r in trend_rows
    }
    trend = [trend_map.get(start_date + timedelta(days=i))
             or schemas.MomentStoreDailyTrendPoint(stat_date=start_date + timedelta(days=i))
             for i in range(span)]

    # 命中预警（区间内门店级三规则，供明细高亮；去重键含 rule_code）
    moment_rule_codes = ("deliver_rate_low", "reach_drop", "reach_spike")
    alert_stmt = select(WeComMomentAlert).where(
        WeComMomentAlert.deleted == 0,
        WeComMomentAlert.moment_task_id == 0,
        WeComMomentAlert.alert_date >= start_date,
        WeComMomentAlert.alert_date <= end_date,
        WeComMomentAlert.rule_code.in_(moment_rule_codes),
    )
    # 预警表用本表 store_dept_id 列做同样的门店守卫（不可复用 _guard——那会把
    # wecom_moment_store_daily 隐式并入 FROM 生成笛卡尔积）
    if store_dept_id is not None:
        alert_stmt = alert_stmt.where(WeComMomentAlert.store_dept_id == store_dept_id)
    if visible_stores is not None:
        alert_stmt = alert_stmt.where(WeComMomentAlert.store_dept_id.in_(visible_stores or {-1}))
    alert_rows = db.execute(alert_stmt).scalars().all()
    rules_by_key: Dict[Tuple[date, int], List[str]] = {}
    for a in alert_rows:
        rules_by_key.setdefault((a.alert_date, a.store_dept_id), []).append(a.rule_code)
    warnings = [
        schemas.MomentAlertItem(
            id=a.id, rule_code=a.rule_code, rule_name=a.rule_name,
            alert_date=a.alert_date, store_dept_id=a.store_dept_id,
            store_name=a.store_name, moment_task_id=a.moment_task_id,
            task_name=a.task_name, hit_value=a.hit_value,
            baseline_value=a.baseline_value, detail=a.detail, status=a.status,
            create_time=a.create_time,
        )
        for a in alert_rows
    ]

    # 分页明细（rows 已全量用于汇总——内存排序+切片，免二次查询；
    # 支持列排序：stat_date/store_name/数值列/deliver_rate（命中预警为派生列表不参与））
    total = len(rows)
    name_map = _store_names(db, [r[0] for r in rows])
    # 次级键固定 stat_date 降序 + 门店升序（同值时翻页稳定）；两遍排序利用 sorted 稳定性
    rows_sorted = sorted(rows, key=lambda r: (-r[1].toordinal(), r[0]))
    if sort_by == "store_name":
        prim = lambda r: name_map.get(r[0], "")          # noqa: E731
        rows_sorted = sorted(rows_sorted, key=prim, reverse=(sort_dir == "desc"))
    elif sort_by == "deliver_rate":
        prim = lambda r: _rate(int(r[8] or 0), int(r[5] or 0))   # noqa: E731
        rows_sorted = sorted(rows_sorted, key=prim, reverse=(sort_dir == "desc"))
    elif sort_by in _MSD_SORT_COLS:
        col = _MSD_SORT_COLS[sort_by]
        prim = (lambda r: r[col]) if col == 1 else (lambda r: int(r[col] or 0))  # noqa: E731
        rows_sorted = sorted(rows_sorted, key=prim, reverse=(sort_dir == "desc"))
    # 非法 sort_by 静默回退默认（stat_date 降序），与前端白名单双保险
    page_rows = rows_sorted[(page - 1) * page_size: page * page_size]
    items = []
    for r in page_rows:
        d0, sid = r[1], r[0]
        vis = int(r[5] or 0)
        items.append(schemas.MomentStoreDailyItem(
            stat_date=d0, store_dept_id=sid, store_name=name_map.get(sid, ""),
            personal_cnt=int(r[2] or 0), corp_cnt=int(r[3] or 0), sender_cnt=int(r[4] or 0),
            visible_cnt=vis, corp_visible=int(r[6] or 0), personal_visible=int(r[7] or 0),
            delivered_cnt=int(r[8] or 0), undelivered_cnt=int(r[9] or 0),
            comment_cnt=int(r[10] or 0), like_cnt=int(r[11] or 0),
            deliver_rate=_rate(int(r[8] or 0), vis),
            alert_rules=sorted(set(rules_by_key.get((d0, sid)) or [])),
        ))

    return schemas.MomentStoreDailyResponse(
        start_date=start_date, end_date=end_date, summary=summary, trend=trend,
        items=items, total=total, page=page, page_size=page_size, warnings=warnings,
    )


# ---------------------------------------------------------------------------
# GET /store-bench 门店横比（FR-BENCH-001，V1.1）
# ---------------------------------------------------------------------------
@router.get(
    "/store-bench",
    response_model=schemas.StoreBenchResponse,
    summary="门店横比（FR-BENCH-001）：窗口 [T-N, T-1] 客户/沟通/群/朋友圈四域区间合计 + 环比 + 排序（仅可见门店）",
)
def stat_store_bench(
    days: int = Query(default=30, ge=1, le=schemas.TREND_DAYS_LIMIT),
    start_date: Optional[date] = Query(default=None, description="自定义起始日（含；缺省按 days 近 N 天；自然月选择传月初即可）"),
    end_date: Optional[date] = Query(default=None, description="自定义截止日（含；缺省=昨日 T-1）"),
    order_by: str = Query(
        default="new_contact",
        pattern="^(new_contact|net|loss|total_loss|chat|message|reply|group_new|group_member|deliver_rate)$",
        description="排序口径：新增客户/净增/流失/全期流失/聊天/消息/回复率/新增群/新增群人数/送达率",
    ),
    order_dir: str = Query(default="desc", pattern="^(asc|desc)$"),
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.StoreBenchResponse:
    """门店间关键指标横向对比，定位弱店/异常店（PRD FR-BENCH-001 / US-03）。

    口径：
    - 窗口统一 [T-N, T-1]：企微行为统计/群统计/朋友圈门店日报均为 T-1 出数，
      今日行全 0 会污染横比；环比 = 本窗口 vs 上一等长窗口（同 /store-daily
      区间模式口径）。
    - 行集 = 可见门店全集（is_store=1 ∩ 行级可见门店），零数据门店补 0 行——
      弱店定位不能漏「零数据店」。
    - 客户/沟通域：wecom_stat_daily（行级 member_userid IN + 门店域交集），
      回复率 = 窗口行 AVG（同 /store-daily reply_map 口径）；
    - 群域：wecom_group_stat_daily（行级 owner_userid IN + 门店域交集），
      仅日增量列（new_chat_cnt/new_member_cnt）区间求和，快照列不参与；
    - 朋友圈域：wecom_moment_store_daily（门店日报，无成员维度，仅门店域过滤），
      送达率 = Σdelivered/Σvisible（可见 0 → None，同朋友圈日报口径）。
    - 全期流失 total_loss 按门店全期求和（走 idx_sd_cover 覆盖索引）。
    - 性能（W40，2026-12-02）：本接口 6 条区间聚合（grp×2 各 ~1.3s + total_loss
      ~1.1s，0020 覆盖索引前）冷查 ~4s，为全站最慢端点；结果为 T-1 缓慢变化量，
      接入 TTL 缓存（key 含全部入参 + 可见域三元组；TTL/失效机制同 overview-totals）。
    """
    scope = get_visible_scope(login, db)
    cache_key = ("store-bench", db.bind, days, start_date, end_date, order_by, order_dir, *_scope_cache_tail(scope))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    # W42（2026-12-03）：支持自定义区间（自然月）——复用 _group_custom_range 口径
    # （自定义起止优先、start>end 收敛单日、跨度钳制 ≤180 天、缺省近 N 天截止昨日 T-1）；
    # 环比窗口改为「本窗等长前移」，与 group-overview 区间模式一致
    start, end = _group_custom_range(days, start_date, end_date)
    n_days = (end - start).days + 1
    prev_start = start - timedelta(days=n_days)
    prev_end = start - timedelta(days=1)
    visible_stores = _visible_store_ids(db, scope)

    # 横比行基 = 可见门店全集（零数据店补 0 行）
    dept_stmt = select(WeComDepartment.id).where(WeComDepartment.is_store == 1)
    if visible_stores is not None:
        dept_stmt = dept_stmt.where(WeComDepartment.id.in_(visible_stores or {-1}))
    all_stores = sorted(set(db.execute(dept_stmt).scalars()))

    def _store_guard(stmt, col):
        """门店域交集（与 store-loss/_store_daily_range 同守卫）。"""
        if visible_stores is not None:
            stmt = stmt.where(col.in_(visible_stores or {-1}))
        return stmt

    def _mem_agg(a: date, b: date) -> Dict[int, dict]:
        stmt = _store_guard(
            _scoped_stat_stmt(scope).where(
                WeComStatDaily.store_dept_id.isnot(None),
                WeComStatDaily.stat_date.between(a, b),
            ),
            WeComStatDaily.store_dept_id,
        )
        # 官方表只取流失/活跃列；「新增」改本地真实口径（混入继承/分配不可剔除）
        rows = db.execute(stmt.with_only_columns(
            WeComStatDaily.store_dept_id,
            func.sum(WeComStatDaily.negative_feedback_cnt),
            func.sum(WeComStatDaily.chat_cnt),
            func.sum(WeComStatDaily.message_cnt),
            func.avg(WeComStatDaily.reply_percentage),
        ).group_by(WeComStatDaily.store_dept_id)).all()
        out: Dict[int, dict] = {
            r[0]: {
                "new": 0, "loss": int(r[1] or 0),
                "chat": int(r[2] or 0), "message": int(r[3] or 0),
                "reply": (round(float(r[4]), 2) if r[4] is not None else None),
            }
            for r in rows
        }
        for sid, cnt in _new_contact_store_range_local(db, scope, a, b).items():
            if sid in out:
                out[sid]["new"] = cnt
            else:
                out[sid] = {"new": cnt, "loss": 0, "chat": 0, "message": 0, "reply": None}
        return out

    # 全期流失按门店（无日期边界；覆盖索引零回表）
    loss_rows = db.execute(_store_guard(
        _scoped_stat_stmt(scope).where(WeComStatDaily.store_dept_id.isnot(None)),
        WeComStatDaily.store_dept_id,
    ).with_only_columns(
        WeComStatDaily.store_dept_id,
        func.sum(WeComStatDaily.negative_feedback_cnt),
    ).group_by(WeComStatDaily.store_dept_id)).all()
    total_loss_map = {r[0]: int(r[1] or 0) for r in loss_rows}

    def _grp_agg(a: date, b: date) -> Dict[int, dict]:
        stmt = _store_guard(
            _scoped_group_stmt(scope).where(
                WeComGroupStatDaily.store_dept_id.isnot(None),
                WeComGroupStatDaily.stat_date.between(a, b),
            ),
            WeComGroupStatDaily.store_dept_id,
        )
        # W40：GROUP BY store_dept_id 会让优化器选 idx_gsd_store_date 全索引扫
        # （68 万行回表，实测 1.3s）；hint 走 0020 idx_gsd_cover covering range
        # （实测 0.28s）。聚合列（new_chat_cnt/new_member_cnt）均在索引内。
        stmt = stmt.with_hint(WeComGroupStatDaily, "FORCE INDEX (idx_gsd_cover)")
        rows = db.execute(stmt.with_only_columns(
            WeComGroupStatDaily.store_dept_id,
            func.sum(WeComGroupStatDaily.new_chat_cnt),
            func.sum(WeComGroupStatDaily.new_member_cnt),
        ).group_by(WeComGroupStatDaily.store_dept_id)).all()
        return {
            r[0]: {"new_chat": int(r[1] or 0), "new_member": int(r[2] or 0)}
            for r in rows
        }

    def _moment_agg(a: date, b: date) -> Dict[int, dict]:
        stmt = _store_guard(
            select(WeComMomentStoreDaily).where(
                WeComMomentStoreDaily.stat_date.between(a, b)
            ),
            WeComMomentStoreDaily.store_dept_id,
        )
        rows = db.execute(stmt.with_only_columns(
            WeComMomentStoreDaily.store_dept_id,
            func.sum(WeComMomentStoreDaily.delivered_cnt),
            func.sum(WeComMomentStoreDaily.visible_cnt),
        ).group_by(WeComMomentStoreDaily.store_dept_id)).all()
        return {
            r[0]: {"delivered": int(r[1] or 0), "visible": int(r[2] or 0)}
            for r in rows
        }

    mem_cur, mem_prev = _mem_agg(start, end), _mem_agg(prev_start, prev_end)
    grp_cur, grp_prev = _grp_agg(start, end), _grp_agg(prev_start, prev_end)
    mo_cur = _moment_agg(start, end)
    name_map = _store_names(db, all_stores)

    def _rate(delivered: int, visible: int) -> Optional[float]:
        return round(delivered / visible * 100, 1) if visible > 0 else None

    items = []
    for dept_id in all_stores:
        m, mp = mem_cur.get(dept_id, {}), mem_prev.get(dept_id, {})
        g, gp = grp_cur.get(dept_id, {}), grp_prev.get(dept_id, {})
        mo = mo_cur.get(dept_id, {})
        new_cnt = m.get("new", 0)
        loss_cnt = m.get("loss", 0)
        delivered = mo.get("delivered", 0)
        visible = mo.get("visible", 0)
        items.append(schemas.StoreBenchItem(
            store_dept_id=dept_id,
            store_name=name_map.get(dept_id, ""),
            new_contact_cnt=new_cnt,
            loss_cnt=loss_cnt,
            net_cnt=new_cnt - loss_cnt,
            total_loss=total_loss_map.get(dept_id, 0),
            mom_new=_mom(new_cnt, mp.get("new", 0)),
            mom_loss=_mom(loss_cnt, mp.get("loss", 0)),
            chat_cnt=m.get("chat", 0),
            message_cnt=m.get("message", 0),
            reply_percentage=m.get("reply"),
            group_new_cnt=g.get("new_chat", 0),
            group_new_member_cnt=g.get("new_member", 0),
            moment_delivered_cnt=delivered,
            moment_visible_cnt=visible,
            deliver_rate=_rate(delivered, visible),
            mom_group_new=_mom(g.get("new_chat", 0), gp.get("new_chat", 0)),
            mom_group_member=_mom(g.get("new_member", 0), gp.get("new_member", 0)),
        ))

    # 排序（行数=门店数，Python 端稳定排序；None 恒置尾双向，tie-break 门店 id）
    def _sv(it: schemas.StoreBenchItem):
        return {
            "new_contact": it.new_contact_cnt, "net": it.net_cnt,
            "loss": it.loss_cnt, "total_loss": it.total_loss,
            "chat": it.chat_cnt, "message": it.message_cnt,
            "reply": it.reply_percentage, "group_new": it.group_new_cnt,
            "group_member": it.group_new_member_cnt,
            "deliver_rate": it.deliver_rate,
        }[order_by]

    items.sort(key=lambda it: it.store_dept_id)
    if order_dir == "desc":
        items.sort(key=lambda it: (_sv(it) is None, -(_sv(it) or 0)))
    else:
        items.sort(key=lambda it: (_sv(it) is None, (_sv(it) or 0)))

    resp = schemas.StoreBenchResponse(
        days=n_days, start_date=start, end_date=end, items=items
    )
    _cache_put(cache_key, resp)
    return resp


# ---------------------------------------------------------------------------
# GET /store-daily 门店分析分区（T-1 单日快照，全部门店平铺）
# ---------------------------------------------------------------------------
@router.get(
    "/store-daily",
    response_model=schemas.StoreDailyResponse,
    summary="门店分析分区（T-1 单日快照；成员行为+客户群两表按门店聚合，仅可见门店）",
)
def stat_store_daily(
    stat_date: Optional[date] = Query(
        default=None, description="统计日（含；缺省=最近有数据的统计日，T-1 口径；day 模式）"
    ),
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    store_dept_id: Optional[int] = None,
    trend_days: int = Query(
        default=7, ge=1, le=30, description="近 N 日趋势窗口（含 stat_date；缺省 7；仅 day 模式）"
    ),
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.StoreDailyResponse:
    """门店分析分区数据：每店一行（客户维度 + 群维度），一次请求全量返回。

    - 数据全部来自本地日统计表（每日 05:00/05:30 定时同步落库），天然 T-1 快照，
      无实时计算
    - 行级可见域：成员表按统计成员 ∈ 可见成员（_scoped_stat_stmt）、群表按群主
      ∈ 可见群主（_scoped_group_stmt）；门店列仅与可见门店取交集（越权 id
      传参得空数据，与 /store-loss 双保险语义一致）
    - store_dept_id=NULL 的行聚合为「未归属门店」一项置底
    - **start_date+end_date 同时给定 → 区间模式**（_store_daily_range：流量类
      区间合计 + 环比 vs 上一等长周期 + 逐日趋势；≤366 天）
    - **store_dept_id 给定 → 单店模式**：查询按门店列过滤（命中索引），
      并返回客户关系总数/纯客户数快照（_store_customer_snapshot）
    """
    scope = get_visible_scope(login, db)
    visible_stores = _visible_store_ids(db, scope)
    # W40 性能：day 模式两表单日聚合 + 趋势窗、区间模式多轮聚合，实测冷查 ~1.6s；
    # T-1 快照数据 → TTL 缓存（key 含全部入参原始值 + 可见域三元组）
    cache_key = ("store-daily", db.bind, stat_date, start_date, end_date,
                 store_dept_id, trend_days, *_scope_cache_tail(scope))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    # 门店下钻越权哨兵（与 /trend 同语义：域外 → 查询恒空）
    req_store = store_dept_id
    if store_dept_id is not None and visible_stores is not None \
            and store_dept_id not in visible_stores:
        store_dept_id = -1

    # 区间模式（门店页新筛选：最近7天/周/月/年/自定义）
    if start_date is not None and end_date is not None:
        if start_date > end_date:
            raise HTTPException(status_code=400, detail="start_date 不能晚于 end_date")
        if (end_date - start_date).days + 1 > 366:
            raise HTTPException(status_code=400, detail="查询区间最长 366 天")
        stat_max = db.execute(select(func.max(WeComStatDaily.stat_date))).scalar()
        grp_max = db.execute(select(func.max(WeComGroupStatDaily.stat_date))).scalar()
        candidates = [d for d in (stat_max, grp_max) if d is not None]
        resp = _store_daily_range(
            db, scope, visible_stores, store_dept_id,
            start_date, end_date, max(candidates) if candidates else None,
        )
        _cache_put(cache_key, resp)
        return resp

    # 最近有数据的统计日（两表取 max；按全企业判定，不套可见域——
    # 与 _today_data_ready 同思路，避免某可见域恰好无数据被误判）
    stat_max = db.execute(select(func.max(WeComStatDaily.stat_date))).scalar()
    grp_max = db.execute(select(func.max(WeComGroupStatDaily.stat_date))).scalar()
    candidates = [d for d in (stat_max, grp_max) if d is not None]
    if not candidates:
        today = date.today()
        resp = schemas.StoreDailyResponse(stat_date=today, latest_date=today, items=[])
        _cache_put(cache_key, resp)
        return resp
    latest = max(candidates)
    target = stat_date or latest

    def _store_guard(stmt, col):
        """门店过滤注入：单店模式（前端指定）按列等值过滤 + 可见交集（None=不限 ALL；
        空集哨兵 -1 查询恒空）。"""
        if store_dept_id is not None:
            stmt = stmt.where(col == store_dept_id)
        if visible_stores is not None:
            stmt = stmt.where(col.in_(visible_stores or {-1}))
        return stmt

    # —— 客户维度：wecom_stat_daily 按 store 聚合（行级=可见成员；
    #    官方表只取流失/活跃列，「新增」改本地真实口径，见下方合并）——
    mem_rows = db.execute(
        _store_guard(
            _scoped_stat_stmt(scope).where(WeComStatDaily.stat_date == target),
            WeComStatDaily.store_dept_id,
        ).with_only_columns(
            WeComStatDaily.store_dept_id,
            func.sum(WeComStatDaily.negative_feedback_cnt).label("negative_feedback"),
            func.sum(WeComStatDaily.chat_cnt).label("chat_cnt"),
            func.sum(WeComStatDaily.message_cnt).label("message_cnt"),
            func.avg(WeComStatDaily.reply_percentage).label("reply_pct"),
            func.sum(case((WeComStatDaily.chat_cnt > 0, 1), else_=0)).label("active_members"),
        ).group_by(WeComStatDaily.store_dept_id)
    ).all()
    mem_map = {
        r[0]: {
            "negative_feedback": int(r[1] or 0),
            "chat_cnt": int(r[2] or 0),
            "message_cnt": int(r[3] or 0),
            "reply_pct": (float(r[4]) if r[4] is not None else None),
            "active_members": int(r[5] or 0),
        }
        for r in mem_rows
    }
    # 本地真实新增（add_way∈1..16，排除继承/分配）按门店并入
    for sid, cnt in _new_contact_store_local(db, scope, target, store_dept_id).items():
        if sid in mem_map:
            mem_map[sid]["new_contact"] = cnt
        else:
            mem_map[sid] = {
                "new_contact": cnt, "negative_feedback": 0, "chat_cnt": 0,
                "message_cnt": 0, "reply_pct": None, "active_members": 0,
            }

    # —— 群维度：wecom_group_stat_daily 按 store 聚合（行级=可见群主）——
    grp_stmt = _store_guard(
        _scoped_group_stmt(scope).where(WeComGroupStatDaily.stat_date == target),
        WeComGroupStatDaily.store_dept_id,
    )
    grp_rows = db.execute(
        grp_stmt.with_only_columns(
            WeComGroupStatDaily.store_dept_id,
            func.sum(WeComGroupStatDaily.chat_total).label("group_total"),
            func.sum(WeComGroupStatDaily.new_chat_cnt).label("new_chat"),
            func.sum(WeComGroupStatDaily.new_member_cnt).label("new_member"),
            func.sum(WeComGroupStatDaily.member_total).label("member_total"),
            func.sum(WeComGroupStatDaily.msg_total).label("msg_total"),
            func.sum(WeComGroupStatDaily.chat_has_msg).label("active_groups"),
        ).group_by(WeComGroupStatDaily.store_dept_id)
    ).all()
    grp_map = {
        r[0]: {
            "group_total": int(r[1] or 0),
            "new_chat": int(r[2] or 0),
            "new_member": int(r[3] or 0),
            "member_total": int(r[4] or 0),
            "msg_total": int(r[5] or 0),
            "active_groups": int(r[6] or 0),
        }
        for r in grp_rows
    }

    # —— 近 N 日趋势：两表按 (store, stat_date) 聚合窗口 [target-(trend_days-1), target]
    #    （官方表只取流失/活跃列；「新增」改本地真实口径，见下方合并）——
    window_start = target - timedelta(days=trend_days - 1)
    mem_trend_rows = db.execute(
        _store_guard(
            _scoped_stat_stmt(scope).where(
                WeComStatDaily.stat_date.between(window_start, target)
            ),
            WeComStatDaily.store_dept_id,
        ).with_only_columns(
            WeComStatDaily.store_dept_id,
            WeComStatDaily.stat_date,
            func.sum(WeComStatDaily.negative_feedback_cnt).label("negative_feedback"),
            func.sum(WeComStatDaily.message_cnt).label("message_cnt"),
            func.sum(case((WeComStatDaily.chat_cnt > 0, 1), else_=0)).label("active_members"),
        ).group_by(WeComStatDaily.store_dept_id, WeComStatDaily.stat_date)
    ).all()
    grp_trend_stmt = _store_guard(
        _scoped_group_stmt(scope).where(
            WeComGroupStatDaily.stat_date.between(window_start, target)
        ),
        WeComGroupStatDaily.store_dept_id,
    )
    grp_trend_rows = db.execute(
        grp_trend_stmt.with_only_columns(
            WeComGroupStatDaily.store_dept_id,
            WeComGroupStatDaily.stat_date,
            func.sum(WeComGroupStatDaily.new_chat_cnt).label("new_chat"),
            func.sum(WeComGroupStatDaily.new_member_cnt).label("new_member"),
            func.sum(WeComGroupStatDaily.chat_total).label("group_total"),
            func.sum(WeComGroupStatDaily.member_total).label("member_total"),
            func.sum(WeComGroupStatDaily.msg_total).label("msg_total"),
            func.sum(WeComGroupStatDaily.chat_has_msg).label("active_groups"),
        ).group_by(WeComGroupStatDaily.store_dept_id, WeComGroupStatDaily.stat_date)
    ).all()
    # (dept_id, date) → 趋势点草稿；缺日（该店当日无统计行）前端按 0 画
    trend_map: Dict[Tuple[Optional[int], date], Dict[str, int]] = {}
    for r in mem_trend_rows:
        trend_map.setdefault((r[0], r[1]), {}).update(
            negative_feedback=int(r[2] or 0),
            message_cnt=int(r[3] or 0),
            active_members=int(r[4] or 0),
        )
    # 本地真实新增（add_way∈1..16，排除继承/分配）按 (门店, 日) 并入
    for (sid, d), cnt in _new_contact_store_daily_local(
        db, scope, window_start, target, store_dept_id
    ).items():
        trend_map.setdefault((sid, d), {})["new_contact"] = cnt
    for r in grp_trend_rows:
        trend_map.setdefault((r[0], r[1]), {}).update(
            new_chat=int(r[2] or 0),
            new_member=int(r[3] or 0),
            group_total=int(r[4] or 0),
            member_total=int(r[5] or 0),
            msg_total=int(r[6] or 0),
            active_groups=int(r[7] or 0),
        )
    window_dates = [window_start + timedelta(days=i) for i in range(trend_days)]

    def _trend_points(dept_id):
        """组装升序趋势点（缺日补 0，保证折线日期均匀）。"""
        pts = []
        for d in window_dates:
            raw = trend_map.get((dept_id, d), {})
            pts.append(
                schemas.StoreDailyTrendPoint(
                    stat_date=d,
                    new_contact=raw.get("new_contact", 0),
                    negative_feedback=raw.get("negative_feedback", 0),
                    msg_total=raw.get("msg_total", 0),
                    active_members=raw.get("active_members", 0),
                    new_chat=raw.get("new_chat", 0),
                    new_member=raw.get("new_member", 0),
                    group_total=raw.get("group_total", 0),
                    member_total=raw.get("member_total", 0),
                    active_groups=raw.get("active_groups", 0),
                )
            )
        return pts

    # —— 合并：两表门店并集；有 store 的按新增客户降序，未归属（NULL）置底 ——
    dept_ids = sorted(
        set(mem_map.keys()) | set(grp_map.keys()),
        key=lambda d: (d is None, -(mem_map.get(d, {}).get("new_contact", 0))),
    )
    # 单店模式：目标店无统计行也返回零值行（页面需要完整指标卡），越权哨兵除外
    if store_dept_id is not None and store_dept_id != -1 and store_dept_id not in dept_ids:
        dept_ids = [store_dept_id]
    name_map = _store_names(db, [d for d in dept_ids if d is not None])

    # 客户存量快照：仅单店模式计算（全量平铺模式成本高且页面已不再使用）
    cust_snap: Dict[int, Tuple[int, int]] = {}
    if req_store is not None and store_dept_id != -1:
        cust_snap[store_dept_id] = _store_customer_snapshot(db, scope, store_dept_id)

    items = []
    for dept_id in dept_ids:
        m = mem_map.get(dept_id, {})
        g = grp_map.get(dept_id, {})
        cs = cust_snap.get(dept_id, (0, 0))
        items.append(
            schemas.StoreDailyItem(
                store_dept_id=dept_id,
                store_name=name_map.get(dept_id, "") if dept_id is not None else "",
                new_contact=m.get("new_contact", 0),
                negative_feedback=m.get("negative_feedback", 0),
                chat_cnt=m.get("chat_cnt", 0),
                message_cnt=m.get("message_cnt", 0),
                reply_percentage=m.get("reply_pct"),
                active_members=m.get("active_members", 0),
                group_total=g.get("group_total", 0),
                new_chat=g.get("new_chat", 0),
                new_member=g.get("new_member", 0),
                member_total=g.get("member_total", 0),
                msg_total=g.get("msg_total", 0),
                active_groups=g.get("active_groups", 0),
                follow_total=cs[0],
                customer_total=cs[1],
                trend=_trend_points(dept_id),
            )
        )
    resp = schemas.StoreDailyResponse(stat_date=target, latest_date=latest, items=items)
    _cache_put(cache_key, resp)
    return resp


# ---------------------------------------------------------------------------
# GET /member-rank 成员排行
# ---------------------------------------------------------------------------
@router.get(
    "/member-rank",
    response_model=schemas.MemberRankResponse,
    summary="成员排行（6口径+方向排序；门店下钻；分页 + 日期范围；行级=可见成员）",
)
def stat_member_rank(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    order_by: str = Query(
        default="new_contact",
        pattern="^(new_contact|negative_feedback|chat|message|reply|reply_time)$",
        description="排序口径：新增客户/删除拉黑/聊天总数/消息总数/回复率/回复时长",
    ),
    order_dir: str = Query(
        default="desc", pattern="^(asc|desc)$", description="排序方向（默认降序）"
    ),
    store_dept_id: Optional[int] = Query(
        default=None, description="门店下钻（本地部门 id；域外返回空数据）"
    ),
    start_date: Optional[date] = Query(default=None, description="起始日期（含，默认近 30 天）"),
    end_date: Optional[date] = Query(default=None, description="截止日期（含，默认今日）"),
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.MemberRankResponse:
    scope = get_visible_scope(login, db)
    end = end_date or date.today()
    start = start_date or (end - timedelta(days=29))

    base = _scoped_stat_stmt(scope).where(
        WeComStatDaily.stat_date >= start, WeComStatDaily.stat_date <= end
    )
    # 门店下钻（R2）：与 group-owner-rank 同守卫，域外 → 哨兵 -1 查询恒空；
    # 单店命中 (store_dept_id, stat_date) 复合索引（迁移 0007 / 1345 已建）
    effective_store = _group_store_guard(db, scope, store_dept_id)
    if effective_store is not None:
        base = base.where(WeComStatDaily.store_dept_id == effective_store)
    # —— 官方聚合（成员维度全量拉回；成员量级 ~2K，Python 端排序分页成本可忽略；
    #    流失/活跃口径不变，「新增」改本地真实口径见下方并入）——
    off_rows = db.execute(
        base.group_by(WeComStatDaily.member_userid).with_only_columns(
            WeComStatDaily.member_userid,
            func.sum(WeComStatDaily.negative_feedback_cnt),
            func.sum(WeComStatDaily.chat_cnt),
            func.sum(WeComStatDaily.message_cnt),
            func.avg(WeComStatDaily.reply_percentage),
            func.avg(WeComStatDaily.avg_reply_time),
            func.max(WeComStatDaily.store_dept_id),
        )
    ).all()
    agg: Dict[str, dict] = {}
    for r in off_rows:
        agg[r[0]] = {
            "negative": int(r[1] or 0), "chat": int(r[2] or 0),
            "message": int(r[3] or 0),
            "reply": (float(r[4]) if r[4] is not None else None),
            "reply_time": (float(r[5]) if r[5] is not None else None),
            "store": r[6], "new": 0,
        }

    # —— 本地真实新增（add_way∈1..16，排除继承/分配）按成员并入 ——
    # 门店下钻：成员收敛到该店；域外哨兵 -1 跳过本地（官方恒空 → 整体恒空）
    if effective_store is None or effective_store != -1:
        new_stmt = select(
            WeComCustomerFollow.wecom_userid,
            func.count(),
        ).where(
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
        new_rows = db.execute(
            apply_follow_member_scope(
                new_stmt.group_by(WeComCustomerFollow.wecom_userid),
                scope, WeComCustomerFollow.member_id,
            )
        ).all()
        for uid, cnt in new_rows:
            if uid in agg:
                agg[uid]["new"] = int(cnt or 0)
            else:
                # 本地有新增但官方窗口内无统计行的成员也入榜（其余官方列记 0）
                agg[uid] = {
                    "negative": 0, "chat": 0, "message": 0, "reply": None,
                    "reply_time": None, "store": None, "new": int(cnt or 0),
                }

    total = len(agg)

    # —— Python 端排序（任意口径 + 方向；NULL 恒置尾；tie-break userid 升序不变）——
    def _rank_val(d: dict):
        return {
            "new_contact": d["new"], "negative_feedback": d["negative"],
            "chat": d["chat"], "message": d["message"],
            "reply": d["reply"], "reply_time": d["reply_time"],
        }[order_by]

    all_rows = list(agg.items())
    non_null = [x for x in all_rows if _rank_val(x[1]) is not None]
    null_rows = [x for x in all_rows if _rank_val(x[1]) is None]
    non_null.sort(key=lambda x: x[0])  # 先按 userid 升序，稳定排序保住 tie-break
    non_null.sort(key=lambda x: _rank_val(x[1]), reverse=(order_dir == "desc"))
    paged = non_null[(page - 1) * page_size : page * page_size]
    if page * page_size > len(non_null) and null_rows:
        ns = max(0, (page - 1) * page_size - len(non_null))
        ne = page * page_size - len(non_null)
        paged += null_rows[ns:ne]

    # 名称批量解析（防 N+1）：成员名 + 门店名（窗口内最近归属）
    member_ids = [uid for uid, _ in paged]
    name_map: Dict[str, str] = {}
    if member_ids:
        name_map = {
            uid: (name or "")
            for uid, name in db.execute(
                select(WeComMember.wecom_userid, WeComMember.name).where(
                    WeComMember.wecom_userid.in_(member_ids)
                )
            ).all()
        }
    dept_names = _store_names(
        db, [d["store"] for _, d in paged if d["store"] is not None]
    )

    items = [
        schemas.MemberRankItem(
            member_userid=uid,
            member_name=name_map.get(uid, ""),
            store_name=dept_names.get(d["store"], ""),
            new_contact_cnt=d["new"],
            negative_feedback_cnt=d["negative"],
            chat_cnt=d["chat"],
            message_cnt=d["message"],
            reply_percentage=(round(d["reply"], 2) if d["reply"] is not None else None),
            avg_reply_time=(int(d["reply_time"]) if d["reply_time"] is not None else None),
        )
        for uid, d in paged
    ]
    return schemas.MemberRankResponse(
        total=int(total), page=page, page_size=page_size, items=items
    )


# ---------------------------------------------------------------------------
# GET /loss-detail 客户流失明细
# ---------------------------------------------------------------------------
@router.get(
    "/loss-detail",
    response_model=schemas.LossDetailResponse,
    summary="客户流失明细分页（解除事件流水口径：每次跟进关系 1→0 追加一条，删除/拉黑合并展示）",
)
def stat_loss_detail(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    keyword: Optional[str] = Query(default=None, max_length=64, description="客户名关键字"),
    member_userid: Optional[str] = Query(default=None, max_length=64, description="跟进成员筛选"),
    loss_date_start: Optional[date] = Query(default=None, description="流失日期起（含）"),
    loss_date_end: Optional[date] = Query(default=None, description="流失日期止（含）"),
    store_dept_id: Optional[int] = Query(
        default=None, description="门店下钻（本地部门 id；域外返回空数据）"
    ),
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.LossDetailResponse:
    scope = get_visible_scope(login, db)
    # 数据源（方案 C，0009 起）：解除事件流水表——每次 1→0 追加一行、重新添加不覆盖，
    # loss_time = 增量同步发现解除的时刻；行级：解除前的跟进成员 ∈ 可见成员
    stmt = apply_follow_member_scope(
        select(WeComFollowLossEvent),
        scope, WeComFollowLossEvent.member_id,
    )
    if member_userid:
        stmt = stmt.where(WeComFollowLossEvent.wecom_userid == member_userid)
    if keyword:
        # 客户名关键字：经客户主表 in 子查询（半连接，避免取页后二次过滤口径漂移）
        stmt = stmt.where(
            WeComFollowLossEvent.external_userid.in_(
                select(WeComCustomer.external_userid).where(
                    WeComCustomer.name.like(f"%{keyword}%")
                )
            )
        )
    if loss_date_start is not None:
        stmt = stmt.where(
            WeComFollowLossEvent.loss_time >= datetime.combine(loss_date_start, time.min)
        )
    if loss_date_end is not None:
        stmt = stmt.where(
            WeComFollowLossEvent.loss_time <= datetime.combine(loss_date_end, time.max)
        )
    # 门店下钻（R2）：本店成员集合（TTL 缓存映射 + 行级可见域）半连接 member_id IN；
    # 域外哨兵 / 集合为空 → 恒空响应（与 _store_customer_snapshot 口径一致）
    effective_store = _group_store_guard(db, scope, store_dept_id)
    if effective_store is not None:
        m2stores = _member_store_ids_cached(db)
        in_store_ids = [
            mid
            for mid, store_ids in m2stores.items()
            if effective_store in store_ids
            and (scope.member_ids is None or mid in scope.member_ids)
        ]
        if not in_store_ids:
            return schemas.LossDetailResponse(
                total=0, page=page, page_size=page_size, items=[]
            )
        stmt = stmt.where(WeComFollowLossEvent.member_id.in_(in_store_ids))

    total = db.execute(
        select(func.count()).select_from(stmt.subquery())
    ).scalar() or 0
    # MySQL 8 无 NULLS LAST，col.is_(None) 前置等价改造（非空 0 在前，NULL 1 置尾）
    stmt = stmt.order_by(
        WeComFollowLossEvent.loss_time.is_(None),
        WeComFollowLossEvent.loss_time.desc(),
        WeComFollowLossEvent.id.desc(),
    )
    rows = (
        db.execute(stmt.offset((page - 1) * page_size).limit(page_size))
        .scalars()
        .all()
    )

    # 名称批量解析（防 N+1）：客户 / 成员 / 门店（成员主部门门店近似）
    ext_ids = [r.external_userid for r in rows]

    # 交接识别（0025，2026-12-07）：loss_type 已由 app.loss_classify 落库判定
    # （transfer / employee_delete / unknown）。此处仅对**未判定**行做一次
    # 读取时兜底——判定任务异常或新事件尚未轮到时，仍按「其他成员以 201/202
    # 有效持有」现算交接，避免页面回退成「未判定」。已落库的行一律以落库值为准。
    transfer_holders: Dict[str, Set[str]] = {}
    if ext_ids:
        holder_rows = db.execute(
            select(
                WeComCustomerFollow.external_userid,
                WeComCustomerFollow.wecom_userid,
            ).where(
                WeComCustomerFollow.status == 1,
                WeComCustomerFollow.add_way.in_(ADD_WAY_TRANSFER),
                WeComCustomerFollow.external_userid.in_(ext_ids),
            )
        ).all()
        for euid, uid in holder_rows:
            transfer_holders.setdefault(euid, set()).add(uid)

    def _is_handover(r: WeComFollowLossEvent) -> bool:
        return bool((transfer_holders.get(r.external_userid) or set()) - {r.wecom_userid})

    customer_map: Dict[str, str] = {}
    if ext_ids:
        customer_map = {
            uid: (name or "")
            for uid, name in db.execute(
                select(WeComCustomer.external_userid, WeComCustomer.name).where(
                    WeComCustomer.external_userid.in_(ext_ids)
                )
            ).all()
        }
    member_ids = [r.wecom_userid for r in rows]
    member_map: Dict[str, str] = {}
    store_map: Dict[str, str] = {}
    if member_ids:
        mrows = db.execute(
            select(
                WeComMember.wecom_userid, WeComMember.name, WeComMember.department_id
            ).where(WeComMember.wecom_userid.in_(member_ids))
        ).all()
        dept_names = _store_names(db, [r[2] for r in mrows])
        for uid, name, dept_id in mrows:
            member_map[uid] = name or ""
            if dept_id is not None:
                store_map[uid] = dept_names.get(dept_id, "")

    def _resolve_loss_type(r: WeComFollowLossEvent) -> Tuple[str, str, Optional[str], Optional[str]]:
        """返回 (中文名, code, confidence, detail)。落库值优先，unknown 走读取时兜底。"""
        code = str(r.loss_type or "unknown")
        conf = r.match_confidence
        detail = r.match_detail
        if code == "unknown" and _is_handover(r):
            return "内部交接", "transfer", conf or "high", detail or "读取时兜底：客户当前被其他成员以交接来源持有"
        return loss_type_name(code), code, conf, detail

    items = []
    for r in rows:
        lname, lcode, lconf, ldetail = _resolve_loss_type(r)
        items.append(
            schemas.LossDetailItem(
                external_userid=r.external_userid,
                customer_name=customer_map.get(r.external_userid) or None,
                member_userid=r.wecom_userid,
                member_name=member_map.get(r.wecom_userid, ""),
                store_name=store_map.get(r.wecom_userid) or None,
                loss_type=lname,
                loss_type_code=lcode,
                match_confidence=lconf,
                match_detail=ldetail,
                loss_date=r.loss_time,
                follow_state=r.follow_state,
                add_time=r.add_time,
            )
        )
    return schemas.LossDetailResponse(
        total=int(total), page=page, page_size=page_size, items=items
    )


# ===========================================================================
# W11：客户群数据统计（92133，group_stat_design §7 / §8.4）
# 数据源 wecom_group_stat_daily（按群主日粒度，T-1 口径）；日趋势 = 按群主
# 求和后 GROUP BY stat_date（每群唯一群主，指标均为可加量，不接
# statistic_group_by_day）。行级数据权限镜像 _scoped_stat_stmt：
# owner_userid ∈ scope.wecom_userids（唯一注入点 get_visible_scope，
# 禁止路由内自拼门店条件——门店参数只与可见门店取交集，越权门店 id
# 传参只会得到空数据不报错）。
# ===========================================================================
def _scoped_group_stmt(scope: VisibleScope):
    """客户群统计表基础查询 + 行级（群主 ∈ 可见成员的企微 userid 集合）。"""
    stmt = select(WeComGroupStatDaily)
    if scope.wecom_userids is not None:
        stmt = stmt.where(WeComGroupStatDaily.owner_userid.in_(scope.wecom_userids or set()))
    return stmt


def _group_store_guard(
    db: Session, scope: VisibleScope, store_dept_id: Optional[int]
) -> Optional[int]:
    """客户群门店下钻守卫：门店参数 ∩ 可见门店（域外 → 哨兵 -1，查询恒空）。

    与 _apply_drilldown 语义一致：门店过滤只是收窄参数，行级可见域先行注入；
    越权门店 id 传参返回空数据（交集为空），不报错（设计 §8.4 双保险）。
    """
    if store_dept_id is None:
        return None
    visible_stores = _visible_store_ids(db, scope)
    if visible_stores is not None and store_dept_id not in visible_stores:
        return -1  # 哨兵：域外门店，查询恒空
    return store_dept_id


def _group_date_range(days: int) -> Tuple[date, date]:
    """客户群近 N 日窗口 [start, end]（**end=昨日，T-1 口径**：92133 按群主
    聚合拉不到当日数据；回填未完成时窗口起点之前自然无数据，前端空档不报错）。"""
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    return start, end


def _group_custom_range(
    days: int, start_date: Optional[date], end_date: Optional[date]
) -> Tuple[date, date]:
    """窗口解析：自定义起止优先（start>end 时收敛为单日；跨度钳制 ≤180 天），
    缺省按「近 N 天截止昨日」（T-1 口径）。"""
    if start_date is None and end_date is None:
        return _group_date_range(days)
    end = end_date or (date.today() - timedelta(days=1))
    start = start_date or (end - timedelta(days=days - 1))
    if start > end:
        start = end
    if (end - start).days + 1 > schemas.TREND_DAYS_LIMIT:
        start = end - timedelta(days=schemas.TREND_DAYS_LIMIT - 1)
    return start, end


def _group_daily_series(
    db: Session, scope: VisibleScope,
    start: date, end: date,
    store_dept_id: Optional[int] = None,
) -> Dict[date, Dict[str, int]]:
    """客户群按日聚合序列 {date: {new_chat, new_member, msg, chat_has_msg}}。

    行级可见域 + 门店下钻（交集）注入；GROUP BY stat_date 按群主求和。
    """
    stmt = _scoped_group_stmt(scope).where(
        WeComGroupStatDaily.stat_date >= start,
        WeComGroupStatDaily.stat_date <= end,
    )
    if store_dept_id is not None:
        stmt = stmt.where(WeComGroupStatDaily.store_dept_id == store_dept_id)
    rows = db.execute(
        stmt.group_by(WeComGroupStatDaily.stat_date).with_only_columns(
            WeComGroupStatDaily.stat_date,
            func.sum(WeComGroupStatDaily.new_chat_cnt),
            func.sum(WeComGroupStatDaily.new_member_cnt),
            func.sum(WeComGroupStatDaily.msg_total),
            func.sum(WeComGroupStatDaily.chat_has_msg),
        )
    ).all()
    return {
        d: {
            "new_chat": int(nc or 0),
            "new_member": int(nm or 0),
            "msg": int(ms or 0),
            "chat_has_msg": int(chm or 0),
        }
        for d, nc, nm, ms, chm in rows
    }


def _group_window_sum(
    db: Session, scope: VisibleScope,
    start: date, end: date,
    store_dept_id: Optional[int] = None,
) -> Dict[str, int]:
    """客户群区间合计 {new_chat, new_member, msg, chat_has_msg}（环比基数用）。"""
    stmt = _scoped_group_stmt(scope).where(
        WeComGroupStatDaily.stat_date >= start,
        WeComGroupStatDaily.stat_date <= end,
    )
    if store_dept_id is not None:
        stmt = stmt.where(WeComGroupStatDaily.store_dept_id == store_dept_id)
    row = db.execute(
        stmt.with_only_columns(
            func.sum(WeComGroupStatDaily.new_chat_cnt),
            func.sum(WeComGroupStatDaily.new_member_cnt),
            func.sum(WeComGroupStatDaily.msg_total),
            func.sum(WeComGroupStatDaily.chat_has_msg),
        )
    ).one()
    return {
        "new_chat": int(row[0] or 0),
        "new_member": int(row[1] or 0),
        "msg": int(row[2] or 0),
        "chat_has_msg": int(row[3] or 0),
    }


# ---------------------------------------------------------------------------
# GET /group-overview 客户群指标卡片
# ---------------------------------------------------------------------------
@router.get(
    "/group-overview",
    response_model=schemas.GroupStatOverviewResponse,
    summary="客户群指标卡片（群总数/新增群/新增群人数/消息数/活跃群 + 环比 + 趋势序列）",
)
def stat_group_overview(
    days: int = Query(default=30, ge=1, le=schemas.TREND_DAYS_LIMIT, description="区间天数（≤180）"),
    start_date: Optional[date] = Query(default=None, description="自定义起始日（含；缺省按 days 近 N 天）"),
    end_date: Optional[date] = Query(default=None, description="自定义截止日（含；缺省=昨日 T-1）"),
    store_dept_id: Optional[int] = Query(default=None, description="门店下钻（本地部门 id；域外返回空数据）"),
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.GroupStatOverviewResponse:
    scope = get_visible_scope(login, db)
    effective_store = _group_store_guard(db, scope, store_dept_id)
    # W40 性能：序列 + 本窗/上窗两次窗口合计 + 期末快照 = 4 次区间扫描，实测冷查 ~1.7s；
    # T-1 数据 → TTL 缓存
    cache_key = ("group-overview", db.bind, days, start_date, end_date, store_dept_id,
                 *_scope_cache_tail(scope))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    start, end = _group_custom_range(days, start_date, end_date)
    n_days = (end - start).days + 1
    series = _group_daily_series(db, scope, start, end, effective_store)
    window = _group_window_sum(db, scope, start, end, effective_store)
    # 环比基数：上一等长区间（越界无数据 → 0，_mom 显示「新增」口径）
    prev_start = start - timedelta(days=n_days)
    prev_end = start - timedelta(days=1)
    prev = _group_window_sum(db, scope, prev_start, prev_end, effective_store)

    # 期末群总数：区间最后一日 chat_total 求和（「截至当天」的快照口径）
    end_stmt = _scoped_group_stmt(scope).where(WeComGroupStatDaily.stat_date == end)
    if effective_store is not None:
        end_stmt = end_stmt.where(WeComGroupStatDaily.store_dept_id == effective_store)
    chat_total = int(db.execute(
        end_stmt.with_only_columns(func.sum(WeComGroupStatDaily.chat_total))
    ).scalar() or 0)

    # 活跃群数：区间内每日 chat_has_msg 合计的日均值（四舍五入）
    active_chat = int(round(window["chat_has_msg"] / n_days)) if n_days else 0

    trend_dates, trend_new_chat, trend_new_member, trend_msg = [], [], [], []
    cur = start
    while cur <= end:
        point = series.get(cur, {"new_chat": 0, "new_member": 0, "msg": 0})
        trend_dates.append(cur)
        trend_new_chat.append(point["new_chat"])
        trend_new_member.append(point["new_member"])
        trend_msg.append(point["msg"])
        cur += timedelta(days=1)

    resp = schemas.GroupStatOverviewResponse(
        stat_date=end,
        start_date=start,
        end_date=end,
        store_dept_id=store_dept_id,
        chat_total=chat_total,
        new_chat_cnt=window["new_chat"],
        new_member_cnt=window["new_member"],
        msg_total=window["msg"],
        active_chat_cnt=active_chat,
        mom_new_chat=_mom(window["new_chat"], prev["new_chat"]),
        mom_new_member=_mom(window["new_member"], prev["new_member"]),
        trend_dates=trend_dates,
        trend_new_chat=trend_new_chat,
        trend_new_member=trend_new_member,
        trend_msg_total=trend_msg,
    )
    _cache_put(cache_key, resp)
    return resp


# ---------------------------------------------------------------------------
# GET /group-trend 客户群日趋势（含环比 + 门店维度序列）
# ---------------------------------------------------------------------------
@router.get(
    "/group-trend",
    response_model=schemas.GroupTrendResponse,
    summary="客户群近 N 天日趋势（新增群/新增群人数/消息数 + 环比）+ 门店维度区间合计",
)
def stat_group_trend(
    days: int = Query(default=30, ge=1, le=schemas.TREND_DAYS_LIMIT),
    start_date: Optional[date] = Query(default=None, description="自定义起始日（含；缺省按 days 近 N 天）"),
    end_date: Optional[date] = Query(default=None, description="自定义截止日（含；缺省=昨日 T-1）"),
    store_dept_id: Optional[int] = Query(default=None, description="门店下钻（本地部门 id；域外返回空数据）"),
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.GroupTrendResponse:
    scope = get_visible_scope(login, db)
    effective_store = _group_store_guard(db, scope, store_dept_id)
    visible_stores = _visible_store_ids(db, scope)
    # W40 性能：序列 + 门店维度区间合计（未选门店时），实测冷查 ~2.4s，全站第二慢；
    # T-1 数据 → TTL 缓存
    cache_key = ("group-trend", db.bind, days, start_date, end_date, store_dept_id,
                 *_scope_cache_tail(scope))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    start, end = _group_custom_range(days, start_date, end_date)
    series = _group_daily_series(db, scope, start, end, effective_store)
    points = []
    prev_new_chat, prev_msg = 0, 0
    cur = start
    while cur <= end:
        point = series.get(cur, {"new_chat": 0, "new_member": 0, "msg": 0})
        points.append(
            schemas.GroupTrendPoint(
                stat_date=cur,
                new_chat_cnt=point["new_chat"],
                new_member_cnt=point["new_member"],
                msg_total=point["msg"],
                mom_new_chat=_mom(point["new_chat"], prev_new_chat),
                mom_msg=_mom(point["msg"], prev_msg),
            )
        )
        prev_new_chat, prev_msg = point["new_chat"], point["msg"]
        cur += timedelta(days=1)

    # 门店维度区间合计（门店对比横向条形图）：未选具体门店时返回；
    # 仅可见门店（DEPT/SELF 档裁剪），已选门店时为空（单门店无对比意义）
    store_items: List[schemas.GroupStoreTrendItem] = []
    if effective_store is None:
        stmt = _scoped_group_stmt(scope).where(
            WeComGroupStatDaily.stat_date >= start,
            WeComGroupStatDaily.stat_date <= end,
            WeComGroupStatDaily.store_dept_id.isnot(None),
        )
        if visible_stores is not None:
            stmt = stmt.where(
                WeComGroupStatDaily.store_dept_id.in_(visible_stores or {-1})
            )
        # W40：同 _grp_agg——GROUP BY store_dept_id 需 hint idx_gsd_cover 收口回表
        stmt = stmt.with_hint(WeComGroupStatDaily, "FORCE INDEX (idx_gsd_cover)")
        rows = db.execute(
            stmt.group_by(WeComGroupStatDaily.store_dept_id).with_only_columns(
                WeComGroupStatDaily.store_dept_id,
                func.sum(WeComGroupStatDaily.new_chat_cnt),
                func.sum(WeComGroupStatDaily.new_member_cnt),
                func.sum(WeComGroupStatDaily.msg_total),
            )
        ).all()
        name_map = _store_names(db, [r[0] for r in rows])
        store_items = [
            schemas.GroupStoreTrendItem(
                store_dept_id=dept_id,
                store_name=name_map.get(dept_id, ""),
                new_chat_cnt=int(nc or 0),
                new_member_cnt=int(nm or 0),
                msg_total=int(ms or 0),
            )
            for dept_id, nc, nm, ms in rows
        ]

    resp = schemas.GroupTrendResponse(
        days=days,
        start_date=start,
        end_date=end,
        store_dept_id=store_dept_id,
        points=points,
        stores=store_items,
    )
    _cache_put(cache_key, resp)
    return resp


# ---------------------------------------------------------------------------
# GET /group-owner-rank 群主排行
# ---------------------------------------------------------------------------
@router.get(
    "/group-owner-rank",
    response_model=schemas.GroupOwnerRankResponse,
    summary="群主排行（新增群/群总数/群人数/消息数/活跃群排序；分页 + 日期范围；行级=可见成员）",
)
def stat_group_owner_rank(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    order_by: str = Query(
        default="new_chat", pattern="^(new_chat|chat_total|new_member|msg|active)$"
    ),
    start_date: Optional[date] = Query(default=None, description="起始日期（含，默认近 30 天）"),
    end_date: Optional[date] = Query(default=None, description="截止日期（含，默认昨日 T-1）"),
    store_dept_id: Optional[int] = Query(default=None, description="门店下钻（本地部门 id；域外返回空数据）"),
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.GroupOwnerRankResponse:
    scope = get_visible_scope(login, db)
    effective_store = _group_store_guard(db, scope, store_dept_id)
    # W40 性能：区间 GROUP BY owner 全量聚合（total count + 排序行），实测冷查 ~1.6s；
    # T-1 数据 → TTL 缓存（分页/排序口径全量进 key，页间切换各自命中）
    cache_key = ("group-owner-rank", db.bind, page, page_size, order_by, start_date,
                 end_date, store_dept_id, *_scope_cache_tail(scope))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    # 默认窗口：近 30 天截止昨日（T-1 口径，同 group-overview/trend）
    end = end_date or (date.today() - timedelta(days=1))
    start = start_date or (end - timedelta(days=29))
    if start > end:
        start = end

    base = _scoped_group_stmt(scope).where(
        WeComGroupStatDaily.stat_date >= start,
        WeComGroupStatDaily.stat_date <= end,
    )
    if effective_store is not None:
        base = base.where(WeComGroupStatDaily.store_dept_id == effective_store)
    else:
        # W40：GROUP BY owner_userid 优化器选 idx_gsd_owner 全索引扫（68 万行，
        # 实测 1.6s）；hint 走 uk_gsd_date_owner 前导 range（实测 0.35s）。
        # 单店模式等值走 idx_gsd_store_date 不受影响（不改 hint）。
        base = base.with_hint(WeComGroupStatDaily, "FORCE INDEX (uk_gsd_date_owner)")

    total = db.execute(
        select(func.count()).select_from(
            select(WeComGroupStatDaily.owner_userid).where(
                base.whereclause
            ).distinct().subquery()
        )
    ).scalar() or 0

    new_chat_sum = func.sum(WeComGroupStatDaily.new_chat_cnt)
    new_member_sum = func.sum(WeComGroupStatDaily.new_member_cnt)
    msg_sum = func.sum(WeComGroupStatDaily.msg_total)
    # 期末快照列：chat_total / chat_has_msg 为「截至当天」累计口径，区间 max 即期末值
    chat_total_max = func.max(WeComGroupStatDaily.chat_total)
    chat_has_msg_max = func.max(WeComGroupStatDaily.chat_has_msg)
    stmt = base.group_by(WeComGroupStatDaily.owner_userid).with_only_columns(
        WeComGroupStatDaily.owner_userid,
        new_chat_sum.label("new_chat_cnt"),
        new_member_sum.label("new_member_cnt"),
        msg_sum.label("msg_total"),
        chat_total_max.label("chat_total"),
        chat_has_msg_max.label("active_chat_cnt"),
        func.max(WeComGroupStatDaily.store_dept_id).label("store_dept_id"),
    )
    if order_by == "chat_total":
        stmt = stmt.order_by(chat_total_max.desc(), WeComGroupStatDaily.owner_userid.asc())
    elif order_by == "new_member":
        stmt = stmt.order_by(new_member_sum.desc(), WeComGroupStatDaily.owner_userid.asc())
    elif order_by == "msg":
        stmt = stmt.order_by(msg_sum.desc(), WeComGroupStatDaily.owner_userid.asc())
    elif order_by == "active":
        stmt = stmt.order_by(chat_has_msg_max.desc(), WeComGroupStatDaily.owner_userid.asc())
    else:
        stmt = stmt.order_by(new_chat_sum.desc(), WeComGroupStatDaily.owner_userid.asc())
    rows = db.execute(stmt.offset((page - 1) * page_size).limit(page_size)).all()

    # 名称批量解析（防 N+1）：群主名（通讯录映射）+ 门店名
    owner_ids = [r[0] for r in rows]
    name_map: Dict[str, str] = {}
    if owner_ids:
        name_map = {
            uid: (name or "")
            for uid, name in db.execute(
                select(WeComMember.wecom_userid, WeComMember.name).where(
                    WeComMember.wecom_userid.in_(owner_ids)
                )
            ).all()
        }
    dept_names = _store_names(db, [r[6] for r in rows])

    items = [
        schemas.GroupOwnerRankItem(
            owner_userid=r[0],
            owner_name=name_map.get(r[0], ""),
            store_name=dept_names.get(r[6], ""),
            chat_total=int(r[4] or 0),
            new_chat_cnt=int(r[1] or 0),
            new_member_cnt=int(r[2] or 0),
            msg_total=int(r[3] or 0),
            active_chat_cnt=int(r[5] or 0),
        )
        for r in rows
    ]
    resp = schemas.GroupOwnerRankResponse(
        total=int(total), page=page, page_size=page_size, items=items
    )
    _cache_put(cache_key, resp)
    return resp
