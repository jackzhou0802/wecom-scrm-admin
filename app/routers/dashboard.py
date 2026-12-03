# -*- coding: utf-8 -*-
"""工作台首页聚合接口（feat/v1-dashboard-audit）。

首页 KPI 优先读 wecom_kpi_snapshot（每日 06:00 固化，避免首页跑 60 万行 DISTINCT
重查询拖全库）；未处理预警聚合「朋友圈 + 操作预警」两套体系 top10；任务健康度读
wecom_sync_task。口径一律复用既有聚合（快照口径见 app/sync/kpi_snapshot.py，与
stats.py 全司口径一致，禁止另写）。
"""
from datetime import date, datetime, time

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import schemas
from app.db import get_db
from app.models import (
    WeComAlertRecord,
    WeComKpiSnapshot,
    WeComMomentAlert,
    WeComOperLogAlert,
    WeComSyncTask,
)
from app.rbac import PERM_STAT_READ, LoginUser, require_perm
from app.sync.kpi_snapshot import METRIC_LABELS

router = APIRouter(prefix="/api/v1/wecom/dashboard", tags=["工作台首页"])


@router.get(
    "/summary",
    response_model=schemas.DashboardSummaryResponse,
    summary="工作台首页聚合（KPI 快照 + 未处理预警 + 任务健康）",
)
def dashboard_summary(
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.DashboardSummaryResponse:
    # 1. KPI：读 wecom_kpi_snapshot 最新统计日（store_dept_id=0 全司）；无快照 → 空数组
    latest_date = db.execute(
        select(func.max(WeComKpiSnapshot.stat_date)).where(
            WeComKpiSnapshot.store_dept_id == 0
        )
    ).scalar()
    kpis: list = []
    if latest_date is not None:
        rows = db.execute(
            select(WeComKpiSnapshot).where(
                WeComKpiSnapshot.stat_date == latest_date,
                WeComKpiSnapshot.store_dept_id == 0,
            )
        ).scalars().all()
        order = list(METRIC_LABELS.keys())
        rows = sorted(rows, key=lambda r: order.index(r.metric) if r.metric in order else 999)
        kpis = [
            schemas.DashboardKpi(
                key=r.metric, label=METRIC_LABELS.get(r.metric, r.metric), value=int(r.value)
            )
            for r in rows
        ]

    # 2. 未处置预警（V1.05 FR-ALERT-001：pending/claimed；W8 + 朋友圈 + 操作预警三源）
    # 行级口径：首页为总部视角聚合，沿用 M2 既有口径（不做行级收敛，明细页各自行级）
    alerts: list = []
    for rn, ad, ct in db.execute(
        select(WeComMomentAlert.rule_name, WeComMomentAlert.alert_date, WeComMomentAlert.create_time)
        .where(WeComMomentAlert.status.in_([0, 3]))
        .order_by(WeComMomentAlert.create_time.desc())
        .limit(10)
    ).all():
        alerts.append(schemas.DashboardAlertItem(
            source="moment", level="mid", title=rn, alert_date=ad, created_time=ct,
        ))
    for rc, lv, od, ct in db.execute(
        select(WeComOperLogAlert.rule_code, WeComOperLogAlert.level,
               WeComOperLogAlert.oper_date, WeComOperLogAlert.create_time)
        .where(WeComOperLogAlert.status.in_(["pending", "claimed"]))
        .order_by(WeComOperLogAlert.create_time.desc())
        .limit(10)
    ).all():
        alerts.append(schemas.DashboardAlertItem(
            source="operlog", level=lv, title="成员操作异常",
            alert_date=od, created_time=ct,
        ))
    for rn, ad, ct in db.execute(
        select(WeComAlertRecord.rule_name, WeComAlertRecord.hit_date, WeComAlertRecord.create_time)
        .where(WeComAlertRecord.deleted == 0, WeComAlertRecord.status.in_([0, 3]))
        .order_by(WeComAlertRecord.create_time.desc())
        .limit(10)
    ).all():
        alerts.append(schemas.DashboardAlertItem(
            source="w8", level="mid", title=rn, alert_date=ad, created_time=ct,
        ))
    alerts.sort(key=lambda a: a.created_time or datetime.min, reverse=True)
    alerts = alerts[:10]
    # 未处置总数（pending/claimed 三源合计，独立小查询避免 top10 截断失真）
    pending_total = (
        db.execute(
            select(func.count()).select_from(WeComMomentAlert)
            .where(WeComMomentAlert.status.in_([0, 3]))
        ).scalar() or 0
    ) + (
        db.execute(
            select(func.count()).select_from(WeComOperLogAlert)
            .where(WeComOperLogAlert.status.in_(["pending", "claimed"]))
        ).scalar() or 0
    ) + (
        db.execute(
            select(func.count()).select_from(WeComAlertRecord)
            .where(WeComAlertRecord.deleted == 0, WeComAlertRecord.status.in_([0, 3]))
        ).scalar() or 0
    )

    # 3. 任务健康度
    today_start = datetime.combine(date.today(), time.min)
    failed_today = db.execute(
        select(func.count()).select_from(WeComSyncTask).where(
            WeComSyncTask.status == "failed",
            WeComSyncTask.start_time >= today_start,
        )
    ).scalar() or 0
    # V1.05 FR-OPS-002：部分失败黄色档（partial，不触发失败告警）
    partial_today = db.execute(
        select(func.count()).select_from(WeComSyncTask).where(
            WeComSyncTask.status == "partial",
            WeComSyncTask.start_time >= today_start,
        )
    ).scalar() or 0
    running = db.execute(
        select(func.count()).select_from(WeComSyncTask).where(
            WeComSyncTask.status == "running"
        )
    ).scalar() or 0
    last_success = db.execute(
        select(func.max(WeComSyncTask.end_time)).where(WeComSyncTask.status == "success")
    ).scalar()

    return schemas.DashboardSummaryResponse(
        snapshot_date=str(latest_date) if latest_date else None,
        kpis=kpis,
        alerts=alerts,
        alert_pending_total=int(pending_total),
        task_health=schemas.DashboardTaskHealth(
            failed_today=int(failed_today),
            partial_today=int(partial_today),
            running=int(running),
            last_success_time=last_success,
        ),
    )