# -*- coding: utf-8 -*-
"""跨表聚合 KPI 时序快照固化（V1.0 工作台，feat/v1-dashboard-audit）。

核心原则：口径**必须复用** app/routers/stats.py 的既有聚合逻辑（一份口径一份数，
禁止另写一套）。本模块固化的对象是「实时算、历史无法回溯」的**存量**类计数 KPI
（wecom_customer_follow / wecom_group_chat 为当前态 + 软失效，跨天后无从回溯历史值），
每日固化一次形成可回溯时序。

初版仅全司维度（store_dept_id=0），5 项指标；门店维度留 V1.1「门店横比」扩展。

口径对照（均与 stats.py stat_overview/stat_group_overview 全司口径一致）：
- customer_dedup：去重客户数 = COUNT(DISTINCT customer_id) WHERE follow.status=1
  （对应 stat_overview customer_total）
- follow_relation：跟进关系数 = COUNT(*) WHERE follow.status=1
  （对应 stat_overview follow_total，客户×成员关系链，同一客户多成员计多条）
- group_dedup：去重客户群数 = COUNT(*) WHERE group_chat.status=1（uk_chat_id 天然去重）
- member_covered：已覆盖成员数 = COUNT(DISTINCT member_id) WHERE follow.status=1
- loss_daily：当日流失数 = SUM(negative_feedback_cnt) WHERE stat_daily.stat_date=快照日
  （流量类，本身可从 wecom_stat_daily 回溯，固化作交叉验证 + dashboard 直接查）
"""
import logging
from datetime import date

from sqlalchemy import func, select

from app.models import (
    WeComCustomerFollow,
    WeComGroupChat,
    WeComKpiSnapshot,
    WeComStatDaily,
)

logger = logging.getLogger("wecom.sync.kpi_snapshot")

# 快照固化定时任务 id（APScheduler 注册 + SCHEDULED_JOBS_META 一致）
SNAPSHOT_JOB_ID = "kpi_snapshot_daily"

# 指标编码 → 中文名（前端展示字典来源；新增指标同时登记此处）
METRIC_LABELS = {
    "customer_dedup": "去重客户数",
    "follow_relation": "跟进关系数",
    "group_dedup": "去重客户群数",
    "member_covered": "已覆盖成员数",
    "loss_daily": "当日流失数",
}


def _metric_values(db, snapshot_date: date) -> dict:
    """全司维度聚合 5 项 KPI（ALL scope 无行级过滤，口径同 stats.py）。"""
    # 去重客户数 + 跟进关系数：与 stat_overview._load_overview_totals 全司口径一致
    customer_subq = (
        select(WeComCustomerFollow.customer_id)
        .where(WeComCustomerFollow.status == 1)
        .distinct()
        .subquery()
    )
    customer_dedup = db.execute(
        select(func.count()).select_from(customer_subq)
    ).scalar() or 0
    follow_relation = db.execute(
        select(func.count()).select_from(WeComCustomerFollow).where(
            WeComCustomerFollow.status == 1
        )
    ).scalar() or 0

    # 去重客户群数：wecom_group_chat 当前有效群（uk_chat_id 唯一，天然去重）
    group_dedup = db.execute(
        select(func.count()).select_from(WeComGroupChat).where(
            WeComGroupChat.status == 1
        )
    ).scalar() or 0

    # 已覆盖成员数：有有效跟进关系的去重跟进成员（member_id 冗余 wecom_member.id）
    member_covered = db.execute(
        select(func.count(func.distinct(WeComCustomerFollow.member_id))).where(
            WeComCustomerFollow.status == 1
        )
    ).scalar() or 0

    # 当日流失：stat_date 当天 negative_feedback_cnt 全司合计（次日官方才出数，
    # 定时 06:00 固化 T-1 时已落库）
    loss_daily = db.execute(
        select(func.coalesce(func.sum(WeComStatDaily.negative_feedback_cnt), 0)).where(
            WeComStatDaily.stat_date == snapshot_date
        )
    ).scalar() or 0

    return {
        "customer_dedup": int(customer_dedup),
        "follow_relation": int(follow_relation),
        "group_dedup": int(group_dedup),
        "member_covered": int(member_covered),
        "loss_daily": int(loss_daily),
    }


def _upsert(db, snapshot_date: date, values: dict, operator: str) -> int:
    """upsert 固化（唯一键 metric+stat_date+store_dept_id，覆盖不新增）。返回新建行数。"""
    inserted = 0
    for metric, value in values.items():
        existing = db.execute(
            select(WeComKpiSnapshot).where(
                WeComKpiSnapshot.metric == metric,
                WeComKpiSnapshot.stat_date == snapshot_date,
                WeComKpiSnapshot.store_dept_id == 0,
            )
        ).scalar_one_or_none()
        if existing is not None:
            existing.value = value
            existing.updater = operator
        else:
            db.add(
                WeComKpiSnapshot(
                    metric=metric,
                    stat_date=snapshot_date,
                    store_dept_id=0,
                    value=value,
                    creator=operator,
                    updater=operator,
                )
            )
            inserted += 1
    db.commit()
    return inserted


def build_kpi_snapshot(db, snapshot_date: date, operator: str = "system") -> dict:
    """聚合并固化全司 KPI 快照（幂等：同日重复固化 upsert 覆盖不新增）。

    - db：外部注入的 session（调用方负责 close；函数内部 commit）
    - snapshot_date：统计日（定时 job 传 T-1；手动触发默认 T-1，可传历史日补数）
    - 返回 {stat_date, inserted, metrics}
    """
    values = _metric_values(db, snapshot_date)
    inserted = _upsert(db, snapshot_date, values, operator)
    logger.info(
        "KPI 快照固化完成 date=%s inserted=%s metrics=%s",
        snapshot_date, inserted, values,
    )
    return {"stat_date": str(snapshot_date), "inserted": inserted, "metrics": values}