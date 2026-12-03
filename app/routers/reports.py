# -*- coding: utf-8 -*-
"""报表订阅管理 API（前缀 /api/v1/wecom/reports，V1.2-3 FR-REPORT-001）。

| 接口 | 方法 | 说明 |
|---|---|---|
| /subscriptions | GET | 订阅列表（含最近发送状态） |
| /subscriptions | POST | 新建订阅（名称唯一/收件箱格式服务端校验） |
| /subscriptions/{id} | PUT | 修改订阅（启停/时刻/收件人） |
| /subscriptions/{id} | DELETE | 删除订阅（软删） |
| /subscriptions/{id}/send-test | POST | 手动立即发送一次（回写 last_run_*，验证 SMTP 链路） |

权限：wecom:report:manage（admin/ops_manager 默认组；报表订阅属总部系统配置）。
SMTP 配置走 env（SCRM_SMTP_*），本 API 不读取不回显任何 SMTP 凭据。
"""
import logging
from datetime import date, datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import schemas
from app.db import get_db
from app.models import WeComReportSubscription
from app.rbac import LoginUser, PERM_REPORT_MANAGE, require_perm
from app.report_subscription import (
    build_daily_kpi_html,
    parse_recipients,
    send_report,
)

logger = logging.getLogger("wecom.reports")

router = APIRouter(prefix="/api/v1/wecom/reports", tags=["报表订阅"])

REPORT_TYPES = {"daily_kpi"}
SCHEDULE_TYPES = {"daily", "weekly"}
NOT_FOUND_MSG = "订阅不存在"


def _item(row: WeComReportSubscription) -> schemas.SubscriptionItem:
    return schemas.SubscriptionItem(
        id=row.id, name=row.name, report_type=row.report_type,
        schedule_type=row.schedule_type,
        schedule_time=f"{row.schedule_hour:02d}:{row.schedule_minute:02d}",
        recipients=parse_recipients(row.recipients),
        enabled=bool(row.enabled),
        last_run_time=row.last_run_time,
        last_run_status=row.last_run_status,
        last_run_msg=row.last_run_msg,
    )


def _validate(body_name: str, report_type: str, schedule_type: str,
              hour: int, minute: int, recipients: str) -> List[str]:
    """服务端收口：类型枚举/时刻范围/收件箱格式。返回解析后的收件箱列表。"""
    if report_type not in REPORT_TYPES:
        raise HTTPException(status_code=400, detail="不支持的报表类型（本期仅 daily_kpi）")
    if schedule_type not in SCHEDULE_TYPES:
        raise HTTPException(status_code=400, detail="周期仅支持 daily / weekly")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise HTTPException(status_code=400, detail="发送时刻不合法（时 0-23 / 分 0-59）")
    rcpts = parse_recipients(recipients)
    if not rcpts:
        raise HTTPException(status_code=400, detail="收件邮箱为空或格式不合法（需含 @）")
    return rcpts


@router.get("/subscriptions", response_model=schemas.SubscriptionListResponse,
            summary="订阅列表（含最近发送状态）")
def list_subscriptions(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    login: LoginUser = Depends(require_perm(PERM_REPORT_MANAGE)),
    db: Session = Depends(get_db),
) -> schemas.SubscriptionListResponse:
    stmt = select(WeComReportSubscription).where(
        WeComReportSubscription.deleted == 0)
    total = db.execute(
        select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = db.execute(
        stmt.order_by(WeComReportSubscription.id.asc())
        .offset((page - 1) * page_size).limit(page_size)
    ).scalars().all()
    return schemas.SubscriptionListResponse(
        total=int(total), page=page, page_size=page_size,
        items=[_item(r) for r in rows],
    )


@router.post("/subscriptions", response_model=schemas.SubscriptionItem,
             summary="新建订阅")
def create_subscription(
    body: schemas.SubscriptionSaveRequest,
    login: LoginUser = Depends(require_perm(PERM_REPORT_MANAGE)),
    db: Session = Depends(get_db),
) -> schemas.SubscriptionItem:
    rcpts = _validate(body.name, body.report_type, body.schedule_type,
                      body.schedule_hour, body.schedule_minute, body.recipients)
    dup = db.execute(
        select(WeComReportSubscription).where(
            WeComReportSubscription.name == body.name.strip(),
            WeComReportSubscription.deleted == 0)
    ).scalar_one_or_none()
    if dup is not None:
        raise HTTPException(status_code=400, detail="订阅名称已存在")
    row = WeComReportSubscription(
        name=body.name.strip(), report_type=body.report_type,
        schedule_type=body.schedule_type,
        schedule_hour=body.schedule_hour, schedule_minute=body.schedule_minute,
        recipients=", ".join(rcpts), enabled=int(body.enabled),
        creator=login.username, updater=login.username,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    logger.info("报表订阅已创建 id=%s name=%s by=%s", row.id, row.name, login.username)
    return _item(row)


def _load_sub(db: Session, sub_id: int) -> WeComReportSubscription:
    row = db.execute(
        select(WeComReportSubscription).where(
            WeComReportSubscription.id == sub_id,
            WeComReportSubscription.deleted == 0)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_MSG)
    return row


@router.put("/subscriptions/{sub_id}", response_model=schemas.SubscriptionItem,
            summary="修改订阅（启停/时刻/收件人/周期）")
def update_subscription(
    sub_id: int,
    body: schemas.SubscriptionSaveRequest,
    login: LoginUser = Depends(require_perm(PERM_REPORT_MANAGE)),
    db: Session = Depends(get_db),
) -> schemas.SubscriptionItem:
    row = _load_sub(db, sub_id)
    rcpts = _validate(body.name, body.report_type, body.schedule_type,
                      body.schedule_hour, body.schedule_minute, body.recipients)
    dup = db.execute(
        select(WeComReportSubscription).where(
            WeComReportSubscription.name == body.name.strip(),
            WeComReportSubscription.deleted == 0,
            WeComReportSubscription.id != sub_id)
    ).scalar_one_or_none()
    if dup is not None:
        raise HTTPException(status_code=400, detail="订阅名称已存在")
    row.name = body.name.strip()
    row.report_type = body.report_type
    row.schedule_type = body.schedule_type
    row.schedule_hour = body.schedule_hour
    row.schedule_minute = body.schedule_minute
    row.recipients = ", ".join(rcpts)
    row.enabled = int(body.enabled)
    row.updater = login.username
    db.add(row)
    db.commit()
    db.refresh(row)
    return _item(row)


@router.delete("/subscriptions/{sub_id}", response_model=schemas.MessageResponse,
               summary="删除订阅（软删）")
def delete_subscription(
    sub_id: int,
    login: LoginUser = Depends(require_perm(PERM_REPORT_MANAGE)),
    db: Session = Depends(get_db),
) -> schemas.MessageResponse:
    row = _load_sub(db, sub_id)
    row.deleted = 1
    row.updater = login.username
    db.add(row)
    db.commit()
    logger.info("报表订阅已删除 id=%s by=%s", sub_id, login.username)
    return schemas.MessageResponse(message="订阅已删除")


@router.post("/subscriptions/{sub_id}/send-test",
             response_model=schemas.SubscriptionSendTestResponse,
             summary="手动立即发送一次（验证 SMTP 链路，回写最近发送状态）")
def send_test(
    sub_id: int,
    login: LoginUser = Depends(require_perm(PERM_REPORT_MANAGE)),
    db: Session = Depends(get_db),
) -> schemas.SubscriptionSendTestResponse:
    row = _load_sub(db, sub_id)
    html = build_daily_kpi_html(db, report_date=date.today() - timedelta(days=1))
    ok, msg = send_report(
        parse_recipients(row.recipients), html,
        f"企微 SCRM 运营日报（{date.today() - timedelta(days=1)}）· 手动发送",
    )
    row.last_run_time = datetime.now()
    row.last_run_status = "success" if ok else "failed"
    row.last_run_msg = msg[:255]
    row.updater = login.username
    db.add(row)
    db.commit()
    return schemas.SubscriptionSendTestResponse(success=ok, message=msg)
