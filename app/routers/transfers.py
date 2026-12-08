# -*- coding: utf-8 -*-
"""客户分配/转移 API（前缀 /api/v1/wecom/transfers，W9）。

| 接口 | 方法 | 说明 |
|---|---|---|
| /pending | GET | 待分配池（本地口径：离职成员 status=0 名下客户/群；wecom:transfer:read） |
| /customer | POST | 离职分配（transfer 逐客户 errcode；wecom:transfer:exec） |
| /customer-active | POST | 在职转接（本地前置校验 + transfer；wecom:transfer:exec） |
| /group | POST | 客户群转移（groupchat/transfer failed_chat_list 语义） |
| /records | GET | 转移记录分页（行级：转移双方成员 ∈ 可见成员） |

规范来源：
- PRD §3.6 离职继承：T-01 待分配（get_unassigned_list 对账）/ T-02 执行继承
- 接口清单 §3.8：transfer 逐客户 errcode（0/81051 成功）、groupchat/transfer
  failed_chat_list（不在列表=成功）
- 数据库设计 §2.14 wecom_transfer_record（扩展 err_code/err_msg 列，逐项留痕）

安全与一致性口径：
- 分配是高危写操作：**逐项结果如实**——仅企微返回成功（errcode 0/81051）的
  客户才做本地关系即时转接；失败项保留原关系不动
- 本地即时更新语义（成功项）：
  a) 接替人已有该客户**有效**跟进行 → 原成员行 status=0（解除，保历史）
  b) 接替人仅有**已解除**行 → 原成员行解除 + 接替人行恢复 status=1
  c) 接替人无任何行 → 原成员行改写 wecom_userid/member_id 为接替人
  （规避 uk_userid_external 唯一键冲突）
- 行级：待分配池按离职成员 ∈ 可见成员；执行分配要求可见域同时覆盖
  移交方与接替方（否则 403）；记录按双方成员过滤（admin 全量）
- 写操作全部落 system_auth_log 审计（action=transfer_customer / transfer_group）
"""
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import schemas
from app.crypto import DecryptError
from app.data_scope import VisibleScope, get_visible_scope
from app.db import get_db
from app.models import (
    SystemAuthLog,
    WeComAccessConfig,
    WeComCustomer,
    WeComCustomerFollow,
    WeComGroupChat,
    WeComMember,
    WeComTransferRecord,
)
from app.rbac import (
    PERM_TRANSFER_EXEC,
    PERM_TRANSFER_READ,
    LoginUser,
    require_perm,
)
from app.sync.retry import call_with_retry
from wecom_client.contacts import WeComApiError
from wecom_client.rate_limit import get_shared_rate_limiter
from wecom_client.transfer import TRANSFER_OK_ERRCODES, TransferClient

logger = logging.getLogger("wecom.transfers")

router = APIRouter(prefix="/api/v1/wecom/transfers", tags=["客户分配/转移"])

# 企微 transfer 逐客户 errcode → 展示文案（如实透传 errcode，文案仅辅助）
_ERRCODE_TEXT: Dict[int, str] = {
    0: "接替完成",
    81051: "该客户已接替过（幂等成功）",
    81052: "原成员无此客户",
    81053: "接替成员与原成员相同",
    81054: "接替成员非该客户联系人",
}


# ---------------------------------------------------------------------------
# 内部工具：客户端构建 / 成员加载 / 行级校验
# ---------------------------------------------------------------------------
def build_transfer_client(db: Session) -> TransferClient:
    """从启用中的接入配置解密自建应用 Secret 构建 TransferClient。

    未配置 / 解密失败 → 400/500（口径同 tags.build_corptag_client）。
    """
    from app.wecom_creds import decrypt_api_secret, require_api_secret_or_400

    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    require_api_secret_or_400(cfg)
    try:
        secret = decrypt_api_secret(cfg)
    except DecryptError as exc:
        raise HTTPException(status_code=500, detail="配置密文解密失败（KEK 不匹配？）") from exc
    # 性能审查 P2-9：直连点统一注入共享限流器（原先零防护出站）
    return TransferClient(cfg.id, cfg.corp_id, secret, rate_limiter=get_shared_rate_limiter())


def _load_member(db: Session, userid: str) -> WeComMember:
    """按 userid 加载本地成员；不存在 → 404（防探测返回具体对象缺失）。"""
    member = db.execute(
        select(WeComMember).where(
            WeComMember.wecom_userid == userid, WeComMember.deleted == 0
        )
    ).scalar_one_or_none()
    if member is None:
        raise HTTPException(status_code=404, detail=f"成员 {userid} 不存在，请先同步通讯录")
    return member


def _member_name(db: Session, userid: str, cache: Dict[str, str]) -> str:
    """成员姓名（带请求内缓存）。"""
    if userid in cache:
        return cache[userid]
    row = db.execute(
        select(WeComMember.name).where(WeComMember.wecom_userid == userid)
    ).scalar_one_or_none()
    cache[userid] = row or userid
    return cache[userid]


def _check_scope_covers(scope: VisibleScope, *userids: str) -> None:
    """行级：可见域必须同时覆盖给定成员（ALL 档不限）→ 否则 403。"""
    if scope.wecom_userids is None:
        return
    missing = [u for u in userids if u not in scope.wecom_userids]
    if missing:
        raise HTTPException(
            status_code=403,
            detail=f"无权操作成员 {', '.join(missing)}（仅可见域内成员可执行分配/转移）",
        )


def _apply_local_transfer(
    db: Session,
    from_row: WeComCustomerFollow,
    to_userid: str,
    to_member: Optional[WeComMember],
    now: datetime,
) -> str:
    """成功项的本地关系即时转接（返回 local_action 供逐项结果展示）。

    - a) 接替人已有有效行 → 原行解除（status=0，保历史）
    - b) 接替人仅有已解除行 → 原行解除 + 接替人行恢复（status=1）
    - c) 接替人无任何行 → 原行改写为接替人（wecom_userid/member_id）
    （规避 uk_userid_external 唯一键冲突；local_remark 属客户维度不受影响）
    """
    to_row = db.execute(
        select(WeComCustomerFollow).where(
            WeComCustomerFollow.wecom_userid == to_userid,
            WeComCustomerFollow.external_userid == from_row.external_userid,
        )
    ).scalar_one_or_none()
    if to_row is not None:
        # a/b：原行解除（不删，保留历史轨迹）
        from_row.status = 0
        from_row.sync_time = now
        db.add(from_row)
        if to_row.status == 0:
            to_row.status = 1
            to_row.sync_time = now
            db.add(to_row)
            return "released+reactivated"
        return "released"
    # c：原行改写为接替人（该客户下接替人无行 → 不撞 uk_userid_external）
    from_row.wecom_userid = to_userid
    if to_member is not None:
        from_row.member_id = to_member.id
    from_row.sync_time = now
    db.add(from_row)
    return "rewritten"


def _record(
    db: Session,
    *,
    transfer_type: str,
    external_userid: str,
    chat_id: str,
    from_userid: str,
    to_userid: str,
    status: str,
    err_code: Optional[int],
    err_msg: Optional[str],
    operator: str,
    now: datetime,
) -> None:
    """落一条转移记录（逐项留痕）。"""
    db.add(WeComTransferRecord(
        transfer_type=transfer_type,
        external_userid=(external_userid or "")[:64],
        chat_id=(chat_id or "")[:64],
        from_userid=from_userid[:64],
        to_userid=to_userid[:64],
        status=status,
        err_code=err_code,
        err_msg=(err_msg or "")[:255] or None,
        sync_time=now,
        creator=operator[:64], updater=operator[:64],
    ))


# ---------------------------------------------------------------------------
# GET /pending 待分配池（本地口径）
# ---------------------------------------------------------------------------
@router.get("/pending", response_model=schemas.PendingPoolResponse,
            summary="待分配池（离职成员名下客户/群，行级按可见成员）")
def pending_pool(
    login: LoginUser = Depends(require_perm(PERM_TRANSFER_READ)),
    db: Session = Depends(get_db),
) -> schemas.PendingPoolResponse:
    """本地待分配池：通讯录同步后 status=0（离职）成员的有效跟进关系与名下群。

    - 行级：离职成员 ∈ 可见成员（admin 全量；口径同 W3 可见域）
    - 企微侧「离职成员的客户」以 get_unassigned_list 对账（防腐层能力保留），
      本地池以通讯录同步快照为准——离职判定为快照对比语义（发现滞后于实际离职）
    """
    scope = get_visible_scope(login, db)
    stmt = select(WeComMember).where(WeComMember.status == 0, WeComMember.deleted == 0)
    if scope.wecom_userids is not None:
        stmt = stmt.where(WeComMember.wecom_userid.in_(scope.wecom_userids))
    resigned = db.execute(stmt.order_by(WeComMember.wecom_userid)).scalars().all()

    name_cache: Dict[str, str] = {}
    resigned_items: List[schemas.ResignedMemberItem] = []
    customer_items: List[schemas.PendingCustomerItem] = []
    group_items: List[schemas.PendingGroupItem] = []

    for member in resigned:
        uid = member.wecom_userid
        follows = db.execute(
            select(WeComCustomerFollow.external_userid)
            .where(
                WeComCustomerFollow.wecom_userid == uid,
                WeComCustomerFollow.status == 1,
                WeComCustomerFollow.deleted == 0,
            )
        ).scalars().all()
        cust_names: Dict[str, Optional[str]] = {}
        if follows:
            rows = db.execute(
                select(WeComCustomer.external_userid, WeComCustomer.name).where(
                    WeComCustomer.external_userid.in_(follows)
                )
            ).all()
            cust_names = {r[0]: r[1] for r in rows}
        for ext in follows:
            customer_items.append(schemas.PendingCustomerItem(
                external_userid=ext,
                customer_name=cust_names.get(ext),
                from_userid=uid,
                from_name=member.name or uid,
            ))
        group_rows = db.execute(
            select(WeComGroupChat).where(
                WeComGroupChat.owner == uid,
                WeComGroupChat.status == 1,
                WeComGroupChat.deleted == 0,
            ).order_by(WeComGroupChat.member_count.desc())
        ).scalars().all()
        for g in group_rows:
            group_items.append(schemas.PendingGroupItem(
                chat_id=g.chat_id,
                group_name=g.name,
                member_count=g.member_count,
                from_userid=uid,
                from_name=member.name or uid,
            ))
        resigned_items.append(schemas.ResignedMemberItem(
            from_userid=uid,
            from_name=member.name or uid,
            customer_count=len(follows),
            group_count=len(group_rows),
        ))
        name_cache[uid] = member.name or uid

    return schemas.PendingPoolResponse(
        resigned_members=resigned_items,
        customers=customer_items,
        groups=group_items,
        total=len(customer_items) + len(group_items),
    )


# ---------------------------------------------------------------------------
# GET /pending/summary 离职继承监控总览（FR-OFF-001，V1.2）
# ---------------------------------------------------------------------------
@router.get("/pending/summary",
            response_model=schemas.TransferSummaryResponse,
            summary="离职继承监控总览（FR-OFF-001）：待继承客户/群数量、近 30 天转移完成量、离职成员缺口榜")
def transfer_summary(
    login: LoginUser = Depends(require_perm(PERM_TRANSFER_READ)),
    db: Session = Depends(get_db),
) -> schemas.TransferSummaryResponse:
    """交接缺口监控（PRD FR-OFF-001 / US-06）：待继承存量 + 处置速度。

    口径（与 /pending 待分配池完全同源，快照对比语义）：
    - 离职成员 = 通讯录同步快照 status=0 且 deleted=0（发现滞后于实际离职）；
    - 待继承客户 = 离职成员名下 status=1 有效跟进关系行（关系行口径，同 /pending）；
    - 待继承群 = 离职成员名下 status=1 有效群；
    - 近 30 天完成 = wecom_transfer_record.status=done 按类型计数（转移成功才减库存，
      pending 受理中不计）；行级 from_userid ∈ 可见成员；
    - 缺口榜 = 离职成员按待继承总量降序 top 20（定位交接缺口最大的原成员）。
    """
    scope = get_visible_scope(login, db)

    def _resigned_stmt():
        stmt = select(WeComMember).where(
            WeComMember.status == 0, WeComMember.deleted == 0)
        if scope.wecom_userids is not None:
            stmt = stmt.where(WeComMember.wecom_userid.in_(scope.wecom_userids))
        return stmt

    resigned = db.execute(_resigned_stmt()).scalars().all()
    uids = [m.wecom_userid for m in resigned]

    pending_customer_cnt = 0
    pending_group_cnt = 0
    gap_items: List[schemas.TransferGapItem] = []
    if uids:
        follow_rows = db.execute(
            select(WeComCustomerFollow.wecom_userid, func.count())
            .where(
                WeComCustomerFollow.wecom_userid.in_(uids),
                WeComCustomerFollow.status == 1,
                WeComCustomerFollow.deleted == 0,
            ).group_by(WeComCustomerFollow.wecom_userid)
        ).all()
        follow_map = {r[0]: int(r[1] or 0) for r in follow_rows}
        group_rows = db.execute(
            select(WeComGroupChat.owner, func.count())
            .where(
                WeComGroupChat.owner.in_(uids),
                WeComGroupChat.status == 1,
                WeComGroupChat.deleted == 0,
            ).group_by(WeComGroupChat.owner)
        ).all()
        group_map = {r[0]: int(r[1] or 0) for r in group_rows}
        pending_customer_cnt = sum(follow_map.values())
        pending_group_cnt = sum(group_map.values())
        for m in resigned:
            uid = m.wecom_userid
            c, g = follow_map.get(uid, 0), group_map.get(uid, 0)
            if c or g:
                gap_items.append(schemas.TransferGapItem(
                    from_userid=uid, from_name=m.name or uid,
                    customer_count=c, group_count=g,
                    pending_total=c + g,
                ))
        gap_items.sort(key=lambda it: (-it.pending_total, it.from_userid))
        gap_items = gap_items[:20]

    # 近 30 天转移完成量（status=done；行级 from_userid ∈ 可见成员）
    since = datetime.now() - timedelta(days=30)
    def _done_cnt(transfer_type: str) -> int:
        stmt = select(func.count()).select_from(WeComTransferRecord).where(
            WeComTransferRecord.transfer_type == transfer_type,
            WeComTransferRecord.status == "done",
            WeComTransferRecord.create_time >= since,
        )
        if scope.wecom_userids is not None:
            stmt = stmt.where(WeComTransferRecord.from_userid.in_(scope.wecom_userids))
        return int(db.execute(stmt).scalar() or 0)

    return schemas.TransferSummaryResponse(
        resigned_member_cnt=len(resigned),
        pending_customer_cnt=pending_customer_cnt,
        pending_group_cnt=pending_group_cnt,
        pending_total=pending_customer_cnt + pending_group_cnt,
        done_customer_30d=_done_cnt("customer"),
        done_group_30d=_done_cnt("group"),
        gaps=gap_items,
    )


# ---------------------------------------------------------------------------
# POST /customer 离职分配（逐客户 errcode 如实透传）
# ---------------------------------------------------------------------------
async def _do_transfer_customer(
    db: Session,
    login: LoginUser,
    body: schemas.TransferCustomerRequest,
    *,
    require_from_resigned: bool,
    require_to_contact: bool,
) -> schemas.TransferCustomerResponse:
    """离职分配 / 在职转接共用实现。

    - require_from_resigned：离职分配要求移交方 status=0；在职转接要求 status=1
    - require_to_contact：在职转接本地前置校验「接替成员已是该客户联系人」
      （企微约束 errcode=81054，不满足项本地失败不出站）
    """
    scope = get_visible_scope(login, db)
    from_member = _load_member(db, body.from_userid)
    to_member = _load_member(db, body.to_userid)
    _check_scope_covers(scope, body.from_userid, body.to_userid)

    if require_from_resigned and from_member.status != 0:
        raise HTTPException(
            status_code=400,
            detail=f"成员 {body.from_userid} 为在职成员，离职分配仅针对离职成员（在职请使用在职转接）",
        )
    if not require_from_resigned and from_member.status == 0:
        raise HTTPException(
            status_code=400,
            detail=f"成员 {body.from_userid} 为离职成员（在职转接仅针对在职成员），请使用离职分配端点",
        )
    if to_member.status != 1:
        raise HTTPException(
            status_code=400,
            detail=f"接替成员 {body.to_userid} 非在职状态，不可接替客户",
        )
    if body.from_userid == body.to_userid:
        raise HTTPException(status_code=400, detail="移交方与接替方不可为同一成员")

    ext_ids = [e for e in dict.fromkeys(body.external_userids) if e]
    now = datetime.now()
    results: List[schemas.TransferResultItem] = []

    # ① 本地前置校验：移交方须有有效跟进关系（不满足项本地失败，不出站）
    valid_rows: Dict[str, WeComCustomerFollow] = {}
    for ext in ext_ids:
        follow = db.execute(
            select(WeComCustomerFollow).where(
                WeComCustomerFollow.wecom_userid == body.from_userid,
                WeComCustomerFollow.external_userid == ext,
                WeComCustomerFollow.status == 1,
            )
        ).scalar_one_or_none()
        if follow is None:
            results.append(schemas.TransferResultItem(
                external_userid=ext, status="failed",
                errmsg="原成员与该客户不存在有效跟进关系（本地校验，未出站）",
            ))
            continue
        valid_rows[ext] = follow
        if require_to_contact:
            to_follow = db.execute(
                select(WeComCustomerFollow.id).where(
                    WeComCustomerFollow.wecom_userid == body.to_userid,
                    WeComCustomerFollow.external_userid == ext,
                    WeComCustomerFollow.status == 1,
                )
            ).scalar_one_or_none()
            if to_follow is None:
                results.append(schemas.TransferResultItem(
                    external_userid=ext, status="failed",
                    errmsg="接替成员非该客户联系人（企微约束 81054，本地校验，未出站）",
                ))
                del valid_rows[ext]

    # ② 调企微 transfer（整批失败 → 逐项标记失败并如实透传 errcode）
    wecom_failed: Optional[WeComApiError] = None
    per_customer: List[Dict] = []
    if valid_rows:
        client = build_transfer_client(db)
        try:
            per_customer = await call_with_retry(
                lambda: client.transfer_customer(
                    body.from_userid, body.to_userid, list(valid_rows.keys()),
                    body.transfer_success_msg or "",
                )
            )
        except WeComApiError as exc:
            wecom_failed = exc
            logger.warning(
                "客户分配企微调用失败 operator=%s from=%s to=%s errcode=%s",
                login.username, body.from_userid, body.to_userid, exc.errcode,
            )

    err_map = {str(item.get("external_userid")): item for item in per_customer}

    # ③ 逐项判定 + 成功项本地即时更新 + 记录落库
    for ext, follow in valid_rows.items():
        if wecom_failed is not None:
            item = schemas.TransferResultItem(
                external_userid=ext, status="failed",
                errcode=wecom_failed.errcode,
                errmsg=f"{wecom_failed.errmsg}（可重试）",
            )
            _record(db, transfer_type="customer", external_userid=ext, chat_id="",
                    from_userid=body.from_userid, to_userid=body.to_userid,
                    status="failed", err_code=wecom_failed.errcode,
                    err_msg=wecom_failed.errmsg, operator=login.username, now=now)
            results.append(item)
            continue
        raw = err_map.get(ext)
        if raw is None:
            item = schemas.TransferResultItem(
                external_userid=ext, status="failed",
                errmsg="企微未返回该客户结果（结果未知，请核对后重试）",
            )
            _record(db, transfer_type="customer", external_userid=ext, chat_id="",
                    from_userid=body.from_userid, to_userid=body.to_userid,
                    status="failed", err_code=None,
                    err_msg="企微未返回逐客户结果", operator=login.username, now=now)
            results.append(item)
            continue
        errcode = int(raw.get("errcode") or 0)
        if errcode in TRANSFER_OK_ERRCODES:
            action = _apply_local_transfer(db, follow, body.to_userid, to_member, now)
            item = schemas.TransferResultItem(
                external_userid=ext, status="success", errcode=errcode,
                errmsg=_ERRCODE_TEXT.get(errcode), local_action=action,
            )
            _record(db, transfer_type="customer", external_userid=ext, chat_id="",
                    from_userid=body.from_userid, to_userid=body.to_userid,
                    status="done", err_code=errcode,
                    err_msg=_ERRCODE_TEXT.get(errcode), operator=login.username, now=now)
        else:
            item = schemas.TransferResultItem(
                external_userid=ext, status="failed", errcode=errcode,
                errmsg=_ERRCODE_TEXT.get(errcode, f"企微返回错误（errcode={errcode}）"),
            )
            _record(db, transfer_type="customer", external_userid=ext, chat_id="",
                    from_userid=body.from_userid, to_userid=body.to_userid,
                    status="failed", err_code=errcode,
                    err_msg=_ERRCODE_TEXT.get(errcode, f"企微 errcode={errcode}"),
                    operator=login.username, now=now)
        results.append(item)

    success_count = sum(1 for r in results if r.status == "success")
    failed_count = sum(1 for r in results if r.status == "failed")

    db.add(SystemAuthLog(
        username=login.username[:64],
        action="customer_transfer",
        status=1 if failed_count == 0 else 0,
        remark=(f"{'离职分配' if require_from_resigned else '在职转接'} "
                f"{body.from_userid} → {body.to_userid}：客户 {len(ext_ids)} 个，"
                f"成功 {success_count} 失败 {failed_count}")[:255],
    ))
    db.commit()

    message = "客户转移完成"
    if failed_count and not success_count:
        if wecom_failed is not None:
            message = f"客户转移失败（errcode={wecom_failed.errcode}）：{wecom_failed.errmsg}"
        else:
            message = "客户转移全部失败（本地校验未通过或企微拒绝），原关系未变更"
    elif failed_count:
        message = "客户转移部分完成，失败项原关系未变更"

    response = schemas.TransferCustomerResponse(
        from_userid=body.from_userid,
        to_userid=body.to_userid,
        results=results,
        success_count=success_count,
        failed_count=failed_count,
        message=message,
    )
    if failed_count and not success_count:
        return JSONResponse(status_code=502, content=jsonable_encoder(response))
    return response


@router.post("/customer", response_model=schemas.TransferCustomerResponse,
             summary="离职分配（transfer 逐客户 errcode，成功项本地即时转接）")
async def transfer_customer_resigned(
    body: schemas.TransferCustomerRequest,
    login: LoginUser = Depends(require_perm(PERM_TRANSFER_EXEC)),
    db: Session = Depends(get_db),
) -> schemas.TransferCustomerResponse:
    """离职成员客户分配（PRD T-02）：移交方须为离职成员（status=0）。

    - 行级：可见域须同时覆盖移交方与接替方（否则 403）
    - 逐客户 errcode 如实透传（0/81051 成功）；仅成功项做本地即时转接
    - 部分成功 → 200 + 逐项结果；全部失败 → 502 + 逐项结果
    """
    return await _do_transfer_customer(db, login, body,
                                       require_from_resigned=True,
                                       require_to_contact=False)


@router.post("/customer-active", response_model=schemas.TransferCustomerResponse,
             summary="在职转接（本地前置校验：接替人须已是客户联系人）")
async def transfer_customer_active(
    body: schemas.TransferCustomerRequest,
    login: LoginUser = Depends(require_perm(PERM_TRANSFER_EXEC)),
    db: Session = Depends(get_db),
) -> schemas.TransferCustomerResponse:
    """在职成员客户转接（接口清单 §3.8，同用 transfer 端点）。

    - 移交方须为在职成员（status=1）
    - 本地前置校验：移交方有跟进关系 + **接替方已是该客户联系人**
      （企微约束 errcode=81054；不满足项本地失败不出站）
    """
    return await _do_transfer_customer(db, login, body,
                                       require_from_resigned=False,
                                       require_to_contact=True)


# ---------------------------------------------------------------------------
# POST /group 客户群转移（failed_chat_list 语义）
# ---------------------------------------------------------------------------
@router.post("/group", response_model=schemas.TransferGroupResponse,
             summary="客户群转移（groupchat/transfer；不在 failed 列表=成功）")
async def transfer_group_owner(
    body: schemas.TransferGroupRequest,
    login: LoginUser = Depends(require_perm(PERM_TRANSFER_EXEC)),
    db: Session = Depends(get_db),
) -> schemas.TransferGroupResponse:
    """客户群转移（PRD T-02 群继承）：原群主 → 新群主。

    - 行级：可见域须同时覆盖原群主与新群主
    - 本地前置：群存在且原群主确为群主（不满足项本地失败不出站）
    - 企微返回 failed_chat_list：不在列表 = 成功 → 本地改写群主
    """
    scope = get_visible_scope(login, db)
    # 前置校验：原群主须存在于本地通讯录（不存在 → 404）。返回值用不到，但**不能删调用**。
    _load_member(db, body.from_userid)
    to_member = _load_member(db, body.new_owner)
    _check_scope_covers(scope, body.from_userid, body.new_owner)
    if to_member.status != 1:
        raise HTTPException(status_code=400, detail=f"新群主 {body.new_owner} 非在职状态，不可接管客户群")
    if body.from_userid == body.new_owner:
        raise HTTPException(status_code=400, detail="原群主与新群主不可为同一成员")

    chat_ids = [c for c in dict.fromkeys(body.chat_ids) if c]
    now = datetime.now()
    results: List[schemas.TransferGroupResultItem] = []
    valid_chats: Dict[str, WeComGroupChat] = {}
    for chat_id in chat_ids:
        chat = db.execute(
            select(WeComGroupChat).where(
                WeComGroupChat.chat_id == chat_id,
                WeComGroupChat.status == 1,
                WeComGroupChat.deleted == 0,
            )
        ).scalar_one_or_none()
        if chat is None:
            results.append(schemas.TransferGroupResultItem(
                chat_id=chat_id, status="failed", errmsg="客户群不存在或已解散（本地校验，未出站）",
            ))
            continue
        if chat.owner != body.from_userid:
            results.append(schemas.TransferGroupResultItem(
                chat_id=chat_id, status="failed",
                errmsg=f"原群主非 {body.from_userid}（当前 {chat.owner}），本地校验未通过，未出站",
            ))
            continue
        valid_chats[chat_id] = chat

    # 调企微（整批失败 → 逐项标记失败）
    wecom_failed: Optional[WeComApiError] = None
    failed_chat_list: List[str] = []
    if valid_chats:
        client = build_transfer_client(db)
        try:
            failed_chat_list = await call_with_retry(
                lambda: client.transfer_group(list(valid_chats.keys()), body.new_owner)
            )
        except WeComApiError as exc:
            wecom_failed = exc
            logger.warning(
                "客户群转移企微调用失败 operator=%s from=%s owner=%s errcode=%s",
                login.username, body.from_userid, body.new_owner, exc.errcode,
            )

    for chat_id, chat in valid_chats.items():
        if wecom_failed is not None:
            results.append(schemas.TransferGroupResultItem(
                chat_id=chat_id, status="failed",
                errmsg=f"{wecom_failed.errmsg}（可重试）",
            ))
            _record(db, transfer_type="group", external_userid="", chat_id=chat_id,
                    from_userid=body.from_userid, to_userid=body.new_owner,
                    status="failed", err_code=wecom_failed.errcode,
                    err_msg=wecom_failed.errmsg, operator=login.username, now=now)
        elif chat_id in failed_chat_list:
            results.append(schemas.TransferGroupResultItem(
                chat_id=chat_id, status="failed", errmsg="企微转移该群失败（failed_chat_list）",
            ))
            _record(db, transfer_type="group", external_userid="", chat_id=chat_id,
                    from_userid=body.from_userid, to_userid=body.new_owner,
                    status="failed", err_code=None,
                    err_msg="企微返回 failed_chat_list", operator=login.username, now=now)
        else:
            # 成功：本地即时改写群主
            chat.owner = body.new_owner
            if to_member is not None:
                chat.owner_member_id = to_member.id
            chat.sync_time = now
            chat.updater = login.username[:64]
            db.add(chat)
            results.append(schemas.TransferGroupResultItem(chat_id=chat_id, status="success"))
            _record(db, transfer_type="group", external_userid="", chat_id=chat_id,
                    from_userid=body.from_userid, to_userid=body.new_owner,
                    status="done", err_code=0, err_msg="群主转移完成",
                    operator=login.username, now=now)

    success_count = sum(1 for r in results if r.status == "success")
    failed_count = sum(1 for r in results if r.status == "failed")

    db.add(SystemAuthLog(
        username=login.username[:64],
        action="transfer_group",
        status=1 if failed_count == 0 else 0,
        remark=(f"客户群转移 {body.from_userid} → {body.new_owner}："
                f"群 {len(chat_ids)} 个，成功 {success_count} 失败 {failed_count}")[:255],
    ))
    db.commit()

    message = "客户群转移完成"
    if failed_count and not success_count:
        if wecom_failed is not None:
            message = f"客户群转移失败（errcode={wecom_failed.errcode}）：{wecom_failed.errmsg}"
        else:
            message = "客户群转移全部失败，群主未变更"
    elif failed_count:
        message = "客户群转移部分完成，失败项群主未变更"

    response = schemas.TransferGroupResponse(
        from_userid=body.from_userid,
        new_owner=body.new_owner,
        results=results,
        success_count=success_count,
        failed_count=failed_count,
        message=message,
    )
    if failed_count and not success_count:
        return JSONResponse(status_code=502, content=jsonable_encoder(response))
    return response


# ---------------------------------------------------------------------------
# GET /records 转移记录（行级：转移双方 ∈ 可见成员）
# ---------------------------------------------------------------------------
@router.get("/records", response_model=schemas.TransferRecordListResponse,
            summary="客户/群转移记录分页（行级按双方成员）")
def list_transfer_records(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    transfer_type: Optional[str] = Query(default=None, description="customer / group"),
    status: Optional[str] = Query(default=None, description="pending / done / failed"),
    from_userid: Optional[str] = Query(default=None, max_length=64, description="移交方筛选"),
    login: LoginUser = Depends(require_perm(PERM_TRANSFER_READ)),
    db: Session = Depends(get_db),
) -> schemas.TransferRecordListResponse:
    """转移记录列表（数据库设计 §2.14）：逐项留痕，行级按转移双方成员。"""
    scope = get_visible_scope(login, db)
    stmt = select(WeComTransferRecord).where(WeComTransferRecord.deleted == 0)
    if transfer_type:
        stmt = stmt.where(WeComTransferRecord.transfer_type == transfer_type)
    if status:
        stmt = stmt.where(WeComTransferRecord.status == status)
    if from_userid:
        stmt = stmt.where(WeComTransferRecord.from_userid == from_userid)
    if scope.wecom_userids is not None:
        stmt = stmt.where(or_(
            WeComTransferRecord.from_userid.in_(scope.wecom_userids),
            WeComTransferRecord.to_userid.in_(scope.wecom_userids),
        ))
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(stmt.order_by(WeComTransferRecord.id.desc())
                   .offset((page - 1) * page_size).limit(page_size))
        .scalars().all()
    )
    items = [
        schemas.TransferRecordItem(
            id=r.id,
            transfer_type=r.transfer_type,
            external_userid=r.external_userid,
            chat_id=r.chat_id,
            from_userid=r.from_userid,
            to_userid=r.to_userid,
            status=r.status,
            err_code=r.err_code,
            err_msg=r.err_msg,
            sync_time=r.sync_time,
            create_time=r.create_time,
        )
        for r in rows
    ]
    return schemas.TransferRecordListResponse(total=total, page=page, page_size=page_size, items=items)
