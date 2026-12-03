# -*- coding: utf-8 -*-
"""操作审计查询接口（V1.0 M3，feat/v1-dashboard-audit）。

- GET /logs    审计台账分页（筛选：操作人/动作/目标/时间范围；id 倒序）
- GET /export  台账 CSV 导出（导出动作自身写一条 export 审计，闭环留痕）

全部 require_perm(system:audit:read)（仅 admin/ops_manager，rbac 三处登记）。
台账只追加不删改：本路由**不提供任何删除/更新端点**（V1.0 实施计划 M3-2；
archive 归档仅 admin 的能力后置，当前无归档逻辑）。

与三套既有日志的边界（防混淆）：
- 企微成员外部操作日志 → wecom_member_oper_log（oper_log 路由，wecom:operlog:read）
- 鉴权/用户管理审计   → system_auth_log（登录、users/roles 写操作）
- 本表 wecom_audit_log → 后台账号「谁看了/导出了/越权被拒」数据访问审计
"""
import csv
import io
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import schemas
from app.audit import log_access
from app.db import get_db
from app.models import WeComAuditLog
from app.rbac import PERM_AUDIT_READ, LoginUser, require_perm

router = APIRouter(prefix="/api/v1/wecom/audit", tags=["操作审计"])

# 动作中文名（前端展示用；未知动作原样返回编码）
ACTION_LABELS = {
    "view": "查看敏感页",
    "export": "导出数据",
    "deny": "越权被拒",
    "trigger": "手动触发",
}

# 单次导出上限（防全表导出拖库；台账日增量约数百行，2 万行 ≈ 数月全量）
MAX_EXPORT_ROWS = 20000


def _apply_filters(
    stmt,
    *,
    user_id: Optional[int],
    username: Optional[str],
    action: Optional[str],
    target: Optional[str],
    start: Optional[datetime],
    end: Optional[datetime],
):
    """台账筛选（/logs 与 /export 共用同一套口径，一份条件一份结果）。"""
    if user_id is not None:
        stmt = stmt.where(WeComAuditLog.user_id == user_id)
    if username:
        stmt = stmt.where(WeComAuditLog.username.like(f"%{username}%"))
    if action:
        stmt = stmt.where(WeComAuditLog.action == action)
    if target:
        stmt = stmt.where(WeComAuditLog.target == target)
    if start is not None:
        stmt = stmt.where(WeComAuditLog.create_time >= start)
    if end is not None:
        stmt = stmt.where(WeComAuditLog.create_time <= end)
    return stmt


def _log_item(r: WeComAuditLog) -> schemas.AuditLogItem:
    return schemas.AuditLogItem(
        id=r.id,
        user_id=r.user_id,
        username=r.username,
        action=r.action,
        action_label=ACTION_LABELS.get(r.action, r.action),
        target=r.target,
        scope=r.scope,
        client_ip=r.client_ip,
        user_agent=r.user_agent,
        remark=r.remark,
        create_time=r.create_time,
    )


@router.get("/logs", response_model=schemas.AuditLogListResponse, summary="审计台账分页（时间倒序）")
def list_audit_logs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    user_id: Optional[int] = Query(default=None, description="操作人 system_user.id"),
    username: Optional[str] = Query(default=None, max_length=64, description="操作人用户名（模糊）"),
    action: Optional[str] = Query(default=None, description="动作：view/export/deny/trigger"),
    target: Optional[str] = Query(default=None, max_length=64, description="目标（精确匹配）"),
    start: Optional[datetime] = Query(default=None, description="起始时间（含）"),
    end: Optional[datetime] = Query(default=None, description="截止时间（含，前端传 23:59:59）"),
    login: LoginUser = Depends(require_perm(PERM_AUDIT_READ)),
    db: Session = Depends(get_db),
) -> schemas.AuditLogListResponse:
    stmt = _apply_filters(
        select(WeComAuditLog),
        user_id=user_id, username=username, action=action,
        target=target, start=start, end=end,
    )
    total = db.execute(
        select(func.count()).select_from(stmt.subquery())
    ).scalar() or 0
    rows = (
        db.execute(
            stmt.order_by(WeComAuditLog.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).scalars().all()
    )
    return schemas.AuditLogListResponse(
        total=int(total), page=page, page_size=page_size,
        items=[_log_item(r) for r in rows],
    )


@router.get("/export", summary="审计台账 CSV 导出（导出动作自身入台账）")
def export_audit_logs(
    request: Request,
    user_id: Optional[int] = Query(default=None),
    username: Optional[str] = Query(default=None, max_length=64),
    action: Optional[str] = Query(default=None),
    target: Optional[str] = Query(default=None, max_length=64),
    start: Optional[datetime] = Query(default=None),
    end: Optional[datetime] = Query(default=None),
    login: LoginUser = Depends(require_perm(PERM_AUDIT_READ)),
    db: Session = Depends(get_db),
) -> Response:
    """导出审计台账 CSV（带 BOM，Excel 直接打开不乱码）。

    导出动作自身先写一条 export 审计（scope 记录导出行数），再返回文件——
    「谁导出了台账」本身也是台账内容的一部分。
    """
    stmt = _apply_filters(
        select(WeComAuditLog),
        user_id=user_id, username=username, action=action,
        target=target, start=start, end=end,
    )
    rows = (
        db.execute(
            stmt.order_by(WeComAuditLog.id.desc()).limit(MAX_EXPORT_ROWS)
        ).scalars().all()
    )

    # 导出动作闭环留痕（记录筛选条件摘要 + 行数，不含明细防超长）
    cond = []
    if action:
        cond.append(f"action={action}")
    if username:
        cond.append(f"username~{username}")
    if user_id is not None:
        cond.append(f"user_id={user_id}")
    if start or end:
        cond.append(f"time={start}~{end}")
    log_access(request, login, "export", "audit_log",
               scope=f"rows={len(rows)}" + ("; " + "; ".join(cond) if cond else ""),
               remark="导出审计台账 CSV")

    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM：Excel 直接打开中文不乱码
    writer = csv.writer(buf)
    writer.writerow(["ID", "操作时间", "操作人ID", "操作人", "动作", "目标",
                     "范围/参数摘要", "来源IP", "User-Agent", "备注"])
    for r in rows:
        writer.writerow([
            r.id,
            r.create_time.strftime("%Y-%m-%d %H:%M:%S") if r.create_time else "",
            r.user_id,
            r.username,
            ACTION_LABELS.get(r.action, r.action),
            r.target or "",
            r.scope or "",
            r.client_ip or "",
            r.user_agent or "",
            r.remark or "",
        ])
    filename = f"audit_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=buf.getvalue().encode("utf-8"),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
