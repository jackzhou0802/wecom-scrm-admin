# -*- coding: utf-8 -*-
"""朋友圈预警引擎 + 任务门店关联解析（feat/moment-store-daily，2026-11-30 完整口径）。

口径来源：WorkBuddy「朋友圈日报每日刷新与大屏更新」定时任务的 warn_calc.py 三条
简单可解释规则；数据源 = 门店日报表 wecom_moment_store_daily（app/sync/
moment_display.py 五阶段拉取产物，完整口径，数值可直接对照参考任务/智能表格）：

- 送达率偏低 deliver_rate_low：企业发表条数(曝光)>0 且 可见>0 且
  送达/可见 × 100 < 警戒线（默认 70%，env 可调）。纯个人发表日不触发
  （2026-11-30 用户裁决，warn_calc.py:85 同口径）
- 触达骤降 reach_drop：当日可见 ≤ 前 7 个有数据日均值 × 40%（跌幅超 60%），
  且均值 ≥ drop_baseline（默认 100）；**均值剔除 0 值日**（warn_calc.py:69
  同口径，2026-11-30 用户裁决）；「前 7 日」= 该店前 7 个有数据的日期
- 触达大增 reach_spike：当日可见 ≥ 前 7 日均值 × 4（涨超 300%），
  且均值 ≥ spike_baseline（默认 1000）

- 大增与骤降互斥（大增优先，elif；warn_calc 同结构）；送达率偏低可与任一叠加
- 历史遗留：publish_low（代理口径任务发表率偏低，76ed252）规则名保留用于展示
  存量记录，评估引擎已不再产出（升级为完整口径后由 deliver_rate_low 替代）

门店归属：成员沿部门树上溯最近 is_store=1 节点（与 groups._member_store_depts
客户列表口径一致）；门店日报表本身已按门店聚合（未归属成员不落表）。

评估入口：
- 定时：每日 08:50 先拉门店日报（T-1）→ 紧接评估 [T-2, T-1]（同一任务顺序执行）
- 手动：POST /api/v1/wecom/moments/evaluate-alerts（创建权限）
- 去重：同 (rule_code, alert_date, store_dept_id, moment_task_id) 只一条
  （先查后插 + uk_malert_rule_date_store_task 唯一约束兜底；首评固化，
  重跑不覆盖已有记录 → 不重复推送）

门店关联表（wecom_moment_task_store）：创建任务时按 sender_userids 解析写入
（先删后插，幂等）；bootstrap_moment_store_backfill 启动幂等回填存量。
"""
import logging
import os
from collections import defaultdict
from datetime import date, timedelta
from typing import Dict, List, Optional, Set

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    WeComDepartment,
    WeComMember,
    WeComMemberDept,
    WeComMomentAlert,
    WeComMomentStoreDaily,
    WeComMomentTask,
    WeComMomentTaskStore,
)

logger = logging.getLogger("wecom.moment_alerts")

# ---------------------------------------------------------------------------
# 规则常量与阈值（env 可调；口径注释见模块 docstring）
# ---------------------------------------------------------------------------
RULE_DELIVER_RATE_LOW = "deliver_rate_low"
RULE_PUBLISH_LOW = "publish_low"      # 历史遗留（76ed252 代理口径），仅展示存量记录
RULE_REACH_DROP = "reach_drop"
RULE_REACH_SPIKE = "reach_spike"
# 2026-12-04 新增（feat/alert-board-v2 契约规则 9）：门店连续 >N 天无企业朋友圈任务
RULE_NO_PUBLISH = "no_publish"

RULE_NAMES = {
    RULE_DELIVER_RATE_LOW: "送达率偏低",
    RULE_PUBLISH_LOW: "发表率偏低",
    RULE_REACH_DROP: "触达骤降",
    RULE_REACH_SPIKE: "触达大增",
    RULE_NO_PUBLISH: "企业朋友圈断更",
}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


# 送达率偏低警戒线（%）：送达/可见 × 100 < 该值触发。
# 2026-12-04 契约规则 6：默认由 70 调整为 80（实证 38 天：<70% 仅命中 4 条形同虚设，
# <80% 命中 43 条约每天 1 条）。**沿用现有 env 名**，避免破坏线上已显式设置的配置。
PUBLISH_RATE_LIMIT = _env_float("SCRM_MOMENT_ALERT_PUBLISH_RATE", "80")
# 历史遗留（76ed252 代理口径 publish_low 用），完整口径评估不再使用，保留防测试引用
PUBLISH_MIN_SENDERS = _env_int("SCRM_MOMENT_ALERT_PUBLISH_MIN_SENDERS", 1)
# 触达骤降：跌幅阈值（当日 ≤ 前7日均值 × DROP_RATIO/100）与基准门槛（均值 ≥ 该值才评估）
REACH_DROP_RATIO = _env_float("SCRM_MOMENT_ALERT_REACH_DROP_RATIO", "40")
REACH_DROP_BASELINE = _env_int("SCRM_MOMENT_ALERT_REACH_DROP_BASELINE", 100)
# 触达大增：涨幅阈值（当日 ≥ 前7日均值 × SPIKE_RATIO/100）与基准门槛
REACH_SPIKE_RATIO = _env_float("SCRM_MOMENT_ALERT_REACH_SPIKE_RATIO", "400")
REACH_SPIKE_BASELINE = _env_int("SCRM_MOMENT_ALERT_REACH_SPIKE_BASELINE", 1000)
# 基准窗口：前 N 个有数据日（对齐参考任务「前 7 日均值」）与回看窗口天数
BASELINE_DAYS = _env_int("SCRM_MOMENT_ALERT_BASELINE_DAYS", 7)
LOOKBACK_DAYS = _env_int("SCRM_MOMENT_ALERT_LOOKBACK_DAYS", 30)
# 2026-12-04 契约规则 7：触达骤降必须「当日有企业任务（corp_cnt>0）」才评估。
# 实证根因：原口径 38 天命中 86 条（每天 2.3 条）噪音大，多数日子 corp_cnt=0
# （当天没发企业任务、只有个人发表），属运营节奏而非异常。
REACH_DROP_REQUIRE_CORP = _env_int("SCRM_MOMENT_ALERT_REACH_DROP_REQUIRE_CORP", 1)
# 2026-12-04 契约规则 9：连续 >N 天无企业朋友圈任务即预警（默认 3）。
# 用户明确裁决：**不加**「近 90 天活跃」前提、**不过滤**周末节假日。
# 已知副作用：从不发圈的门店会持续报警（做成开关，需要时再打开）。
NO_PUBLISH_DAYS = _env_int("SCRM_MOMENT_ALERT_NO_PUBLISH_DAYS", 3)
NO_PUBLISH_REQUIRE_ACTIVE = _env_int("SCRM_MOMENT_ALERT_NOPUBLISH_REQUIRE_ACTIVE", 0)
NO_PUBLISH_ACTIVE_DAYS = _env_int("SCRM_MOMENT_ALERT_NOPUBLISH_ACTIVE_DAYS", 90)


# ---------------------------------------------------------------------------
# 门店归属解析（口径同 groups._member_store_depts：成员部门树上溯最近 is_store=1）
# ---------------------------------------------------------------------------
def _dept_graph(db: Session) -> Dict[int, dict]:
    """本地部门图 {id: {parent, is_store, label}}（一次全量，量级 = 部门数）。"""
    rows = db.execute(
        select(
            WeComDepartment.id,
            WeComDepartment.parent_id,
            WeComDepartment.is_store,
            WeComDepartment.name,
            WeComDepartment.store_name,
        )
    ).all()
    graph: Dict[int, dict] = {}
    for rid, parent_id, is_store, name, store_name in rows:
        graph[rid] = {
            "parent": parent_id,
            "is_store": bool(is_store),
            "label": store_name or name or "",
        }
    return graph


def _upsert_store(graph: Dict[int, dict], dept_id: Optional[int], seen: Set[int],
                  found: Dict[int, str]) -> None:
    """单个归属部门沿 parent 上溯到最近的 is_store=1 节点（防环 seen）。"""
    current = dept_id
    while current is not None and current in graph and current not in seen:
        seen.add(current)
        node = graph[current]
        if node["is_store"]:
            found[current] = node["label"]
            return
        current = node["parent"]


def _user_store_map(db: Session, userids: List[str]) -> Dict[str, Dict[int, str]]:
    """企微 userid → {门店本地 dept_id: 门店名}（批量两次查询，防 N+1）。"""
    ids = [u for u in (userids or []) if u]
    if not ids:
        return {}
    member_rows = db.execute(
        select(WeComMember.id, WeComMember.wecom_userid).where(
            WeComMember.wecom_userid.in_(ids)
        )
    ).all()
    if not member_rows:
        return {}
    graph = _dept_graph(db)
    mid2uid = {mid: uid for mid, uid in member_rows}
    pairs = db.execute(
        select(WeComMemberDept.member_id, WeComMemberDept.department_id).where(
            WeComMemberDept.member_id.in_(list(mid2uid))
        )
    ).all()
    result: Dict[str, Dict[int, str]] = {}
    for mid, dept_id in pairs:
        uid = mid2uid.get(mid)
        if uid is None:
            continue
        found = result.setdefault(uid, {})
        _upsert_store(graph, dept_id, set(), found)
    return result


def resolve_store_ids(db: Session, sender_userids: List[str]) -> Set[int]:
    """执行成员 userid 列表 → 门店本地 dept_id 集合（任一成员命中即计入）。"""
    stores: Set[int] = set()
    for uid_stores in _user_store_map(db, sender_userids).values():
        stores.update(uid_stores)
    return stores


def sync_task_stores(db: Session, task: WeComMomentTask) -> List[int]:
    """重建任务门店关联行（先删后插幂等；创建任务/存量回填共用）。返回门店 id 集合。"""
    import json as _json

    sender_userids: List[str] = []
    try:
        data = _json.loads(task.sender_userids or "[]")
        if isinstance(data, list):
            sender_userids = [str(x) for x in data if x]
    except (TypeError, ValueError):
        pass
    store_ids = resolve_store_ids(db, sender_userids)
    db.execute(
        WeComMomentTaskStore.__table__.delete().where(
            WeComMomentTaskStore.moment_task_id == task.id
        )
    )
    for sid in sorted(store_ids):
        db.add(WeComMomentTaskStore(moment_task_id=task.id, store_dept_id=sid))
    return store_ids


def bootstrap_moment_store_backfill() -> None:
    """启动引导：为「无门店行」的存量任务补门店关联（幂等，绝不阻断启动）。

    只补缺失（不删已有行）；随部门树/成员归属变化，后续新任务由创建路径维护，
    存量任务如需重算可删行后重启（或由列表接口的回填开关触发）。
    """
    try:
        from app.db import SessionLocal

        db = SessionLocal()
        try:
            rows = db.execute(
                select(WeComMomentTask).where(
                    WeComMomentTask.deleted == 0,
                    ~WeComMomentTask.id.in_(
                        select(WeComMomentTaskStore.moment_task_id)
                    ),
                )
            ).scalars().all()
            if not rows:
                return
            filled = 0
            for task in rows:
                if sync_task_stores(db, task):
                    filled += 1
            db.commit()
            logger.info("朋友圈任务门店关联回填完成：补 %s/%s 个任务", filled, len(rows))
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        logger.exception("朋友圈任务门店关联回填异常（不阻断启动）")


# ---------------------------------------------------------------------------
# 预警评估引擎（口径对齐参考任务 warn_calc.py；去重口径同 W8 预警引擎）
# ---------------------------------------------------------------------------
def _alert_exists(db: Session, rule_code: str, alert_date: date,
                  store_dept_id: int, moment_task_id: int) -> bool:
    """同规则同日同维度去重（先查后插；唯一约束 uk_malert_rule_date_store_task 兜底）。"""
    return db.execute(
        select(WeComMomentAlert.id).where(
            WeComMomentAlert.rule_code == rule_code,
            WeComMomentAlert.alert_date == alert_date,
            WeComMomentAlert.store_dept_id == store_dept_id,
            WeComMomentAlert.moment_task_id == moment_task_id,
        )
    ).scalar_one_or_none() is not None


def _add_alert(db: Session, **kwargs) -> bool:
    """写一条预警记录（已存在 → False 不覆盖；唯一约束兜底并发）。

    V1.05 FR-ALERT-001：已 resolved/ignored 的同键记录再命中 → 重置 pending
    并清处置留痕（视为新待办，PRD §3.4 不允许重开语义）。
    """
    exists_id = db.execute(
        select(WeComMomentAlert.id).where(
            WeComMomentAlert.rule_code == kwargs["rule_code"],
            WeComMomentAlert.alert_date == kwargs["alert_date"],
            WeComMomentAlert.store_dept_id == kwargs["store_dept_id"],
            WeComMomentAlert.moment_task_id == kwargs["moment_task_id"],
        )
    ).scalar_one_or_none()
    if exists_id is not None:
        from app.alert_disposition import reset_pending

        rec = db.get(WeComMomentAlert, exists_id)
        if rec is not None and reset_pending(rec, "moment"):
            db.add(rec)
        return False
    db.add(WeComMomentAlert(
        rule_code=kwargs["rule_code"],
        rule_name=RULE_NAMES[kwargs["rule_code"]],
        alert_date=kwargs["alert_date"],
        store_dept_id=kwargs["store_dept_id"],
        store_name=kwargs.get("store_name") or "",
        moment_task_id=kwargs["moment_task_id"],
        task_name=kwargs.get("task_name") or "",
        hit_value=int(kwargs["hit_value"]),
        baseline_value=kwargs.get("baseline_value"),
        detail=kwargs["detail"],
        status=0,
    ))
    return True


def evaluate_moment_alerts(db: Session, dates: Optional[List[date]] = None) -> Dict[str, int]:
    """对给定数据日期（默认 [T-2, T-1]）执行评估。返回 {"created": N, "dates": "..."}。

    单日评估失败不影响其余日期（口径同 W8：单规则失败不影响其余规则）。
    """
    if dates is None:
        today = date.today()
        dates = [today - timedelta(days=2), today - timedelta(days=1)]
    created_total = 0
    for d in dates:
        try:
            created_total += _evaluate_one_day(db, d)
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("朋友圈预警评估异常 date=%s", d)
    return {"created": created_total, "dates": ",".join(str(d) for d in dates)}


def _store_labels(db: Session, store_ids: List[int]) -> Dict[int, str]:
    """门店本地 dept_id → 门店名快照（store_name 优先回退 name；一次批量查询）。"""
    ids = [s for s in (store_ids or []) if s]
    if not ids:
        return {}
    rows = db.execute(
        select(WeComDepartment.id, WeComDepartment.name, WeComDepartment.store_name)
        .where(WeComDepartment.id.in_(ids))
    ).all()
    return {rid: (store_name or name or "") for rid, name, store_name in rows}


def _evaluate_one_day(db: Session, d: date) -> int:
    """单日评估（完整口径，数据源 = 门店日报表 wecom_moment_store_daily）。

    三规则（口径见模块 docstring，warn_calc.py 对齐 + 2026-11-30 用户裁决）：
    - deliver_rate_low：企业曝光>0 且 可见>0 且 送达率 < 70%
    - reach_spike / reach_drop：当日可见 vs 前 7 个有数据日（剔除 0 值日）均值，
      大增优先、互斥（elif），基准门槛后评估
    - 送达率偏低可与骤降/大增叠加（同日同店可产出两条不同规则记录，去重键含 rule_code）
    """
    window_start = d - timedelta(days=LOOKBACK_DAYS)
    rows = db.execute(
        select(WeComMomentStoreDaily).where(
            WeComMomentStoreDaily.stat_date >= window_start,
            WeComMomentStoreDaily.stat_date <= d,
        )
    ).scalars().all()
    by_store: Dict[int, List[WeComMomentStoreDaily]] = {}
    for r in rows:
        by_store.setdefault(r.store_dept_id, []).append(r)
    if not any(r.stat_date == d for items in by_store.values() for r in items):
        return 0
    labels = _store_labels(db, list(by_store))

    created = 0
    for sid, items in by_store.items():
        today_row = next((r for r in items if r.stat_date == d), None)
        if today_row is None:
            continue
        vis = int(today_row.visible_cnt or 0)
        store_name = labels.get(sid, "")
        # 前 N 个有数据日均值：剔除 0 值日（2026-11-30 裁决，warn_calc.py:69 同口径）
        prev = [int(r.visible_cnt or 0) for r in sorted(items, key=lambda x: x.stat_date)
                if r.stat_date < d and (r.visible_cnt or 0) > 0][-BASELINE_DAYS:]
        if prev:
            avg = sum(prev) / len(prev)
            # 触达大增（优先，互斥 elif——warn_calc 同结构）
            if avg >= REACH_SPIKE_BASELINE and vis >= avg * (REACH_SPIKE_RATIO / 100):
                if _add_alert(
                    db,
                    rule_code=RULE_REACH_SPIKE,
                    alert_date=d,
                    store_dept_id=sid,
                    store_name=store_name,
                    moment_task_id=0,      # 门店级哨兵
                    hit_value=vis,
                    baseline_value=int(round(avg)),
                    detail=(
                        f"门店「{store_name or sid}」当日客户可见 {vis:,} 人次，"
                        f"达到前 {len(prev)} 个有数据日均值 {avg:,.0f} 的 "
                        f"{vis / avg:.1f} 倍（涨幅超 {REACH_SPIKE_RATIO - 100:g}%），出现集中投放"
                    ),
                ):
                    created += 1
            # 触达骤降
            # 2026-12-04 契约规则 7：必须当日有企业任务（corp_cnt>0）才评估——
            # 「今天没安排投放」属运营节奏，不是异常（实证：原口径 38 天命中 86 条噪音大）
            elif (
                avg >= REACH_DROP_BASELINE
                and vis <= avg * (REACH_DROP_RATIO / 100)
                and (not REACH_DROP_REQUIRE_CORP or int(today_row.corp_cnt or 0) > 0)
            ):
                if _add_alert(
                    db,
                    rule_code=RULE_REACH_DROP,
                    alert_date=d,
                    store_dept_id=sid,
                    store_name=store_name,
                    moment_task_id=0,
                    hit_value=vis,
                    baseline_value=int(round(avg)),
                    detail=(
                        f"门店「{store_name or sid}」当日客户可见 {vis:,} 人次，"
                        f"仅为前 {len(prev)} 个有数据日均值 {avg:,.0f} 的 "
                        f"{vis / avg * 100:.0f}%（跌幅超 {100 - REACH_DROP_RATIO:g}%），"
                        f"通常为当日无企业任务或投放暂停"
                    ),
                ):
                    created += 1
        # 送达率偏低（可与大增/骤降叠加）：企业曝光>0 且 可见>0（2026-11-30 裁决）
        corp_cnt = int(today_row.corp_cnt or 0)
        delivered = int(today_row.delivered_cnt or 0)
        if corp_cnt > 0 and vis > 0:
            rate = delivered / vis * 100
            if rate < PUBLISH_RATE_LIMIT:
                if _add_alert(
                    db,
                    rule_code=RULE_DELIVER_RATE_LOW,
                    alert_date=d,
                    store_dept_id=sid,
                    store_name=store_name,
                    moment_task_id=0,
                    hit_value=delivered,
                    baseline_value=vis,
                    detail=(
                        f"门店「{store_name or sid}」企业任务曝光 {corp_cnt} 条（成员×任务），"
                        f"送达率仅 {rate:.1f}%（低于 {PUBLISH_RATE_LIMIT:g}% 警戒线），"
                        f"{delivered:,}/{vis:,} 人次送达，常见原因：客户删除好友/设置屏蔽，"
                        f"或可见范围圈定过大"
                    ),
                ):
                    created += 1

    # -----------------------------------------------------------------------
    # 规则 9：企业朋友圈断更（2026-12-04 契约新增）
    # 口径：门店连续 >NO_PUBLISH_DAYS 天无企业任务（corp_cnt=0 或该日无记录）→ 预警。
    # 用户明确裁决：**不加**「近 90 天活跃」前提、**不过滤**周末节假日。
    # 断更天数写 hit_value，baseline_value 存最近一次有企业任务的日期（YYYYMMDD 整数）。
    # -----------------------------------------------------------------------
    created += _evaluate_no_publish(db, d, labels)
    return created


def _evaluate_no_publish(
    db: Session, d: date, labels: Dict[int, str]
) -> int:
    """规则 9：逐店统计「距最近一次有企业任务（corp_cnt>0）的天数」。

    数据源 = wecom_moment_store_daily。corp_cnt=0 **或**该日无记录都算「无企业任务」。
    NO_PUBLISH_REQUIRE_ACTIVE=1 时只对近 NO_PUBLISH_ACTIVE_DAYS 天活跃过的门店生效
    （默认关闭——用户裁决不加活跃前提；开关保留以备噪音治理）。
    """
    window_start = d - timedelta(days=max(NO_PUBLISH_ACTIVE_DAYS, LOOKBACK_DAYS))
    rows = db.execute(
        select(
            WeComMomentStoreDaily.store_dept_id,
            WeComMomentStoreDaily.stat_date,
            WeComMomentStoreDaily.corp_cnt,
        ).where(
            WeComMomentStoreDaily.stat_date >= window_start,
            WeComMomentStoreDaily.stat_date <= d,
        )
    ).all()
    if not rows:
        return 0

    # store → [(date, corp_cnt)]，按日期升序
    by_store: Dict[int, List[tuple]] = defaultdict(list)
    for sid, sdate, corp in rows:
        by_store[int(sid)].append((sdate, int(corp or 0)))

    created = 0
    for sid, items in by_store.items():
        items.sort(key=lambda t: t[0])
        # 当日若本身有企业任务 → 未断更，跳过
        today = next((c for dt, c in items if dt == d), 0)
        if today > 0:
            continue
        # 最近一次 corp_cnt>0 的日期
        last_active = next(
            (dt for dt, c in reversed(items) if c > 0), None
        )
        if last_active is None:
            # 窗口内从未发过企业任务
            if NO_PUBLISH_REQUIRE_ACTIVE:
                continue   # 开关打开时：从不发圈的店不报警
            # 开关关闭（默认）：以窗口起点为参照，断更天数 = 窗口跨度
            gap = (d - items[0][0]).days
            base_date = items[0][0]
        else:
            gap = (d - last_active).days
            base_date = last_active

        if gap <= NO_PUBLISH_DAYS:
            continue

        store_name = labels.get(sid, "")
        if _add_alert(
            db,
            rule_code=RULE_NO_PUBLISH,
            alert_date=d,
            store_dept_id=sid,
            store_name=store_name,
            moment_task_id=0,
            hit_value=gap,
            baseline_value=int(base_date.strftime("%Y%m%d")),
            detail=(
                f"门店「{store_name or sid}」已连续 {gap} 天无企业朋友圈任务"
                f"（最近一次有企业任务：{base_date.isoformat()}，"
                f"超过 {NO_PUBLISH_DAYS} 天警戒线）"
            ),
        ):
            created += 1
    return created


# 定时任务描述（scheduler.py 引用）
MOMENT_ALERT_JOB_ID = "moment_alert_daily"
MOMENT_ALERT_HOUR = _env_int("SCRM_MOMENT_ALERT_HOUR", 8)
MOMENT_ALERT_MINUTE = _env_int("SCRM_MOMENT_ALERT_MINUTE", 50)
