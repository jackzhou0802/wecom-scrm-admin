# -*- coding: utf-8 -*-
"""异步导出任务中心 API（feat/async-export-center，2026-12-08，前缀 /api/v1/wecom/exports）。

| 接口 | 方法 | 说明 |
|---|---|---|
| /types | GET | 可用导出类型 + 中文名 + 所需权限（前端按权限隐藏按钮） |
| /preview | POST | 预览待导出数据范围（总行数 + 是否超上限），**不落任务** |
| / | POST | 提交导出任务（立即返回 task_id，后台异步执行） |
| / | GET | 我的导出任务列表（最近 N 条，含进度） |
| /{task_id} | GET | 单任务进度（前端轮询） |
| /{task_id}/download | GET | 下载已完成的文件（流式，不驻留内存） |
| /{task_id} | DELETE | 删除任务记录 + 清理文件 |

设计约束（对应需求）：
- 前端**只传筛选条件**，不碰任何明细数据；数据整理/加工/文件生成全在后端线程池
- 提交即返回，前端不阻塞；进度经 GET /{id} 轮询（也可用已有 SSE 习惯，但轮询足够）
- 失败有明确提示：任务 status=failed + error_msg，前端直接展示
- 行级数据权限：提交时按当前登录态算一次范围；**执行时按 user_id 重新解析**，
  权限被回收立即生效（引擎内二次校验权限点）
- 下载鉴权：仅任务提交人本人可下载（防任务 id 被猜测导致越权下载他人导出文件）
"""
import logging
from datetime import date, datetime, time
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import log_access
from app.data_scope import get_visible_scope
from app.db import get_db
from app.exports import engine, ticket as ticket_mod
from app.models import SystemUser, WeComExportTask
from app.rbac import (
    PERM_EXPORT_LOG_READ,
    LoginUser,
    authenticate,
    build_login_user,
    require_auth,
)

logger = logging.getLogger("wecom.export.api")

router = APIRouter(prefix="/api/v1/wecom/exports", tags=["异步导出"])


# ---------------------------------------------------------------------------
# 请求/响应模型
# ---------------------------------------------------------------------------
class ExportSubmitRequest(BaseModel):
    """提交/预览导出任务：只带筛选条件，**禁止携带任何明细数据**。"""

    export_type: str = Field(..., min_length=1, max_length=32, description="导出类型编码")
    params: Dict[str, Any] = Field(default_factory=dict, description="筛选条件（与对应列表接口同名字段）")


class ExportTaskItem(BaseModel):
    id: int
    export_type: str
    export_label: str = ""
    status: str = Field(description="pending / running / success / failed / expired")
    total: int = 0
    processed: int = 0
    progress: int = Field(default=0, description="进度百分比 0-100")
    file_name: Optional[str] = None
    file_size: int = 0
    error_msg: Optional[str] = None
    params: Dict[str, Any] = Field(default_factory=dict)
    create_time: Optional[datetime] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    expire_time: Optional[datetime] = None
    downloadable: bool = Field(default=False, description="文件是否可下载（success 且未过期）")
    # ---- 导出日志页字段（0027 迁移） ----
    username: str = Field(default="", description="操作人用户名")
    duration_ms: Optional[int] = Field(default=None, description="耗时（毫秒）")
    result_summary: Optional[str] = Field(default=None, description="结果摘要")
    client_ip: Optional[str] = Field(default=None, description="提交来源 IP")


class ExportTaskListResponse(BaseModel):
    total: int = 0
    items: List[ExportTaskItem] = Field(default_factory=list)


class ExportLogListResponse(BaseModel):
    """导出日志分页响应（含筛选条件回显，便于前端确认当前视图）。"""

    total: int = 0
    page: int = 1
    page_size: int = 20
    items: List[ExportTaskItem] = Field(default_factory=list)
    scoped_all: bool = Field(
        default=False, description="true=当前用户可看全员记录；false=仅本人"
    )


class ExportLogSummary(BaseModel):
    """日志页顶部统计卡片。"""

    total: int = Field(default=0, description="筛选区间内任务总数")
    success: int = 0
    failed: int = 0
    running: int = Field(default=0, description="pending + running")
    expired: int = 0
    rows_total: int = Field(default=0, description="成功任务累计导出行数")
    avg_duration_ms: Optional[int] = Field(default=None, description="成功任务平均耗时")
    max_duration_ms: Optional[int] = Field(default=None, description="成功任务最大耗时")


class ExportPreviewResponse(BaseModel):
    export_type: str
    export_label: str
    total: int = Field(description="待导出行数")
    max_rows: int = Field(description="单次导出上限")
    exceeded: bool = Field(default=False, description="是否超过上限（true 时前端应提示缩小范围）")
    headers: List[str] = Field(default_factory=list, description="导出列（前端展示范围用）")


class ExportTypeItem(BaseModel):
    export_type: str
    label: str
    perm: str
    allowed: bool = Field(description="当前登录用户是否有权使用该导出类型")


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _exporter_or_400(export_type: str):
    exporter = engine.get_exporter(export_type)
    if exporter is None:
        raise HTTPException(status_code=400, detail=f"不支持的导出类型：{export_type}")
    return exporter


def _perm_or_403(login: LoginUser, exporter) -> None:
    if exporter.perm not in login.perms:
        raise HTTPException(status_code=403, detail="无该数据的导出权限，请联系管理员")


def _to_item(task: WeComExportTask) -> ExportTaskItem:
    exporter = engine.get_exporter(task.export_type)
    total = int(task.total or 0)
    processed = int(task.processed or 0)
    progress = 100 if task.status == "success" else (
        min(99, int(processed * 100 / total)) if total > 0 else 0
    )
    return ExportTaskItem(
        id=task.id,
        export_type=task.export_type,
        export_label=exporter.label if exporter else task.export_type,
        status=task.status,
        total=total,
        processed=processed,
        progress=progress,
        file_name=task.file_name,
        file_size=int(task.file_size or 0),
        error_msg=task.error_msg,
        params=engine.loads_params(task.params),
        create_time=task.create_time,
        start_time=task.start_time,
        end_time=task.end_time,
        expire_time=task.expire_time,
        downloadable=bool(task.status == "success" and task.file_path),
        username=task.username or "",
        duration_ms=int(task.duration_ms) if task.duration_ms is not None else None,
        result_summary=task.result_summary,
        client_ip=task.client_ip,
    )


def _can_see_all(login: LoginUser) -> bool:
    """是否可看全员导出记录（有 wecom:export:log 权限）。"""
    return PERM_EXPORT_LOG_READ in login.perms


def _log_filters(
    login: LoginUser,
    *,
    start: Optional[date],
    end: Optional[date],
    status: Optional[str],
    username: Optional[str],
    export_type: Optional[str],
) -> List[Any]:
    """日志页筛选条件（时间 / 状态 / 操作人 / 类型）+ 权限收口。

    权限收口放在**最内层**：无 wecom:export:log 权限的用户，无论传什么
    username 都只能看到本人记录——筛选参数不能用来绕过权限。
    """
    conds: List[Any] = [WeComExportTask.deleted == 0]
    if not _can_see_all(login):
        conds.append(WeComExportTask.user_id == login.user_id)
    elif username:
        conds.append(WeComExportTask.username.like(f"%{username}%"))
    if status:
        conds.append(WeComExportTask.status == status)
    if export_type:
        conds.append(WeComExportTask.export_type == export_type)
    if start is not None:
        conds.append(WeComExportTask.create_time >= datetime.combine(start, time.min))
    if end is not None:
        conds.append(WeComExportTask.create_time <= datetime.combine(end, time.max))
    return conds


def _own_task_or_404(db: Session, task_id: int, login: LoginUser) -> WeComExportTask:
    """取任务并校验归属：仅提交人本人可访问（防任务 id 猜测越权）。

    管理员（有 wecom:export:log）可访问他人任务，用于日志页查看/下载排查。
    """
    task = db.get(WeComExportTask, task_id)
    if task is None or task.deleted == 1:
        raise HTTPException(status_code=404, detail="导出任务不存在")
    if task.user_id != login.user_id and not _can_see_all(login):
        # 不区分「不存在」与「非本人」，统一 404 防探测
        raise HTTPException(status_code=404, detail="导出任务不存在")
    return task


def _assert_downloadable(db: Session, task: WeComExportTask) -> None:
    """校验任务可下载：非 success / 无产物 → 409/410（换票与下载共用同一口径）。"""
    if task.status == "success" and task.file_path:
        return
    if task.status == "failed":
        raise HTTPException(status_code=409, detail=task.error_msg or "导出失败，请重新提交")
    if task.status == "expired":
        raise HTTPException(status_code=410, detail="导出文件已过期清理，请重新导出")
    raise HTTPException(status_code=409, detail="导出尚未完成，请稍后刷新")


def _client_ip(request: Request) -> Optional[str]:
    """取提交来源 IP（优先反向代理头，仅用于审计溯源，不参与鉴权）。"""
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()[:64] or None
    real = request.headers.get("x-real-ip")
    if real:
        return real.strip()[:64] or None
    return (request.client.host if request.client else None)


# ---------------------------------------------------------------------------
# GET /types 可用导出类型
# ---------------------------------------------------------------------------
@router.get("/types", response_model=List[ExportTypeItem], summary="可用导出类型（按权限）")
def list_export_types(
    login: LoginUser = Depends(require_auth),
) -> List[ExportTypeItem]:
    return [
        ExportTypeItem(
            export_type=e.export_type,
            label=e.label,
            perm=e.perm,
            allowed=(e.perm in login.perms),
        )
        for e in engine.EXPORTERS.values()
    ]


# ---------------------------------------------------------------------------
# POST /preview 预览待导出范围
# ---------------------------------------------------------------------------
@router.post("/preview", response_model=ExportPreviewResponse, summary="预览待导出数据范围")
def preview_export(
    body: ExportSubmitRequest,
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
) -> ExportPreviewResponse:
    """统计待导出行数（前端展示「本次将导出 N 条」），不落任务、不生成文件。

    大结果集的 count 也是一次聚合查询，路由内同步执行（带索引，几百毫秒级）。
    """
    exporter = _exporter_or_400(body.export_type)
    _perm_or_403(login, exporter)
    scope = get_visible_scope(login, db)
    try:
        total = int(exporter.count(db, scope, body.params or {}) or 0)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("导出范围预览失败 type=%s", body.export_type)
        raise HTTPException(status_code=500, detail=f"统计待导出数据量失败：{type(exc).__name__}")
    return ExportPreviewResponse(
        export_type=exporter.export_type,
        export_label=exporter.label,
        total=total,
        max_rows=engine.MAX_ROWS,
        exceeded=total > engine.MAX_ROWS,
        headers=list(exporter.headers),
    )


# ---------------------------------------------------------------------------
# POST / 提交导出任务
# ---------------------------------------------------------------------------
@router.post("", response_model=ExportTaskItem, summary="提交导出任务（异步执行）")
def submit_export(
    body: ExportSubmitRequest,
    request: Request,
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
) -> ExportTaskItem:
    """提交导出任务：立即返回任务 id，查询/加工/文件生成在后台线程池异步完成。

    - 权限点 + 行级可见域在提交时校验一次，执行时引擎再按 user_id 重新解析一次
    - 队列已满（并发闸门）→ 429，前端提示稍后重试
    - 导出动作落审计（action=export，与审计台账导出同口径）
    """
    exporter = _exporter_or_400(body.export_type)
    _perm_or_403(login, exporter)
    if engine.pending_count() >= engine.MAX_PENDING:
        raise HTTPException(
            status_code=429,
            detail="导出任务队列已满，请等待当前导出完成后重试",
        )
    scope = get_visible_scope(login, db)
    params = body.params or {}
    try:
        total = int(exporter.count(db, scope, params) or 0)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("导出提交计数失败 type=%s", body.export_type)
        raise HTTPException(status_code=500, detail=f"统计待导出数据量失败：{type(exc).__name__}")
    if total > engine.MAX_ROWS:
        raise HTTPException(
            status_code=400,
            detail=f"待导出 {total} 行超过单次上限 {engine.MAX_ROWS} 行，请缩小筛选范围",
        )

    task = engine.create_task(
        db,
        user_id=login.user_id,
        username=login.username,
        export_type=exporter.export_type,
        params=params,
        total=total,
        client_ip=_client_ip(request),
    )
    db.commit()
    db.refresh(task)
    task_id = task.id

    log_access(
        request, login, "export", exporter.export_type,
        scope=f"task_id={task_id}; rows={total}",
        remark=f"提交异步导出任务：{exporter.label}",
    )

    if not engine.submit(task_id):
        # 投递失败（线程池已关闭等）：任务落 failed，前端立即看到失败提示
        task.status = "failed"
        task.error_msg = "导出任务投递失败，请稍后重试"
        task.end_time = datetime.now()
        db.commit()
        db.refresh(task)
    return _to_item(task)


# ---------------------------------------------------------------------------
# GET / 我的任务列表
# ---------------------------------------------------------------------------
@router.get("", response_model=ExportTaskListResponse, summary="我的导出任务列表")
def list_my_exports(
    limit: int = Query(default=20, ge=1, le=100, description="返回最近 N 条"),
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
) -> ExportTaskListResponse:
    rows = db.execute(
        select(WeComExportTask)
        .where(
            WeComExportTask.user_id == login.user_id,
            WeComExportTask.deleted == 0,
        )
        .order_by(WeComExportTask.id.desc())
        .limit(limit)
    ).scalars().all()
    return ExportTaskListResponse(total=len(rows), items=[_to_item(t) for t in rows])


# ---------------------------------------------------------------------------
# GET /logs 导出日志（分页 + 时间/状态/操作人/类型筛选）
# ---------------------------------------------------------------------------
@router.get("/logs", response_model=ExportLogListResponse, summary="导出任务日志（分页筛选）")
def list_export_logs(
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=100, description="每页条数"),
    start: Optional[date] = Query(default=None, description="提交时间起（含）"),
    end: Optional[date] = Query(default=None, description="提交时间止（含）"),
    status: Optional[str] = Query(
        default=None, max_length=16,
        description="状态：pending / running / success / failed / expired",
    ),
    username: Optional[str] = Query(
        default=None, max_length=64,
        description="操作人（模糊匹配；仅对有导出日志权限者生效）",
    ),
    export_type: Optional[str] = Query(default=None, max_length=32, description="导出类型编码"),
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
) -> ExportLogListResponse:
    """导出日志页数据源：每次导出都有记录，含操作人/参数/起止时间/进度/状态/耗时/结果/错误。

    权限口径：
    - 有 ``wecom:export:log``：可看全员记录，``username`` 筛选生效
    - 无该权限：只看本人记录，``username`` 筛选被忽略（**不报错、不泄露他人存在性**）

    筛选走 idx_export_create_time / idx_export_status / idx_export_username 索引。
    """
    if status and status not in ("pending", "running", "success", "failed", "expired"):
        raise HTTPException(status_code=400, detail=f"未知状态：{status}")
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")

    conds = _log_filters(
        login, start=start, end=end, status=status,
        username=username, export_type=export_type,
    )
    total = int(
        db.execute(select(func.count()).select_from(
            select(WeComExportTask.id).where(*conds).subquery()
        )).scalar() or 0
    )
    rows = db.execute(
        select(WeComExportTask)
        .where(*conds)
        .order_by(WeComExportTask.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).scalars().all()
    return ExportLogListResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=[_to_item(t) for t in rows],
        scoped_all=_can_see_all(login),
    )


# ---------------------------------------------------------------------------
# GET /logs/summary 导出日志统计卡片
# ---------------------------------------------------------------------------
@router.get("/logs/summary", response_model=ExportLogSummary, summary="导出日志统计")
def export_log_summary(
    start: Optional[date] = Query(default=None, description="提交时间起（含）"),
    end: Optional[date] = Query(default=None, description="提交时间止（含）"),
    status: Optional[str] = Query(default=None, max_length=16),
    username: Optional[str] = Query(default=None, max_length=64),
    export_type: Optional[str] = Query(default=None, max_length=32),
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
) -> ExportLogSummary:
    """日志页顶部统计：任务数 / 成功 / 失败 / 进行中 / 累计行数 / 平均与最大耗时。

    与 /logs 用**同一套筛选与权限收口**，保证卡片数字与列表一致。
    """
    conds = _log_filters(
        login, start=start, end=end, status=status,
        username=username, export_type=export_type,
    )
    row = db.execute(
        select(
            func.count(),
            func.sum(func.if_(WeComExportTask.status == "success", 1, 0)),
            func.sum(func.if_(WeComExportTask.status == "failed", 1, 0)),
            func.sum(func.if_(
                WeComExportTask.status.in_(("pending", "running")), 1, 0)),
            func.sum(func.if_(WeComExportTask.status == "expired", 1, 0)),
            func.coalesce(func.sum(func.if_(
                WeComExportTask.status == "success", WeComExportTask.processed, 0)), 0),
            func.avg(func.if_(
                WeComExportTask.status == "success", WeComExportTask.duration_ms, None)),
            func.max(func.if_(
                WeComExportTask.status == "success", WeComExportTask.duration_ms, None)),
        ).where(*conds)
    ).one()
    avg_ms = int(row[6]) if row[6] is not None else None
    max_ms = int(row[7]) if row[7] is not None else None
    return ExportLogSummary(
        total=int(row[0] or 0),
        success=int(row[1] or 0),
        failed=int(row[2] or 0),
        running=int(row[3] or 0),
        expired=int(row[4] or 0),
        rows_total=int(row[5] or 0),
        avg_duration_ms=avg_ms,
        max_duration_ms=max_ms,
    )


# ---------------------------------------------------------------------------
# GET /{task_id} 任务进度
# ---------------------------------------------------------------------------
@router.get("/{task_id}", response_model=ExportTaskItem, summary="导出任务进度")
def get_export_task(
    task_id: int,
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
) -> ExportTaskItem:
    """单任务进度（前端轮询此端点刷新进度条）。仅任务提交人可查。"""
    return _to_item(_own_task_or_404(db, task_id, login))


# ---------------------------------------------------------------------------
# POST /{task_id}/download-ticket 换下载票据
# ---------------------------------------------------------------------------
@router.post("/{task_id}/download-ticket", summary="换取一次性下载票据（免 Authorization 头）")
def create_download_ticket(
    task_id: int,
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
) -> dict:
    """签发一次性、短效、绑定「本人 + 本任务」的下载票据。

    为什么需要：下载入口是浏览器原生导航（``<a href target=_blank>``），导航请求
    **不会带 Authorization 头**，而会话 token 只在 sessionStorage → 直接点下载
    必然 401（2026-12-14 线上缺陷）。前端先带 Bearer 调本端点换票，再把票据放
    query 走原生下载，浏览器流式落盘、不占应用内存。

    票据默认 60 秒有效、一次性消费、绑定 task_id+user_id；校验通过后仍走
    ``_own_task_or_404`` 做归属校验，不放大任何权限。
    """
    task = _own_task_or_404(db, task_id, login)
    _assert_downloadable(db, task)
    t = ticket_mod.issue(login.user_id, task_id)
    return {
        "ticket": t,
        "url": f"/api/v1/wecom/exports/{task_id}/download?ticket={t}",
        "expires_in": ticket_mod.TICKET_TTL_SECONDS,
    }


# ---------------------------------------------------------------------------
# GET /{task_id}/download 下载
# ---------------------------------------------------------------------------
@router.get("/{task_id}/download", summary="下载导出文件（流式）")
def download_export(
    task_id: int,
    ticket: Optional[str] = Query(
        default=None,
        description="一次性下载票据（浏览器原生下载用）；不带则需 Authorization: Bearer",
    ),
    authorization: Optional[str] = Header(default=None, description="Bearer 不透明 token"),
    db: Session = Depends(get_db),
) -> FileResponse:
    """下载已完成的导出文件。

    两种凭证二选一：
    - ``?ticket=``：前端换票后走浏览器原生下载（导航请求无法带 Authorization 头）；
    - ``Authorization: Bearer``：脚本 / 端到端测试直连（原有行为不变）。

    共同约束：
    - 仅提交人本人可下载（防任务 id 猜测导致越权下载他人数据）
    - FileResponse 走文件流，62 万行 CSV（数百 MB）也不占应用内存
    - 文件名含中文 → RFC 5987 编码（filename*），避免 latin-1 编码报错
    """
    if ticket:
        try:
            uid = ticket_mod.verify(ticket, task_id)
        except ticket_mod.TicketError as exc:
            # 票据问题一律 403 + 统一文案：不区分「过期/已用/签名错」，避免被用来探测
            raise HTTPException(status_code=403, detail="下载凭证无效或已过期，请重新点击下载") from exc
        user = db.get(SystemUser, uid)
        if user is None or user.status != 1 or user.deleted == 1:
            raise HTTPException(status_code=401, detail="账号不可用，请联系管理员")
        login = build_login_user(db, user)
    else:
        login = authenticate(db, authorization)  # 401 语义与 require_auth 完全一致

    task = _own_task_or_404(db, task_id, login)
    _assert_downloadable(db, task)
    from pathlib import Path

    path = Path(task.file_path)
    if not path.exists():
        # 文件被手工清理但任务仍是 success → 纠正状态，避免前端一直显示可下载
        task.status = "expired"
        task.file_path = None
        db.commit()
        raise HTTPException(status_code=410, detail="导出文件已不存在，请重新导出")

    filename = task.file_name or path.name
    encoded = quote(filename)
    return FileResponse(
        path=str(path),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded}",
            "Cache-Control": "no-store",
        },
    )


# ---------------------------------------------------------------------------
# DELETE /{task_id} 删除任务
# ---------------------------------------------------------------------------
@router.delete("/{task_id}", summary="删除导出任务（清理文件）")
def delete_export(
    task_id: int,
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
) -> dict:
    """逻辑删除任务记录并清理磁盘文件（running 任务删除不影响后台执行，产物仍会被清理）。"""
    task = _own_task_or_404(db, task_id, login)
    if task.file_path:
        from pathlib import Path

        engine._cleanup_file(Path(task.file_path))
    task.deleted = 1
    task.file_path = None
    db.commit()
    return {"deleted": True, "id": task_id}
