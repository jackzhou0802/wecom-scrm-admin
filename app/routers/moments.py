# -*- coding: utf-8 -*-
"""朋友圈任务 API 路由（前缀 /api/v1/wecom/moments，PRD §3.4 P-01/P-02/P-03）。

| 接口 | 方法 | 说明 |
|---|---|---|
| /upload | POST | 素材上传（base64 JSON 方案 A；media/upload_attachment attachment_type=1；media_id 3 天有效） |
| / | POST | 创建任务（附件三选一双保险 + 行级校验；**只发一次 add_moment_task 出站**，返回 jobid 落 submitting） |
| / | GET | 任务列表分页（本地表为主数据源；行级=创建人可见域） |
| /{id} | GET | 任务详情（配置 + 回执三要素 + 成员状态表 + invalid_* 警示；404 防探测） |
| /{id}/send-result | GET | 送达客户明细分页（客户名本地批量解析） |
| /{id}/refresh | POST | 手动刷新（submitting→阶段 A；created/confirming/partial/done→阶段 B；复用后台轮询同一函数） |
| /sync-list | POST | get_moment_list 对账（回填 + 差异显式告警；结构认不出 502 SHAPE） |
| /alerts | GET | 朋友圈预警列表分页（内嵌区块；行级 = 可见门店 ∪ 可见任务） |
| /evaluate-alerts | POST | 手动评估预警（口径 = WorkBuddy 朋友圈日报任务三规则的本地数据代理） |
| /alerts/{id}/ack | POST | 标记预警已处理（幂等） |

feat/moment-alert-dashboard（2026-11-30）：
- 主列表进详情数据（三要素 + 发表率 + 门店列）+ summary 看板汇总（整个筛选集）
- 行级 = 创建人可见域 ∪ 门店命中（wecom_moment_task_store；任一执行成员
  归属可见门店即可见，_store_hit_cond 唯一判定，列表/详情/预警三处共用）
- 新增门店筛选（store_dept_id 下拉，域外门店 → 恒空哨兵）

⚠️ 路由顺序：POST /sync-list 声明在 /{task_id} 动态路径之前（moment_design §4）。

权限（PRD §2.2）：
- 创建/上传/对账：wecom:moment:create（admin/ops_manager/store_leader/ops_specialist）
- 查看（列表/详情/送达明细/手动刷新）：wecom:moment:read（五角色含 viewer，不含 wecom_member）

行级数据权限（PRD §2.3，与 msg_tasks 一致）：
- 任务可见 ⟺ 创建者=本人 或 创建者绑定的后台账号 ∈ 可见域成员
  （visible_task_creators，admin 全量）；详情 404 防探测（不存在与不可见
  响应逐字节一致）
- 创建时 sender_userids 必须在职且 ∈ 可见域（否则 400/403，不泄露可见域细节）
- visible_tag_list 是标签圈选，由企微侧执行，本地不做行级预过滤（口径同群发 tag/all）

⚠️ add_moment_task 是异步接口：成功仅返回 jobid（24h 有效），任务落 submitting；
moment_id 由后台轮询（app/sync/moment_poller.py 阶段 A）经 get_moment_task_result
取得后才进入「待发表」。创建端点 P95 ≤3s（企微侧耗时除外）：只发一次出站 +
一次任务落库 + 一次审计写，不等待创建结果。
"""
import asyncio
import base64
import binascii
import json
import logging
import time as time_mod
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import case, exists, func, or_, select
from sqlalchemy.orm import Session

from app import schemas
from app.audit import log_access
from app.data_scope import VisibleScope, get_visible_scope, visible_task_creators
from app.db import get_db
from app.models import (
    SystemAuthLog,
    WeComCustomer,
    WeComDepartment,
    WeComMember,
    WeComMomentAlert,
    WeComMomentReceipt,
    WeComMomentSendDetail,
    WeComMomentStoreDaily,
    WeComMomentTask,
    WeComMomentTaskStore,
)
from app.moment_alerts import evaluate_moment_alerts, sync_task_stores
from app.moment_contracts import (
    MOMENT_MEDIA_TTL_SECONDS,
    MOMENT_SYNC_WINDOW_DAYS,
    MOMENT_UPLOAD_MAX_BYTES,
    MOMENT_UPLOAD_MIN_BYTES,
    MomentContractError,
)
from app.rbac import (
    PERM_ALERT_HANDLE,
    PERM_MOMENT_CREATE,
    PERM_MOMENT_READ,
    LoginUser,
    require_auth,
    require_perm,
)
from app.sync.moment_display import run_moment_display_sync
from app.sync.moment_receipt import (
    build_moment_client,
    is_suspicious_empty,
    refresh_moment_task,
    resolve_moment_job,
    sync_moment_list,
)
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.moments")

router = APIRouter(prefix="/api/v1/wecom/moments", tags=["触达运营·朋友圈"])

# 404 防探测：不存在与不可见共用常量消息（不回显任务 id，响应逐字节一致）
MOMENT_TASK_NOT_FOUND_MSG = "朋友圈任务不存在"

# SHAPE 显式失败文案（D2/D3：绝不静默按空结果处理）
MOMENT_SHAPE_ERROR_MSG = "企微朋友圈接口返回结构无法识别，已拒绝按空结果处理"

# 企微频控错误码（10 条/分钟 / 并发 ≤1）→ 409 提示稍后重试
MOMENT_RATE_LIMIT_ERRCODES = (45009, 45033)

# 素材扩展名白名单（朋友圈只支持图片 jpg/png 与视频 mp4；官方 95098）
MOMENT_UPLOAD_EXTENSIONS: Dict[str, tuple] = {
    "image": (".jpg", ".jpeg", ".png"),
    "video": (".mp4",),
}
_MOMENT_CONTENT_TYPES: Dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".mp4": "video/mp4",
}

# 文案摘要长度（列表列）
TEXT_SUMMARY_LIMIT = 50


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _parse_json_list(raw: Optional[str]) -> List[str]:
    """解析任务 JSON 列表字段（损坏数据 → 空列表）。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if not isinstance(data, list):
            return []
        return [str(x) for x in data if x]
    except (TypeError, ValueError):
        return []


def _parse_json(raw: Optional[str]) -> Optional[list]:
    """解析任务 JSON 对象/数组字段（损坏数据 → None）。"""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, (list, dict)) else None
    except (TypeError, ValueError):
        return None


def _member_names(db: Session, userids: List[str]) -> Dict[str, str]:
    """成员 userid → 姓名映射（批量一次查询，防 N+1）。"""
    if not userids:
        return {}
    rows = db.execute(
        select(WeComMember.wecom_userid, WeComMember.name).where(
            WeComMember.wecom_userid.in_(userids)
        )
    ).all()
    return {uid: (name or "") for uid, name in rows}


def _visible_scope_label(task: WeComMomentTask) -> str:
    """可见范围摘要（官方 visible_range 语义：tag_list 非空=部分可见，空=公开）。"""
    tags = _parse_json_list(task.visible_tag_list)
    if tags:
        return f"部分可见·{len(tags)} 个标签"
    return "公开"


def _visible_creator_names(
    db: Session, login: LoginUser, scope: VisibleScope
) -> Optional[Set[str]]:
    """行级：任务创建者可见集合（None=ALL 不限）。"""
    return visible_task_creators(db, scope, login.username)


def _visible_store_ids(db: Session, scope: VisibleScope) -> Optional[frozenset]:
    """可见门店（本地部门 id）集合：可见部门 ∩ is_store=1；None=不限（ALL）。

    口径与 stats._visible_store_ids 一致（独立实现防 stats↔groups 循环依赖）。
    """
    if scope.dept_ids is None:
        return None
    rows = db.execute(
        select(WeComDepartment.id).where(
            WeComDepartment.id.in_(scope.dept_ids or {-1}),
            WeComDepartment.is_store == 1,
        )
    ).scalars()
    return frozenset(rows)


def _task_store_ids(db: Session, task_id: int) -> Set[int]:
    """任务的门店本地部门 id 集合（wecom_moment_task_store）。"""
    return set(
        db.execute(
            select(WeComMomentTaskStore.store_dept_id).where(
                WeComMomentTaskStore.moment_task_id == task_id
            )
        ).scalars()
    )


def _store_names(db: Session, dept_ids) -> Dict[int, str]:
    """门店部门 id → 门店名映射（store_name 优先，回退部门名）。"""
    ids = list({d for d in dept_ids if d})
    if not ids:
        return {}
    rows = db.execute(
        select(WeComDepartment.id, WeComDepartment.name, WeComDepartment.store_name).where(
            WeComDepartment.id.in_(ids)
        )
    ).all()
    return {rid: (store_name or name or "") for rid, name, store_name in rows}


def _store_hit_cond(db: Session, login: LoginUser, scope: VisibleScope):
    """门店维度可见条件（feat/moment-alert-dashboard）：

    任务可见 ⟺ 创建人 ∈ 可见创建者域 **或** 任务任一执行成员命中可见门店
    （EXISTS wecom_moment_task_store.store_dept_id IN 可见门店；2026-11-30 用户裁决）。
    scope 为 ALL 时返回 None（调用方不加条件）；否则返回 or_ 条件
    （无可见门店时退化为纯创建人条件，与 1415 版行为一致）。
    """
    if scope.wecom_userids is None:
        return None
    names = _visible_creator_names(db, login, scope) or {login.username}
    conds = [WeComMomentTask.creator.in_(names)]
    visible_stores = _visible_store_ids(db, scope)
    if visible_stores:
        conds.append(
            exists(
                select(WeComMomentTaskStore.id).where(
                    WeComMomentTaskStore.moment_task_id == WeComMomentTask.id,
                    WeComMomentTaskStore.store_dept_id.in_(sorted(visible_stores)),
                )
            )
        )
    return or_(*conds)


def _load_task_or_404(
    db: Session, task_id: int, login: LoginUser, scope: VisibleScope
) -> WeComMomentTask:
    """取任务 + 行级 404 防探测（不存在与不可见逐字节一致）。

    行级 = 创建人可见域 ∪ 门店命中（任一执行成员归属可见门店即可见，
    与列表接口 _store_hit_cond 同一判定，防止列表可见但详情 404）。
    """
    task = db.get(WeComMomentTask, task_id)
    if task is None or (task.deleted or 0) == 1:
        raise HTTPException(status_code=404, detail=MOMENT_TASK_NOT_FOUND_MSG)
    if scope.wecom_userids is not None:
        cond = _store_hit_cond(db, login, scope)
        if cond is not None:
            visible = db.execute(
                select(WeComMomentTask.id).where(
                    WeComMomentTask.id == task.id, cond
                )
            ).scalar_one_or_none()
            if visible is None:
                raise HTTPException(status_code=404, detail=MOMENT_TASK_NOT_FOUND_MSG)
    return task


def _page_receipt_stats(
    db: Session, task_ids: List[int]
) -> Dict[int, Dict[str, int]]:
    """批量任务回执聚合：{task_id: {published, receipts}}（防 N+1，一次分组查询）。"""
    result: Dict[int, Dict[str, int]] = {}
    if not task_ids:
        return result
    rows = db.execute(
        select(
            WeComMomentReceipt.moment_task_id,
            WeComMomentReceipt.publish_status,
            func.count(),
        )
        .where(WeComMomentReceipt.moment_task_id.in_(task_ids))
        .group_by(WeComMomentReceipt.moment_task_id, WeComMomentReceipt.publish_status)
    ).all()
    for tid, pub_status, cnt in rows:
        bucket = result.setdefault(tid, {"published": 0, "receipts": 0})
        bucket["receipts"] += int(cnt or 0)
        if (pub_status or 0) == 1:
            bucket["published"] += int(cnt or 0)
    return result


def _page_touch_stats(db: Session, task_ids: List[int]) -> Dict[int, int]:
    """批量任务送达客户人次：优先读任务冗余计数列（0014，<5ms）；

    窗口内计数全为 0（从未重算过，如迁移刚上线的瞬间）→ 回退实时聚合保证正确性。
    """
    if not task_ids:
        return {}
    rows = db.execute(
        select(WeComMomentTask.id, WeComMomentTask.delivered_cnt_total)
        .where(WeComMomentTask.id.in_(task_ids))
    ).all()
    stats = {tid: int(c or 0) for tid, c in rows}
    if not any(stats.values()):
        rows = db.execute(
            select(WeComMomentSendDetail.moment_task_id, func.count())
            .where(WeComMomentSendDetail.moment_task_id.in_(task_ids))
            .group_by(WeComMomentSendDetail.moment_task_id)
        ).all()
        stats = {tid: int(cnt or 0) for tid, cnt in rows}
    return stats


def _task_item(
    task: WeComMomentTask,
    receipt_stat: Dict[str, int],
    touched: int,
    store_ids: List[int],
    store_name_map: Dict[int, str],
) -> schemas.MomentTaskItem:
    """任务 ORM → 列表项（详情数据进主列表：三要素 + 发表率 + 门店列）。

    total_members 口径与详情页 _stats 一致：max(执行成员, 回执成员, sender_count)。
    """
    senders = _parse_json_list(task.sender_userids)
    total_members = max(len(senders), receipt_stat.get("receipts", 0), task.sender_count or 0)
    published = receipt_stat.get("published", 0)
    unpublished = max(total_members - published, 0)
    publish_rate = round(published / total_members * 100, 1) if total_members else None
    return schemas.MomentTaskItem(
        id=task.id,
        task_name=task.task_name,
        status=task.status or "submitting",
        jobid=task.jobid,
        moment_id=task.moment_id,
        fail_errcode=task.fail_errcode,
        fail_errmsg=task.fail_errmsg,
        text_summary=(task.text_content or "")[:TEXT_SUMMARY_LIMIT],
        sender_count=task.sender_count or 0,
        attachment_type=task.attachment_type,
        visible_scope=_visible_scope_label(task),
        suspicious_empty=is_suspicious_empty(task),
        creator_name=task.creator or "",
        last_receipt_time=task.last_receipt_time,
        create_time=task.create_time,
        published_members=published,
        unpublished_members=unpublished,
        touched_customers=touched,
        publish_rate=publish_rate,
        store_names=[store_name_map.get(sid, f"门店{sid}") for sid in store_ids],
        store_dept_ids=store_ids,
    )


def _stats(db: Session, task: WeComMomentTask) -> schemas.MomentTaskStats:
    """回执三要素（PRD §3.4.3：已发表成员数 / 送达客户数 / 未发表成员数）。"""
    senders = _parse_json_list(task.sender_userids)
    receipts = db.execute(
        select(WeComMomentReceipt).where(WeComMomentReceipt.moment_task_id == task.id)
    ).scalars().all()
    total = max(len(senders), len(receipts), task.sender_count or 0)
    published = sum(1 for r in receipts if (r.publish_status or 0) == 1)
    touched = db.execute(
        select(func.count()).select_from(WeComMomentSendDetail).where(
            WeComMomentSendDetail.moment_task_id == task.id,
        )
    ).scalar() or 0
    return schemas.MomentTaskStats(
        total_members=total,
        published_members=published,
        unpublished_members=max(total - published, 0),
        touched_customers=touched,
    )


def _flatten_invalid_list(raw: Optional[str], inner_key: str) -> Optional[List[str]]:
    """拍平官方 invalid_* 快照（§10.3.2：取 user_list / tag_list 扁平字符串列表）。

    存储（§3.1）保留官方原始结构 dict 快照；响应按 §10 前端契约拍平为
    `list[str]`（空列表返回 None，不渲染告警行）。
    """
    data = _parse_json(raw)
    if not isinstance(data, dict):
        return None
    inner = data.get(inner_key)
    if not isinstance(inner, list):
        return None
    flat = [str(x) for x in inner if x]
    return flat or None


def _audit(
    db: Session, login: LoginUser, action: str, status: int, remark: str
) -> None:
    """操作审计（与业务写入同事务提交；remark ≤255 字符）。"""
    db.add(
        SystemAuthLog(
            username=login.username[:64],
            action=action,
            status=status,
            remark=remark[:255],
        )
    )


def _client_payload_attachments(
    attachments: List[schemas.MomentAttachment],
) -> List[Dict]:
    """MomentAttachment → 官方 add_moment_task 附件结构（msgtype + 专属子对象）。"""
    payload: List[Dict] = []
    for a in attachments:
        if a.msgtype == "image":
            payload.append({"msgtype": "image", "image": {"media_id": a.media_id}})
        elif a.msgtype == "video":
            payload.append({"msgtype": "video", "video": {"media_id": a.media_id}})
        else:
            payload.append({
                "msgtype": "link",
                "link": {"title": a.title, "url": a.url, "media_id": a.media_id},
            })
    return payload


# ---------------------------------------------------------------------------
# POST /sync-list 列表对账（⚠️ 声明在 /{task_id} 动态路径之前）
# ---------------------------------------------------------------------------
@router.post(
    "/sync-list",
    response_model=schemas.MomentSyncListResponse,
    summary="列表对账（get_moment_list 按 moment_id 匹配回填 + 差异显式告警）",
)
async def sync_moment_list_api(
    body: Optional[schemas.MomentSyncListRequest] = None,
    login: LoginUser = Depends(require_perm(PERM_MOMENT_CREATE)),
    db: Session = Depends(get_db),
) -> schemas.MomentSyncListResponse:
    req = body or schemas.MomentSyncListRequest()
    end_ts = int(req.end_time) if req.end_time else int(time_mod.time())
    start_ts = int(req.start_time) if req.start_time else end_ts - MOMENT_SYNC_WINDOW_DAYS * 86400
    if end_ts - start_ts > MOMENT_SYNC_WINDOW_DAYS * 86400:
        raise HTTPException(
            status_code=400,
            detail=f"对账时间跨度不能超过 {MOMENT_SYNC_WINDOW_DAYS} 天（企微 get_moment_list 限制）",
        )
    if start_ts >= end_ts:
        raise HTTPException(status_code=400, detail="对账起始时间必须早于截止时间")

    try:
        client = build_moment_client(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        summary = await sync_moment_list(db, client, start_ts, end_ts, import_missing=req.import_missing)
    except MomentContractError:
        # D3-①：结构认不出 → 对账显式失败（502 SHAPE），绝不静默成功
        logger.error("朋友圈对账：企微返回结构无法识别（SHAPE），已拒绝按空结果处理")
        raise HTTPException(status_code=502, detail=MOMENT_SHAPE_ERROR_MSG) from None
    except WeComApiError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"企微对账接口调用失败（errcode={exc.errcode}）",
        ) from exc

    _audit(
        db, login, "moment_list_sync", 1,
        f"朋友圈列表同步 start={start_ts} end={end_ts} fetched={summary.fetched} "
        f"matched={summary.matched} missing={summary.missing} imported={summary.imported} "
        f"suspicious={summary.suspicious}",
    )
    db.commit()
    return schemas.MomentSyncListResponse(
        fetched=summary.fetched,
        matched=summary.matched,
        missing=summary.missing,
        imported=summary.imported,
        suspicious_empty=summary.suspicious,
        message=summary.message,
    )


# ---------------------------------------------------------------------------
# POST /upload 素材上传（方案 A：base64 JSON → media/upload_attachment）
# ---------------------------------------------------------------------------
@router.post(
    "/upload",
    response_model=schemas.MomentUploadResponse,
    status_code=201,
    summary="上传朋友圈素材（media_id 3 天有效；仅图片/视频）",
)
async def upload_moment_media(
    body: schemas.MomentUploadRequest,
    login: LoginUser = Depends(require_perm(PERM_MOMENT_CREATE)),
    db: Session = Depends(get_db),
) -> schemas.MomentUploadResponse:
    # ---------------- ① 本地强校验（越限不出站） ----------------
    ext = "." + (body.filename.rsplit(".", 1)[-1].lower() if "." in body.filename else "")
    allowed_exts = MOMENT_UPLOAD_EXTENSIONS.get(body.media_type, ())
    if ext not in allowed_exts:
        raise HTTPException(
            status_code=400,
            detail=(
                f"素材类型不符：{body.media_type} 仅支持 "
                f"{'/'.join(allowed_exts)} 文件（朋友圈只支持图片与视频）"
            ),
        )
    try:
        content = base64.b64decode(body.content_base64.strip(), validate=False)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="素材内容 base64 解码失败") from exc
    size = len(content)
    if size < MOMENT_UPLOAD_MIN_BYTES:
        raise HTTPException(status_code=400, detail=f"素材文件过小（官方要求 >{MOMENT_UPLOAD_MIN_BYTES} 字节）")
    if size > MOMENT_UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"素材文件过大：{size} 字节 > 上限 {MOMENT_UPLOAD_MAX_BYTES} 字节（10MB）",
        )
    content_type = (body.content_type or "").strip() or _MOMENT_CONTENT_TYPES.get(ext, "application/octet-stream")

    # ---------------- ② 出站（media/upload_attachment attachment_type=1） ----------------
    try:
        client = build_moment_client(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        resp = await client.upload_attachment(
            body.media_type, body.filename, content, content_type
        )
    except WeComApiError as exc:
        if exc.error_type == "unknown":
            # 客户端前置校验类错误 → 400（可操作文案）
            raise HTTPException(status_code=400, detail=exc.errmsg or "素材文件非法") from exc
        raise HTTPException(
            status_code=502,
            detail=f"企微素材上传失败（errcode={exc.errcode}）",
        ) from exc
    except MomentContractError:
        raise HTTPException(status_code=502, detail=MOMENT_SHAPE_ERROR_MSG) from None

    media_id = resp.get("media_id") or ""
    created_at = resp.get("created_at")
    if not media_id:
        raise HTTPException(status_code=502, detail=MOMENT_SHAPE_ERROR_MSG)

    # ---------------- ③ 审计（与业务写入同事务） ----------------
    _audit(
        db, login, "moment_media_upload", 1,
        f"上传朋友圈素材 media_type={body.media_type} filename={body.filename[:64]} "
        f"size={size} media_id={media_id[:32]}",
    )
    db.commit()
    return schemas.MomentUploadResponse(
        media_id=media_id,
        media_type=str(resp.get("type") or body.media_type),
        created_at=created_at if isinstance(created_at, int) else None,
        expires_hint=f"素材 media_id 约 {MOMENT_MEDIA_TTL_SECONDS // 86400} 天内有效，请在有效期内提交创建任务",
    )


# ---------------------------------------------------------------------------
# POST / 创建朋友圈任务（只发一次出站，落 submitting，返回 jobid）
# ---------------------------------------------------------------------------
@router.post(
    "",
    response_model=schemas.MomentTaskCreateResponse,
    status_code=201,
    summary="创建朋友圈任务（异步：返回 jobid 落 submitting，不等待企微创建结果）",
)
async def create_moment_task(
    body: schemas.MomentTaskCreateRequest,
    login: LoginUser = Depends(require_perm(PERM_MOMENT_CREATE)),
    db: Session = Depends(get_db),
) -> schemas.MomentTaskCreateResponse:
    scope = get_visible_scope(login, db)

    # ---------------- ① 执行成员校验：在职 + 可见域 ----------------
    sender_userids = [u for u in body.sender_userids if u]
    if not sender_userids:
        raise HTTPException(status_code=400, detail="执行成员不可为空")
    member_rows = db.execute(
        select(WeComMember.wecom_userid, WeComMember.status).where(
            WeComMember.wecom_userid.in_(sender_userids)
        )
    ).all()
    member_map = {uid: (status if status is not None else 0) for uid, status in member_rows}
    not_in_service = [u for u in sender_userids if member_map.get(u, 0) != 1]
    if not_in_service:
        raise HTTPException(
            status_code=400,
            detail=f"执行成员不存在或已离职：{', '.join(not_in_service[:5])}"
            f"（共 {len(not_in_service)} 人），请先同步通讯录或调整名单",
        )
    if scope.wecom_userids is not None:
        out_of_scope = [u for u in sender_userids if u not in (scope.wecom_userids or set())]
        if out_of_scope:
            # 越权圈选执行成员：403（不泄露可见域细节）
            raise HTTPException(
                status_code=403,
                detail=f"存在不可见的执行成员（{len(out_of_scope)} 人），请调整执行名单",
            )
    # visible_tag_list 是标签圈选，由企微侧执行，本地不做行级预过滤
    # （口径同群发 tag/all，联调固化注释）

    # ---------------- ② 出站：add_moment_task（仅一次，不等待结果） ----------------
    try:
        client = build_moment_client(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    attachments_payload = _client_payload_attachments(body.attachments)
    jobid = ""
    fail_errcode: Optional[int] = None
    fail_errmsg: Optional[str] = None
    try:
        resp = await client.add_moment_task(
            text=body.text,
            attachments=attachments_payload,
            sender_userids=sender_userids,
            sender_department_ids=None,   # 本期不入参（department_list 预留，决策 #13）
            visible_tag_list=body.visible_tag_list,
        )
        jobid = str(resp.get("jobid") or "")
        if not jobid:
            raise WeComApiError(None, "add_moment_task 未返回 jobid", "unknown")
    except WeComApiError as exc:
        if exc.errcode in MOMENT_RATE_LIMIT_ERRCODES:
            # 企微频控（10 条/分钟 / 并发 ≤1）：409 提示稍后重试（不落任务行，
            # 用户重试即可；频控类失败无留存价值）
            raise HTTPException(
                status_code=409,
                detail="企微限制 10 条/分钟且不允许并发创建，请稍后重试",
            ) from exc
        # 其余企微失败：也落库 status=failed + errcode/errmsg 可查（口径同群发）
        fail_errcode = exc.errcode
        fail_errmsg = (sanitize_errmsg(exc.errmsg, limit=255) or "") or "企微朋友圈创建失败"
    except MomentContractError:
        raise HTTPException(status_code=502, detail=MOMENT_SHAPE_ERROR_MSG) from None

    # ---------------- ③ 落库（成功=submitting；失败也创建记录可查因） ----------------
    attachment_type = body.attachments[0].msgtype if body.attachments else None
    task = WeComMomentTask(
        task_name=body.task_name,
        jobid=jobid or None,
        status="submitting" if jobid else "failed",
        text_content=body.text,
        attachments=json.dumps(
            [a.model_dump() for a in body.attachments], ensure_ascii=False
        ) if body.attachments else None,
        attachment_type=attachment_type,
        sender_userids=json.dumps(sender_userids, ensure_ascii=False),
        visible_tag_list=json.dumps(body.visible_tag_list, ensure_ascii=False)
        if body.visible_tag_list else None,
        fail_errcode=fail_errcode,
        fail_errmsg=fail_errmsg,
        sender_count=len(sender_userids),
        creator_userid=login.wecom_userid,
        creator=login.username[:64],
        updater=login.username[:64],
    )
    db.add(task)
    db.flush()  # 取 task.id：门店关联行与任务同事务落库（行级权限/门店列依赖）
    task_store_ids = sync_task_stores(db, task)  # 门店关联 = 执行成员归属门店集合
    _audit(
        db, login, "moment_task_create", 1 if jobid else 0,
        f"创建朋友圈任务 {body.task_name[:32]} senders={len(sender_userids)} "
        f"attachment_type={attachment_type or '无'} jobid={jobid or '无'} "
        f"stores={sorted(task_store_ids) if task_store_ids else '无'}",
    )
    db.commit()
    db.refresh(task)

    return schemas.MomentTaskCreateResponse(
        id=task.id,
        task_name=task.task_name,
        jobid=task.jobid,
        status=task.status or "submitting",
        fail_errcode=task.fail_errcode,
        fail_errmsg=task.fail_errmsg,
        sender_count=task.sender_count or 0,
        creator_name=task.creator or "",
        create_time=task.create_time,
        message=(
            "已提交，正在等待企微创建结果（任务为「提交中」，成员将在企微客户端确认后发表）"
            if jobid
            else f"企微朋友圈创建失败（errcode={fail_errcode}），任务已记录，可查看失败原因"
        ),
    )


# ---------------------------------------------------------------------------
# GET / 任务列表（本地表为主数据源，P-01）
# ---------------------------------------------------------------------------
@router.get("", response_model=schemas.MomentTaskListResponse, summary="朋友圈任务列表分页（本地表为主 + 行级过滤 + 看板汇总）")
def list_moment_tasks(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    keyword: Optional[str] = Query(default=None, max_length=64, description="任务名/文案关键字"),
    status: Optional[str] = Query(default=None, max_length=16, description="状态筛选（六态）"),
    store_dept_id: Optional[int] = Query(default=None, description="门店筛选（本地部门 id；下拉）"),
    create_time_start: Optional[date] = Query(default=None, description="创建时间起（含）"),
    create_time_end: Optional[date] = Query(default=None, description="创建时间止（含）"),
    login: LoginUser = Depends(require_perm(PERM_MOMENT_READ)),
    db: Session = Depends(get_db),
) -> schemas.MomentTaskListResponse:
    scope = get_visible_scope(login, db)
    stmt = select(WeComMomentTask).where(WeComMomentTask.deleted == 0)
    # 行级：创建人可见域 ∪ 门店命中（任一执行成员归属可见门店即可见，_store_hit_cond 唯一判定）
    store_cond = _store_hit_cond(db, login, scope)
    if store_cond is not None:
        stmt = stmt.where(store_cond)
    # 门店筛选 ∩ 行级可见门店（域外门店 → 恒空哨兵，防越权探测口径同 stats）
    if store_dept_id is not None:
        visible_stores = _visible_store_ids(db, scope)
        if visible_stores is not None and store_dept_id not in visible_stores:
            stmt = stmt.where(WeComMomentTask.id == -1)
        else:
            stmt = stmt.where(
                exists(
                    select(WeComMomentTaskStore.id).where(
                        WeComMomentTaskStore.moment_task_id == WeComMomentTask.id,
                        WeComMomentTaskStore.store_dept_id == store_dept_id,
                    )
                )
            )
    if status:
        stmt = stmt.where(WeComMomentTask.status == status)
    if keyword:
        stmt = stmt.where(
            or_(
                WeComMomentTask.task_name.like(f"%{keyword}%"),
                WeComMomentTask.text_content.like(f"%{keyword}%"),
            )
        )
    if create_time_start is not None:
        stmt = stmt.where(WeComMomentTask.create_time >= datetime.combine(create_time_start, time.min))
    if create_time_end is not None:
        stmt = stmt.where(WeComMomentTask.create_time <= datetime.combine(create_time_end, time.max))

    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0

    # 看板汇总（对整个筛选结果集聚合，非仅当前页；feat/moment-alert-dashboard）
    ids_scalar = stmt.with_only_columns(WeComMomentTask.id).scalar_subquery()
    receipt_count, published_sum = db.execute(
        select(
            func.count(WeComMomentReceipt.id),
            func.sum(case((WeComMomentReceipt.publish_status == 1, 1), else_=0)),
        ).where(WeComMomentReceipt.moment_task_id.in_(ids_scalar))
    ).one()
    receipt_count = int(receipt_count or 0)
    published_sum = int(published_sum or 0)
    # 送达客户人次：SUM 任务冗余计数列（0014，300 行点查 <5ms，替代扫 300 万行明细的 5s COUNT）；
    # 窗口内全为 0（未重算过）→ 回退实时 COUNT 保正确性
    touched_sum = db.execute(
        select(func.coalesce(func.sum(WeComMomentTask.delivered_cnt_total), 0))
        .where(WeComMomentTask.id.in_(ids_scalar))
    ).scalar() or 0
    if not touched_sum:
        touched_sum = db.execute(
            select(func.count())
            .select_from(WeComMomentSendDetail)
            .where(WeComMomentSendDetail.moment_task_id.in_(ids_scalar))
        ).scalar() or 0
    # 发表率（Σ已发表/Σ回执成员人次）
    publish_rate = (
        round(published_sum / receipt_count * 100, 1) if receipt_count > 0 else None
    )

    # 门店日报汇总窗口：create_time 筛选区间；缺省近 7 天 [T-7, T-1]（feat/moment-store-daily）
    today = date.today()
    default_start = today - timedelta(days=7)
    default_end = today - timedelta(days=1)
    win_start = create_time_start or default_start
    win_end = create_time_end or default_end
    visible_stores = _visible_store_ids(db, scope)

    def _msd_guard(stmt):
        """门店日报行级守卫：可见门店过滤（与 stats.py /store-daily 同语义）。"""
        if visible_stores is not None:
            stmt = stmt.where(WeComMomentStoreDaily.store_dept_id.in_(visible_stores or {-1}))
        return stmt

    msd_rows = db.execute(
        _msd_guard(
            select(
                WeComMomentStoreDaily.stat_date,
                WeComMomentStoreDaily.visible_cnt,
                WeComMomentStoreDaily.delivered_cnt,
            ).where(
                WeComMomentStoreDaily.deleted == 0,
                WeComMomentStoreDaily.stat_date >= win_start,
                WeComMomentStoreDaily.stat_date <= win_end,
            )
        )
    ).all()
    win_visible = sum(int(r[1] or 0) for r in msd_rows)
    win_delivered = sum(int(r[2] or 0) for r in msd_rows)
    deliver_rate = (
        round(win_delivered / win_visible * 100, 1) if win_visible > 0 else None
    )

    # 触达变化：当前窗口日均可见 vs 前等长窗口日均可见（剔除 0 值日；前均值≥100 才输出）
    span = (win_end - win_start).days + 1
    prev_start = win_start - timedelta(days=span)
    prev_rows = db.execute(
        _msd_guard(
            select(WeComMomentStoreDaily.stat_date, WeComMomentStoreDaily.visible_cnt).where(
                WeComMomentStoreDaily.deleted == 0,
                WeComMomentStoreDaily.stat_date >= prev_start,
                WeComMomentStoreDaily.stat_date <= win_start - timedelta(days=1),
            )
        )
    ).all()
    cur_nonzero = [int(r[1] or 0) for r in msd_rows if (r[1] or 0) > 0]
    prev_nonzero = [int(r[1] or 0) for r in prev_rows if (r[1] or 0) > 0]
    reach_change = None
    if cur_nonzero and prev_nonzero:
        prev_avg = sum(prev_nonzero) / len(prev_nonzero)
        if prev_avg >= 100:
            cur_avg = sum(cur_nonzero) / len(cur_nonzero)
            reach_change = round((cur_avg - prev_avg) / prev_avg * 100, 1)

    # 窗口内命中预警：门店级（可见门店）∪ 任务级（筛选结果集内任务）。
    # 按规则分组计数，一次查询同时产出 alert_count 与 alert_breakdown（§5.3 分解行）
    ids_scalar = stmt.with_only_columns(WeComMomentTask.id).scalar_subquery()
    alert_conds = (
        WeComMomentAlert.deleted == 0,
        or_(
            (WeComMomentAlert.moment_task_id == 0)
            & (WeComMomentAlert.alert_date >= win_start)
            & (WeComMomentAlert.alert_date <= win_end)
            & (
                WeComMomentAlert.store_dept_id.in_(visible_stores or {-1})
                if visible_stores is not None
                else True
            ),
            WeComMomentAlert.moment_task_id.in_(ids_scalar),
        ),
    )
    alert_rule_rows = db.execute(
        select(WeComMomentAlert.rule_code, func.count())
        .select_from(WeComMomentAlert)
        .where(*alert_conds)
        .group_by(WeComMomentAlert.rule_code)
    ).all()
    alert_count = sum(int(c or 0) for _, c in alert_rule_rows)
    alert_breakdown = {rc: int(c or 0) for rc, c in alert_rule_rows}

    summary = schemas.MomentListSummary(
        total=total,
        published_members=published_sum,
        unpublished_members=max(receipt_count - published_sum, 0),
        touched_customers=int(touched_sum),
        publish_rate=publish_rate,
        deliver_rate=deliver_rate,
        reach_change_pct=reach_change,
        alert_count=alert_count,
        alert_breakdown=alert_breakdown,
        window_start=win_start,
        window_end=win_end,
    )

    stmt = stmt.order_by(WeComMomentTask.create_time.desc(), WeComMomentTask.id.desc())
    rows = (
        db.execute(stmt.offset((page - 1) * page_size).limit(page_size))
        .scalars()
        .all()
    )
    # 页内批量聚合（防 N+1）：回执三要素 + 送达人次 + 门店关联
    page_ids = [r.id for r in rows]
    receipt_stats = _page_receipt_stats(db, page_ids)
    touch_stats = _page_touch_stats(db, page_ids)
    task_store_rows = db.execute(
        select(WeComMomentTaskStore.moment_task_id, WeComMomentTaskStore.store_dept_id)
        .where(WeComMomentTaskStore.moment_task_id.in_(page_ids))
        .order_by(WeComMomentTaskStore.store_dept_id.asc())
    ).all() if page_ids else []
    stores_by_task: Dict[int, List[int]] = {}
    for tid, sid in task_store_rows:
        stores_by_task.setdefault(tid, []).append(sid)
    all_store_ids = {sid for _tid, sid in task_store_rows}
    store_name_map = _store_names(db, all_store_ids)

    # has_alert 批量判定（feat/moment-store-daily）：任务级 publish_low ∪
    # 门店级三规则（alert_date=任务数据日期 且 store ∈ 任务门店）
    alert_hit_keys: Set[int] = set()
    if page_ids:
        alert_rows = db.execute(
            select(
                WeComMomentAlert.moment_task_id,
                WeComMomentAlert.alert_date,
                WeComMomentAlert.store_dept_id,
            ).where(
                WeComMomentAlert.deleted == 0,
                or_(
                    WeComMomentAlert.moment_task_id.in_(page_ids),
                    WeComMomentAlert.moment_task_id == 0,
                ),
            )
        ).all()
        # 任务级：moment_task_id 直接命中页内任务
        for tid, _adate, _sid in alert_rows:
            if tid:
                alert_hit_keys.add(tid)
        # 门店级：按 (任务数据日期, 任务门店) 匹配页内任务
        task_data_date = {}
        for r in rows:
            dt = r.wecom_create_time or r.create_time
            task_data_date[r.id] = dt.date() if dt else None
        alert_pairs = {(adate, sid) for tid, adate, sid in alert_rows if not tid}
        for r in rows:
            d0 = task_data_date.get(r.id)
            if d0 and any(
                adate == d0 and sid in stores_by_task.get(r.id, [])
                for adate, sid in alert_pairs
            ):
                alert_hit_keys.add(r.id)

    items = [
        _task_item(
            r,
            receipt_stats.get(r.id, {"published": 0, "receipts": 0}),
            touch_stats.get(r.id, 0),
            stores_by_task.get(r.id, []),
            store_name_map,
        )
        for r in rows
    ]
    for it, r in zip(items, rows):
        it.has_alert = r.id in alert_hit_keys
    return schemas.MomentTaskListResponse(
        total=total, page=page, page_size=page_size, items=items, summary=summary
    )


# ---------------------------------------------------------------------------
# 朋友圈预警（feat/moment-alert-dashboard；口径 = WorkBuddy 朋友圈日报定时任务
# warn_calc.py 三规则的本地数据代理。⚠️ 声明在 /{task_id} 动态路径之前）
# ---------------------------------------------------------------------------
@router.get(
    "/alerts",
    response_model=schemas.MomentAlertListResponse,
    summary="朋友圈预警列表（内嵌区块；行级 = 可见门店 ∪ 可见任务）",
)
def list_moment_alerts(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    alert_date: Optional[date] = Query(default=None, description="数据日期筛选（含当日）"),
    rule_code: Optional[str] = Query(default=None, max_length=32, description="规则筛选 publish_low/reach_drop/reach_spike"),
    alert_status: Optional[int] = Query(default=None, ge=0, le=3, description="处理状态 0 待处置 / 1 已处理 / 2 已忽略 / 3 已认领（V1.05 四态）"),
    store_dept_id: Optional[int] = Query(default=None, description="门店筛选（本地部门 id；任务级记录不命中门店筛选）"),
    keyword: Optional[str] = Query(default=None, max_length=64, description="门店名/任务名关键字（模糊）"),
    login: LoginUser = Depends(require_perm(PERM_MOMENT_READ)),
    db: Session = Depends(get_db),
) -> schemas.MomentAlertListResponse:
    scope = get_visible_scope(login, db)
    stmt = select(WeComMomentAlert).where(WeComMomentAlert.deleted == 0)

    # 行级：门店级记录 → store_dept_id ∈ 可见门店；任务级记录 → 关联任务可见
    #（创建人域 ∪ 任务门店命中，口径同列表 _store_hit_cond）
    if scope.wecom_userids is not None:
        visible_stores = _visible_store_ids(db, scope)
        names = _visible_creator_names(db, login, scope) or {login.username}
        conds = []
        if visible_stores:
            conds.append(WeComMomentAlert.store_dept_id.in_(sorted(visible_stores)))
        task_cond = WeComMomentTask.creator.in_(names)
        if visible_stores:
            task_cond = or_(
                task_cond,
                exists(
                    select(WeComMomentTaskStore.id).where(
                        WeComMomentTaskStore.moment_task_id == WeComMomentTask.id,
                        WeComMomentTaskStore.store_dept_id.in_(sorted(visible_stores)),
                    )
                ),
            )
        conds.append(
            WeComMomentAlert.moment_task_id.in_(
                select(WeComMomentTask.id).where(task_cond).scalar_subquery()
            )
        )
        stmt = stmt.where(or_(*conds))

    if alert_date is not None:
        stmt = stmt.where(WeComMomentAlert.alert_date == alert_date)
    if rule_code:
        stmt = stmt.where(WeComMomentAlert.rule_code == rule_code)
    if alert_status is not None:
        stmt = stmt.where(WeComMomentAlert.status == alert_status)
    if store_dept_id is not None:
        stmt = stmt.where(WeComMomentAlert.store_dept_id == store_dept_id)
    if keyword:
        stmt = stmt.where(
            or_(
                WeComMomentAlert.store_name.like(f"%{keyword}%"),
                WeComMomentAlert.task_name.like(f"%{keyword}%"),
            )
        )

    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    # 汇总（整个筛选结果集）：未处理数 + 各规则计数（只取子查询列，防笛卡尔积）
    summary_subq = stmt.with_only_columns(
        WeComMomentAlert.id, WeComMomentAlert.status, WeComMomentAlert.rule_code
    ).subquery()
    pending = db.execute(
        select(func.count()).select_from(summary_subq).where(summary_subq.c.status == 0)
    ).scalar() or 0
    by_rule_rows = db.execute(
        select(summary_subq.c.rule_code, func.count())
        .select_from(summary_subq)
        .group_by(summary_subq.c.rule_code)
    ).all()

    stmt = stmt.order_by(
        WeComMomentAlert.status.asc(),       # 未处理在前
        WeComMomentAlert.alert_date.desc(),
        WeComMomentAlert.id.desc(),
    )
    rows = (
        db.execute(stmt.offset((page - 1) * page_size).limit(page_size))
        .scalars()
        .all()
    )
    items = [
        schemas.MomentAlertItem(
            id=r.id,
            rule_code=r.rule_code,
            rule_name=r.rule_name,
            alert_date=r.alert_date,
            store_dept_id=r.store_dept_id,
            store_name=r.store_name or "",
            moment_task_id=r.moment_task_id,
            task_name=r.task_name or "",
            hit_value=r.hit_value,
            baseline_value=r.baseline_value,
            detail=r.detail or "",
            status=r.status or 0,
            handled_by=r.handled_by,
            handled_at=r.handled_at,
            handle_note=r.handle_note,
            create_time=r.create_time,
        )
        for r in rows
    ]
    return schemas.MomentAlertListResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=items,
        summary=schemas.MomentAlertSummary(
            total=total,
            pending=int(pending),
            by_rule={code: int(cnt or 0) for code, cnt in by_rule_rows},
        ),
    )


@router.post(
    "/evaluate-alerts",
    response_model=schemas.MomentAlertEvaluateResponse,
    summary="手动评估朋友圈预警（口径同定时任务；去重后仅新增）",
)
async def evaluate_moment_alerts_api(
    body: Optional[schemas.MomentAlertEvaluateRequest] = None,
    login: LoginUser = Depends(require_perm(PERM_MOMENT_CREATE)),
    db: Session = Depends(get_db),
) -> schemas.MomentAlertEvaluateResponse:
    req = body or schemas.MomentAlertEvaluateRequest()
    dates = [req.alert_date] if req.alert_date else None
    result = evaluate_moment_alerts(db, dates)
    _audit(
        db, login, "moment_alert_evaluate", 1,
        f"手动评估朋友圈预警 dates={result['dates']} created={result['created']}",
    )
    db.commit()
    return schemas.MomentAlertEvaluateResponse(
        dates=result["dates"].split(",") if result["dates"] else [],
        created=result["created"],
        message=f"评估完成（{result['dates']}），新增预警 {result['created']} 条（已有记录不覆盖不重复推送）"
        if result["created"]
        else f"评估完成（{result['dates']}），无新增预警",
    )


@router.post(
    "/alerts/{alert_id}/ack",
    response_model=schemas.MomentAlertAckResponse,
    summary="预警处置（V1.05 四态：claim/resolve/ignore；不传 body=resolve 兼容旧客户端；404 防探测）",
)
def ack_moment_alert(
    alert_id: int,
    body: Optional[schemas.MomentAlertAckRequest] = None,
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
) -> schemas.MomentAlertAckResponse:
    # 处置权限 any-of（wecom:alert:handle 或既有 wecom:moment:create）
    if not (login.has_perm(PERM_ALERT_HANDLE) or login.has_perm(PERM_MOMENT_CREATE)):
        raise HTTPException(status_code=403, detail="无处置权限（需 wecom:alert:handle）")
    action = body.action if body is not None else "resolve"
    note = (body.note or "").strip() if body is not None else ""
    if action == "ignore" and not note:
        raise HTTPException(status_code=400, detail="忽略必须填写原因")
    scope = get_visible_scope(login, db)
    alert = db.get(WeComMomentAlert, alert_id)
    if alert is None or (alert.deleted or 0) == 1:
        raise HTTPException(status_code=404, detail="朋友圈预警不存在")

    # 行级：门店级记录按可见门店；任务级记录按关联任务可见（同列表判定）
    if scope.wecom_userids is not None:
        visible_stores = _visible_store_ids(db, scope)
        ok = bool(visible_stores and alert.store_dept_id in visible_stores)
        if not ok and alert.moment_task_id:
            task = db.get(WeComMomentTask, alert.moment_task_id)
            if task is not None and (task.deleted or 0) == 0:
                ok = (
                    (task.creator or "") in (_visible_creator_names(db, login, scope) or {login.username})
                    or bool(visible_stores and (_task_store_ids(db, task.id) & set(visible_stores)))
                )
        if not ok:
            raise HTTPException(status_code=404, detail="朋友圈预警不存在")

    from app.alert_disposition import ACTION_LABELS, apply_disposition, raw_to_unified
    cur = raw_to_unified("moment", alert.status)
    target = {"claim": "claimed", "resolve": "resolved", "ignore": "ignored"}[action]
    if cur == target:
        return schemas.MomentAlertAckResponse(
            id=alert.id, status=alert.status or 0, message=f"该预警已是「{ACTION_LABELS[target]}」（幂等）"
        )
    apply_disposition(db, "moment", alert, action, note, login.username)
    alert.updater = login.username[:64]
    _audit(db, login, "moment_alert_ack", 1,
           f"朋友圈预警处置 {action} id={alert.id} rule={alert.rule_code}"
           + (f" note={note[:80]}" if note else ""))
    db.commit()
    return schemas.MomentAlertAckResponse(id=alert.id, status=alert.status or 0,
                                          message=f"已标记为「{ACTION_LABELS[target]}」")



@router.post(
    "/sync-store-daily",
    response_model=schemas.MomentStoreDailySyncResponse,
    summary="手动补拉门店日报（缺省昨日；覆盖式 upsert 幂等；拉取后紧接评估当日预警）",
)
async def sync_store_daily_api(
    body: Optional[schemas.MomentStoreDailySyncRequest] = None,
    login: LoginUser = Depends(require_perm(PERM_MOMENT_CREATE)),
    db: Session = Depends(get_db),
) -> schemas.MomentStoreDailySyncResponse:
    """手动补拉指定日期门店日报（五阶段拉取 + upsert + 预警评估，同定时任务口径）。"""
    req = body or schemas.MomentStoreDailySyncRequest()
    stat_date = req.stat_date or (date.today() - timedelta(days=1))
    try:
        client = build_moment_client(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    result = await run_moment_display_sync(db, client, stat_date=stat_date)
    alerts_created = 0
    if result["status"] != "failed":
        alerts_created = evaluate_moment_alerts(db, dates=[stat_date])["created"]
    _audit(
        db, login, "moment_store_daily_sync", 1,
        f"手动补拉门店日报 date={stat_date} status={result['status']} rows={result['rows']}",
    )
    db.commit()
    ok = result["status"] != "failed"
    return schemas.MomentStoreDailySyncResponse(
        task_id=result["task_id"], stat_date=result["stat_date"],
        status=result["status"], rows=result["rows"], alerts_created=alerts_created,
        message=(
            f"补拉完成（{stat_date}）：状态 {result['status']}，落库 {result['rows']} 行，"
            f"新增预警 {alerts_created} 条"
            if ok else f"补拉失败（{stat_date}），详见台账 wecom_moment_store_daily_task"
        ),
    )


# ---------------------------------------------------------------------------
# GET /{task_id} 任务详情（三要素 + 成员状态表 + invalid_* 警示）
# ---------------------------------------------------------------------------
@router.get("/{task_id}", response_model=schemas.MomentTaskDetail, summary="朋友圈任务详情（404 防探测）")
def get_moment_task(
    task_id: int,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_MOMENT_READ)),
    db: Session = Depends(get_db),
) -> schemas.MomentTaskDetail:
    scope = get_visible_scope(login, db)
    task = _load_task_or_404(db, task_id, login, scope)

    receipts = db.execute(
        select(WeComMomentReceipt).where(WeComMomentReceipt.moment_task_id == task.id)
        .order_by(WeComMomentReceipt.publish_status.desc(), WeComMomentReceipt.member_userid.asc())
    ).scalars().all()

    # 每成员送达客户数（一次聚合查询防 N+1）
    touch_rows = db.execute(
        select(WeComMomentSendDetail.member_userid, func.count())
        .where(WeComMomentSendDetail.moment_task_id == task.id)
        .group_by(WeComMomentSendDetail.member_userid)
    ).all()
    touch_map: Dict[str, int] = {uid: int(cnt or 0) for uid, cnt in touch_rows}

    name_map = _member_names(db, [r.member_userid for r in receipts])
    members = [
        schemas.MomentMemberStatusItem(
            member_userid=r.member_userid,
            member_name=name_map.get(r.member_userid, ""),
            publish_status=r.publish_status or 0,
            touch_count=touch_map.get(r.member_userid, 0),
            sync_time=r.sync_time,
        )
        for r in receipts
    ]

    # 关联预警记录（§5.3 抽屉展示；任务级规则命中此任务时非空）
    task_alerts = (
        db.execute(
            select(WeComMomentAlert)
            .where(
                WeComMomentAlert.moment_task_id == task.id,
                WeComMomentAlert.deleted == 0,
            )
            .order_by(WeComMomentAlert.alert_date.desc(), WeComMomentAlert.id.desc())
        )
        .scalars()
        .all()
    )

    # V1.0 M3：敏感详情页加载审计（仅成功路径记 view；404 探测不记）
    log_access(request, login, "view", "moment_detail", scope=f"task_id={task_id}")
    return schemas.MomentTaskDetail(
        id=task.id,
        task_name=task.task_name,
        jobid=task.jobid,
        moment_id=task.moment_id,
        status=task.status or "submitting",
        fail_errcode=task.fail_errcode,
        fail_errmsg=task.fail_errmsg,
        text=task.text_content,
        attachments=_parse_json(task.attachments) or [],
        attachment_type=task.attachment_type,
        sender_userids=_parse_json_list(task.sender_userids),
        visible_tag_list=_parse_json_list(task.visible_tag_list),
        visible_type=task.visible_type,
        create_type=task.create_type,
        wecom_create_time=task.wecom_create_time,
        invalid_sender_list=_flatten_invalid_list(
            task.invalid_sender_list, "user_list"
        ),
        invalid_external_contact_list=_flatten_invalid_list(
            task.invalid_external_contact_list, "tag_list"
        ),
        suspicious_empty=is_suspicious_empty(task),
        creator_name=task.creator or "",
        last_receipt_time=task.last_receipt_time,
        create_time=task.create_time,
        stats=_stats(db, task),
        members=members,
        alerts=[
            schemas.MomentAlertItem(
                id=a.id,
                rule_code=a.rule_code,
                rule_name=a.rule_name,
                alert_date=a.alert_date,
                store_dept_id=a.store_dept_id,
                store_name=a.store_name,
                moment_task_id=a.moment_task_id,
                task_name=a.task_name,
                hit_value=a.hit_value,
                baseline_value=a.baseline_value,
                detail=a.detail,
                status=a.status,
                handled_by=a.handled_by,
                handled_at=a.handled_at,
                handle_note=a.handle_note,
                create_time=a.create_time,
            )
            for a in task_alerts
        ],
    )


# ---------------------------------------------------------------------------
# GET /{task_id}/send-result 送达客户明细分页
# ---------------------------------------------------------------------------
@router.get(
    "/{task_id}/send-result",
    response_model=schemas.MomentSendResultListResponse,
    summary="送达客户明细分页（客户名本地批量解析）",
)
def list_moment_send_result(
    task_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    member_userid: Optional[str] = Query(default=None, max_length=64, description="按执行成员筛选"),
    login: LoginUser = Depends(require_perm(PERM_MOMENT_READ)),
    db: Session = Depends(get_db),
) -> schemas.MomentSendResultListResponse:
    scope = get_visible_scope(login, db)
    task = _load_task_or_404(db, task_id, login, scope)

    stmt = select(WeComMomentSendDetail).where(WeComMomentSendDetail.moment_task_id == task.id)
    if member_userid:
        stmt = stmt.where(WeComMomentSendDetail.member_userid == member_userid)
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    stmt = stmt.order_by(
        WeComMomentSendDetail.member_userid.asc(),
        WeComMomentSendDetail.target_key.asc(),
    )
    rows = (
        db.execute(stmt.offset((page - 1) * page_size).limit(page_size))
        .scalars()
        .all()
    )

    # 名称批量解析（防 N+1）：成员 / 客户
    member_map = _member_names(db, list({r.member_userid for r in rows}))
    ext_ids = [r.external_userid for r in rows if r.external_userid]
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

    items = [
        schemas.MomentSendResultItem(
            member_userid=r.member_userid,
            member_name=member_map.get(r.member_userid, ""),
            external_userid=r.external_userid,
            customer_name=customer_map.get(r.external_userid or "", "") or None,
            sync_time=r.sync_time,
        )
        for r in rows
    ]
    return schemas.MomentSendResultListResponse(
        total=total, page=page, page_size=page_size, items=items
    )


# ---------------------------------------------------------------------------
# POST /{task_id}/refresh 手动刷新（submitting→阶段 A；其余→阶段 B）
# ---------------------------------------------------------------------------
@router.post(
    "/{task_id}/refresh",
    response_model=schemas.MomentRefreshResponse,
    summary="手动刷新（复用后台轮询同一逻辑：阶段 A 创建结果 / 阶段 B 回执）",
)
async def refresh_moment_task_api(
    task_id: int,
    login: LoginUser = Depends(require_perm(PERM_MOMENT_READ)),
    db: Session = Depends(get_db),
) -> schemas.MomentRefreshResponse:
    scope = get_visible_scope(login, db)
    task = _load_task_or_404(db, task_id, login, scope)

    status = task.status or "submitting"
    if status == "failed":
        return schemas.MomentRefreshResponse(
            id=task.id, status=status,
            message="任务已失败（企微创建失败或超时），请在详情页查看失败原因后重新创建",
        )

    try:
        client = build_moment_client(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if status == "submitting":
        result = await resolve_moment_job(db, client, task)
    else:
        # created / confirming / partial / done：手动刷新允许再拉一轮（回执可能迟到）
        result = await refresh_moment_task(db, client, task)
    _audit(
        db, login, "moment_receipt_refresh", 0 if result.error else 1,
        f"手动刷新朋友圈回执 task_id={task.id} stage={result.stage} "
        f"status={task.status}{f' error={result.error}' if result.error else ''}",
    )
    db.commit()
    return schemas.MomentRefreshResponse(
        id=task.id,
        status=task.status or status,
        message=result.message(),
    )
