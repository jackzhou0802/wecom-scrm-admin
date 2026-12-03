# -*- coding: utf-8 -*-
"""数据质量监控页聚合接口（V1.05 FR-DQ-001，feat/dq-page）。

一页五块（PRD §五），定位为系统管理岗的「数据可信度仪表盘」：
① 客户归属率：wecom_customer status=1 / 全部；未归属（跟进关系全部解除）客户
   不参与统计看板口径，为当前统计盲区，本页单独计数可见。
② 同步任务健康：复用 SCHEDULED_JOBS_META 注册清单（与 GET /sync/scheduled-jobs
   同源，禁止另写一份任务清单），逐任务给最近运行状态 + 近 7 天成败与成功率。
③ KPI 快照覆盖：wecom_kpi_snapshot 全司维度（store_dept_id=0）按日覆盖，
   与 FR-SNAP-001 每日 06:00 固化联动。
④ 全量任务完成度：contact/customer/group/tag 四类全量任务最近一次手动运行状态
   （如客户群全量 #331 未重跑一目了然）。
⑤ 关键字段缺失率：初版三项占位（客户昵称/企微备注/标签），字段清单待 TBD-05 拍板。

边界：只展示与计数，不做自动修复；复用现有 wecom:stat:read 权限（只读统计域），
不新增权限点。
"""
from datetime import date, datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import schemas
from app.db import get_db
from app.models import (
    WeComCustomer,
    WeComCustomerFollow,
    WeComKpiSnapshot,
    WeComMomentStoreDailyTask,
    WeComSyncTask,
)
from app.rbac import PERM_STAT_READ, LoginUser, require_perm
from app.sync.scheduler import SCHEDULED_JOBS_META

router = APIRouter(prefix="/api/v1/wecom/data-quality", tags=["数据质量"])

# ④ 全量任务 task_type → 可读名称（2026-12-01 实测线上取值：客户群全量=groups、
# 客户全量=customer_init，均 manual 触发；与 wecom_sync_task.task_type 既有取值对齐）
FULL_TASK_LABELS = {
    "contact": "通讯录全量",
    "customer_init": "客户全量",
    "groups": "客户群全量",
    "tags": "标签库全量",
}

_SNAPSHOT_MISSING_CAP = 15   # 缺失日期列表最多返回 15 个（合计数不受限）
_HEALTH_WINDOW_DAYS = 7


def _attribution(db: Session) -> schemas.DQAttribution:
    """① 客户归属率：wecom_customer 按 deleted=0 统计，status=1 视为已归属。"""
    total = db.execute(
        select(func.count()).select_from(WeComCustomer).where(WeComCustomer.deleted == 0)
    ).scalar() or 0
    active = db.execute(
        select(func.count()).select_from(WeComCustomer).where(
            WeComCustomer.deleted == 0, WeComCustomer.status == 1
        )
    ).scalar() or 0
    follow_active = db.execute(
        select(func.count()).select_from(WeComCustomerFollow).where(
            WeComCustomerFollow.status == 1
        )
    ).scalar() or 0
    rate: Optional[float] = round(active * 100.0 / total, 2) if total > 0 else None
    return schemas.DQAttribution(
        customer_total=int(total),
        customer_active=int(active),
        customer_inactive=int(total - active),
        attribution_rate=rate,
        follow_active=int(follow_active),
        note="归属=仍有有效跟进关系；未归属客户不参与统计看板口径（当前统计盲区），本页单独计数可见",
    )


def _sync_health(db: Session) -> List[schemas.DQSyncHealthItem]:
    """② 同步任务健康：清单复用 SCHEDULED_JOBS_META；近 7 天成败按窗口统计。

    last_task_source 分三路（与 GET /sync/scheduled-jobs 同口径）：
    - sync：按 task_type 查 wecom_sync_task
    - snapshot：以 wecom_kpi_snapshot 最新固化行推断（status 归一 success）
    - moment：查朋友圈门店日报台账 wecom_moment_store_daily_task
    """
    window_start = datetime.now() - timedelta(days=_HEALTH_WINDOW_DAYS)
    items: List[schemas.DQSyncHealthItem] = []
    for meta in SCHEDULED_JOBS_META:
        total_7d = success_7d = fail_7d = 0
        last_id: Optional[int] = None
        last_status: Optional[str] = None
        last_run: Optional[datetime] = None
        last_success: Optional[datetime] = None

        if meta["last_task_source"] == "snapshot":
            latest = db.execute(
                select(WeComKpiSnapshot.stat_date, WeComKpiSnapshot.create_time)
                .where(WeComKpiSnapshot.store_dept_id == 0)
                .order_by(WeComKpiSnapshot.stat_date.desc(), WeComKpiSnapshot.create_time.desc())
                .limit(1)
            ).first()
            if latest is not None:
                stat_date, create_time = latest
                rows = db.execute(
                    select(func.count()).select_from(WeComKpiSnapshot).where(
                        WeComKpiSnapshot.stat_date == stat_date,
                        WeComKpiSnapshot.store_dept_id == 0,
                    )
                ).scalar() or 0
                last_status, last_run = "success", create_time
                # 近 7 天覆盖：按 create_time 落在窗口内的固化日数
                total_7d = success_7d = db.execute(
                    select(func.count(func.distinct(WeComKpiSnapshot.stat_date))).where(
                        WeComKpiSnapshot.store_dept_id == 0,
                        WeComKpiSnapshot.create_time >= window_start,
                    )
                ).scalar() or 0
        elif meta["last_task_source"] == "moment":
            last = db.execute(
                select(WeComMomentStoreDailyTask)
                .order_by(WeComMomentStoreDailyTask.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if last is not None:
                last_id, last_status, last_run = last.id, last.status, last.start_time
                total_7d = db.execute(
                    select(func.count()).select_from(WeComMomentStoreDailyTask).where(
                        WeComMomentStoreDailyTask.start_time >= window_start
                    )
                ).scalar() or 0
                success_7d = db.execute(
                    select(func.count()).select_from(WeComMomentStoreDailyTask).where(
                        WeComMomentStoreDailyTask.start_time >= window_start,
                        WeComMomentStoreDailyTask.status == "success",
                    )
                ).scalar() or 0
                fail_7d = max(total_7d - success_7d, 0)
                last_success = db.execute(
                    select(func.max(WeComMomentStoreDailyTask.end_time)).where(
                        WeComMomentStoreDailyTask.status == "success"
                    )
                ).scalar()
        else:
            last = db.execute(
                select(WeComSyncTask)
                .where(WeComSyncTask.task_type == meta["task_type"])
                .order_by(WeComSyncTask.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if last is not None:
                last_id, last_status, last_run = last.id, last.status, last.start_time
            total_7d = db.execute(
                select(func.count()).select_from(WeComSyncTask).where(
                    WeComSyncTask.task_type == meta["task_type"],
                    WeComSyncTask.start_time >= window_start,
                )
            ).scalar() or 0
            success_7d = db.execute(
                select(func.count()).select_from(WeComSyncTask).where(
                    WeComSyncTask.task_type == meta["task_type"],
                    WeComSyncTask.start_time >= window_start,
                    WeComSyncTask.status == "success",
                )
            ).scalar() or 0
            fail_7d = db.execute(
                select(func.count()).select_from(WeComSyncTask).where(
                    WeComSyncTask.task_type == meta["task_type"],
                    WeComSyncTask.start_time >= window_start,
                    WeComSyncTask.status.in_(["failed", "partial"]),
                )
            ).scalar() or 0
            last_success = db.execute(
                select(func.max(WeComSyncTask.end_time)).where(
                    WeComSyncTask.task_type == meta["task_type"],
                    WeComSyncTask.status == "success",
                )
            ).scalar()

        rate: Optional[float] = (
            round(success_7d * 100.0 / total_7d, 1) if total_7d > 0 else None
        )
        items.append(schemas.DQSyncHealthItem(
            job_id=meta["id"],
            name=meta["name"],
            trigger=meta["trigger"],
            schedule=meta["schedule"],
            last_task_id=last_id,
            last_status=last_status,
            last_run_time=last_run,
            last_success_time=last_success,
            total_7d=int(total_7d),
            success_7d=int(success_7d),
            fail_7d=int(fail_7d),
            success_rate_7d=rate,
        ))
    return items


def _snapshot_coverage(db: Session) -> schemas.DQSnapshotCoverage:
    """③ KPI 快照覆盖：期望区间 = 最早固化日 ~ T-1（快照固化 T-1，当日不期望）。"""
    dates = [
        row[0] for row in db.execute(
            select(WeComKpiSnapshot.stat_date)
            .where(WeComKpiSnapshot.store_dept_id == 0)
            .distinct()
        ).all()
    ]
    if not dates:
        return schemas.DQSnapshotCoverage(
            missing_dates=[], missing_total=0, days_covered=0, expected_days=0,
        )
    first_date: date = min(dates)
    expected_end: date = date.today() - timedelta(days=1)
    expected_days = max((expected_end - first_date).days + 1, 0)
    covered = set(dates)
    missing = []
    d = first_date
    while d <= expected_end:
        if d not in covered:
            missing.append(str(d))
        d += timedelta(days=1)
    expected_days = max(expected_days, 0)
    rate: Optional[float] = (
        round(len(covered & {first_date + timedelta(days=i) for i in range(expected_days)})
              * 100.0 / expected_days, 2)
        if expected_days > 0 else None
    )
    return schemas.DQSnapshotCoverage(
        first_date=str(first_date),
        latest_date=str(max(dates)),
        days_covered=len(dates),
        expected_days=expected_days,
        missing_dates=missing[:_SNAPSHOT_MISSING_CAP],
        missing_total=len(missing),
        coverage_rate=rate,
    )


def _full_tasks(db: Session) -> List[schemas.DQFullTaskItem]:
    """④ 全量任务完成度：四类全量最近一次手动运行（全量均为 manual 触发）。"""
    items: List[schemas.DQFullTaskItem] = []
    for task_type, label in FULL_TASK_LABELS.items():
        last = db.execute(
            select(WeComSyncTask)
            .where(
                WeComSyncTask.task_type == task_type,
                WeComSyncTask.trigger_type == "manual",
            )
            .order_by(WeComSyncTask.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        items.append(schemas.DQFullTaskItem(
            task_type=task_type,
            label=label,
            task_id=last.id if last else None,
            status=last.status if last else None,
            total=last.total if last else None,
            success=last.success if last else None,
            fail=last.fail if last else None,
            start_time=last.start_time if last else None,
            end_time=last.end_time if last else None,
        ))
    return items


def _field_missing(db: Session) -> schemas.DQFieldMissing:
    """⑤ 关键字段缺失率：初版三项占位；字段清单待 TBD-05 拍板后增补。"""
    items: List[schemas.DQFieldMissingItem] = []

    def _pct(missing: int, total: int) -> Optional[float]:
        return round(missing * 100.0 / total, 2) if total > 0 else None

    # 客户昵称缺失（基数：有效客户）
    cust_total = db.execute(
        select(func.count()).select_from(WeComCustomer).where(
            WeComCustomer.deleted == 0, WeComCustomer.status == 1
        )
    ).scalar() or 0
    cust_missing = db.execute(
        select(func.count()).select_from(WeComCustomer).where(
            WeComCustomer.deleted == 0, WeComCustomer.status == 1,
            WeComCustomer.name.is_(None) | (WeComCustomer.name == ""),
        )
    ).scalar() or 0
    items.append(schemas.DQFieldMissingItem(
        key="customer_name", label="客户昵称",
        missing=int(cust_missing), total=int(cust_total),
        rate=_pct(cust_missing, cust_total),
    ))

    # 企微备注缺失（基数：有效跟进关系）
    follow_total = db.execute(
        select(func.count()).select_from(WeComCustomerFollow).where(
            WeComCustomerFollow.status == 1
        )
    ).scalar() or 0
    follow_remark_missing = db.execute(
        select(func.count()).select_from(WeComCustomerFollow).where(
            WeComCustomerFollow.status == 1,
            WeComCustomerFollow.wecom_remark.is_(None)
            | (WeComCustomerFollow.wecom_remark == ""),
        )
    ).scalar() or 0
    items.append(schemas.DQFieldMissingItem(
        key="follow_remark", label="企微跟进备注",
        missing=int(follow_remark_missing), total=int(follow_total),
        rate=_pct(follow_remark_missing, follow_total),
    ))

    # 标签缺失（基数：有效跟进关系；空串/空数组均计缺失）
    follow_tag_missing = db.execute(
        select(func.count()).select_from(WeComCustomerFollow).where(
            WeComCustomerFollow.status == 1,
            WeComCustomerFollow.tag_ids.is_(None)
            | (WeComCustomerFollow.tag_ids == "")
            | (WeComCustomerFollow.tag_ids == "[]"),
        )
    ).scalar() or 0
    items.append(schemas.DQFieldMissingItem(
        key="follow_tags", label="客户标签",
        missing=int(follow_tag_missing), total=int(follow_total),
        rate=_pct(follow_tag_missing, follow_total),
    ))

    return schemas.DQFieldMissing(
        items=items,
        note="字段清单待 TBD-05 拍板；初版三项（客户昵称/企微跟进备注/客户标签）仅作占位观测",
    )


@router.get(
    "/summary",
    response_model=schemas.DataQualitySummaryResponse,
    summary="数据质量监控页聚合（归属率/任务健康/快照覆盖/全量完成度/字段缺失率）",
)
def data_quality_summary(
    login: LoginUser = Depends(require_perm(PERM_STAT_READ)),
    db: Session = Depends(get_db),
) -> schemas.DataQualitySummaryResponse:
    return schemas.DataQualitySummaryResponse(
        generated_at=datetime.now(),
        attribution=_attribution(db),
        sync_health=_sync_health(db),
        snapshot_coverage=_snapshot_coverage(db),
        full_tasks=_full_tasks(db),
        field_missing=_field_missing(db),
    )
