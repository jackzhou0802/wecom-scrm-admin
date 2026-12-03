# -*- coding: utf-8 -*-
"""获客自动化：渠道活码（联系我）API（前缀 /api/v1/wecom/contact-ways，W9）。

| 接口 | 方法 | 说明 |
|---|---|---|
| / | GET | 活码列表（本地表回显，含二维码链接） |
| / | POST | 新增活码（add_contact_way 写回企微 → config_id + 二维码落库回显） |
| /{way_id} | GET | 活码详情（get_contact_way 拉企微最新 config 合并本地） |
| /{way_id} | PUT | 修改活码（update_contact_way 写回 + 本地同步） |
| /{way_id} | DELETE | 删除活码（del_contact_way 写回 + 本地软删） |

规范来源：
- 接口清单 §二 44-45 行：add/update/del/get_contact_way 四接口
- PRD 用户故事（获客）：「联系我」渠道扫码自动分配成员并打标签
  ——W9 按「活码 CRUD + 二维码回显 + 可选自动标签字段」收敛，不过度实现
- 数据库设计 §2.9 wecom_contact_way

一致性口径（同 W5 标签库）：**本地不得脱离企微创建活码**——新增/修改/删除
全部直连企微，企微成功才落本地；二维码链接由企微返回后回显。

权限：wecom:contactway:config（仅 admin/ops_manager，PRD 收敛口径）。
写操作全部落 system_auth_log 审计（action=contactway_create/update/delete）。
"""
import json
import logging
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import schemas
from app.crypto import DecryptError, EnvelopeCipher, safe_decrypt
from app.db import get_db
from app.models import SystemAuthLog, WeComAccessConfig, WeComContactWay, WeComMember
from app.rbac import PERM_CONTACTWAY_CONFIG, LoginUser, require_perm
from app.sync.retry import call_with_retry
from wecom_client.contactway import ContactWayClient
from wecom_client.contacts import WeComApiError
from wecom_client.rate_limit import get_shared_rate_limiter

logger = logging.getLogger("wecom.contactway")

router = APIRouter(prefix="/api/v1/wecom/contact-ways", tags=["获客自动化·渠道活码"])


# ---------------------------------------------------------------------------
# 内部工具：客户端构建 / 行映射
# ---------------------------------------------------------------------------
def build_contactway_client(db: Session) -> ContactWayClient:
    """从启用中的接入配置解密自建应用 Secret 构建 ContactWayClient。"""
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
    return ContactWayClient(cfg.id, cfg.corp_id, secret, rate_limiter=get_shared_rate_limiter())


def _way_item(row: WeComContactWay) -> schemas.ContactWayItem:
    """本地行 → 回显模型（JSON 列解析，坏数据降级空列表）。"""

    def _loads(raw: Optional[str]) -> List[str]:
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
            return [str(x) for x in parsed] if isinstance(parsed, list) else []
        except (ValueError, TypeError):
            return []

    return schemas.ContactWayItem(
        id=row.id,
        config_id=row.config_id,
        way_name=row.way_name,
        way_type=row.way_type,
        scene=row.scene,
        user=_loads(row.member_userids),
        state=row.state,
        skip_verify=row.skip_verify,
        auto_tag_ids=_loads(row.auto_tag_ids),
        qr_code_url=row.qr_code_url,
        status=row.status,
        creator_name=row.creator,
        create_time=row.create_time,
        update_time=row.update_time,
    )


def _normalize_config(body: schemas.ContactWayCreateRequest) -> dict:
    """请求体 → 企微 config（防腐层归一；归一约束失败转 400，
    成员未入库仅告警不拦截——企微侧会校验成员有效性，本地不做强约束防误拦截）。"""
    try:
        return ContactWayClient.normalize_config(
            body.way_type, body.scene, body.user,
            remark=body.way_name,
            skip_verify=body.skip_verify,
            state=body.state or "",
            auto_tag_ids=body.auto_tag_ids,
        )
    except WeComApiError as exc:
        raise HTTPException(status_code=400, detail=exc.errmsg or "活码配置不合法") from exc


def _warn_unknown_members(db: Session, userids: List[str]) -> int:
    """统计本地未入库的成员数（提示用户，不拦截）。"""
    known = set(
        db.execute(
            select(WeComMember.wecom_userid).where(WeComMember.wecom_userid.in_(userids))
        ).scalars()
    )
    return len([u for u in userids if u not in known])


# ---------------------------------------------------------------------------
# GET / 活码列表（本地表回显）
# ---------------------------------------------------------------------------
@router.get("", response_model=schemas.ContactWayListResponse, summary="渠道活码列表（本地回显）")
def list_contact_ways(
    login: LoginUser = Depends(require_perm(PERM_CONTACTWAY_CONFIG)),
    db: Session = Depends(get_db),
) -> schemas.ContactWayListResponse:
    """本地活码列表（含已删除项 status=0，便于追溯）；二维码链接直接回显。"""
    rows = (
        db.execute(
            select(WeComContactWay)
            .where(WeComContactWay.deleted == 0)
            .order_by(WeComContactWay.id.desc())
        ).scalars().all()
    )
    return schemas.ContactWayListResponse(
        total=len(rows),
        items=[_way_item(r) for r in rows],
    )


# ---------------------------------------------------------------------------
# POST / 新增活码（写回企微 → 本地落库回显二维码）
# ---------------------------------------------------------------------------
@router.post("", response_model=schemas.ContactWayCreateResponse, summary="新增渠道活码（写回企微并回显二维码）")
async def create_contact_way(
    body: schemas.ContactWayCreateRequest,
    login: LoginUser = Depends(require_perm(PERM_CONTACTWAY_CONFIG)),
    db: Session = Depends(get_db),
) -> schemas.ContactWayCreateResponse:
    """add_contact_way 写回企微 → 成功后本地落库（config_id 唯一 + 二维码回显）。

    - 使用成员未本地入库时仅提示不拦截（企微侧最终校验）
    - auto_tag_ids 为可选自动打标签字段（企微 auto_add_tag 透传）
    """
    unknown = _warn_unknown_members(db, body.user)
    config = _normalize_config(body)
    client = build_contactway_client(db)
    try:
        data = await call_with_retry(lambda: client.add_contact_way(config))
    except WeComApiError as exc:
        logger.warning("新增渠道活码失败 operator=%s errcode=%s", login.username, exc.errcode)
        raise HTTPException(
            status_code=502,
            detail=f"企业微信返回错误（errcode={exc.errcode}）：{exc.errmsg}",
        ) from exc
    config_id = str(data.get("config_id") or "")
    qr_code = data.get("qr_code") or None
    now = datetime.now()
    row = WeComContactWay(
        config_id=config_id,
        way_name=body.way_name[:64],
        way_type=body.way_type,
        scene=body.scene,
        member_userids=json.dumps(list(dict.fromkeys(body.user)), ensure_ascii=False),
        auto_tag=None,
        auto_tag_ids=(json.dumps(body.auto_tag_ids, ensure_ascii=False)
                      if body.auto_tag_ids else None),
        state=body.state or None,
        skip_verify=1 if body.skip_verify else 0,
        qr_code_url=qr_code,
        status=1,
        creator=login.username[:64], updater=login.username[:64],
    )
    db.add(row)
    db.add(SystemAuthLog(
        username=login.username[:64],
        action="contactway_create",
        status=1,
        remark=(f"新增渠道活码 {body.way_name[:32]} config_id={config_id} "
                f"成员 {len(body.user)} 人"
                + (f"（其中 {unknown} 人本地未入库）" if unknown else ""))[:255],
    ))
    db.commit()
    db.refresh(row)
    return schemas.ContactWayCreateResponse(
        id=row.id,
        config_id=config_id,
        way_name=row.way_name,
        qr_code_url=qr_code,
        message="渠道活码创建成功" + (f"（注意：{unknown} 个使用成员本地未入库）" if unknown else ""),
    )


# ---------------------------------------------------------------------------
# GET /{way_id} 活码详情（企微最新 config 合并本地）
# ---------------------------------------------------------------------------
@router.get("/{way_id}", response_model=schemas.ContactWayItem, summary="渠道活码详情（拉取企微最新配置）")
async def get_contact_way(
    way_id: int,
    login: LoginUser = Depends(require_perm(PERM_CONTACTWAY_CONFIG)),
    db: Session = Depends(get_db),
) -> schemas.ContactWayItem:
    """本地行为主，企微 get_contact_way 拉最新二维码/成员覆盖回显（失败降级本地）。"""
    row = db.execute(
        select(WeComContactWay).where(
            WeComContactWay.id == way_id, WeComContactWay.deleted == 0
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=f"活码 {way_id} 不存在")
    try:
        client = build_contactway_client(db)
        remote = await call_with_retry(lambda: client.get_contact_way(row.config_id))
        row.qr_code_url = remote.get("qr_code") or row.qr_code_url
        remote_users = [str(u) for u in remote.get("user") or []]
        if remote_users:
            row.member_userids = json.dumps(remote_users, ensure_ascii=False)
    except (WeComApiError, HTTPException):
        # 企微侧不可达时降级本地回显（详情不阻塞）
        logger.info("活码 %s 企微详情拉取失败，降级本地回显", way_id)
    return _way_item(row)


# ---------------------------------------------------------------------------
# PUT /{way_id} 修改活码（写回企微 + 本地同步）
# ---------------------------------------------------------------------------
@router.put("/{way_id}", response_model=schemas.ContactWayItem, summary="修改渠道活码（写回企微并同步本地）")
async def update_contact_way(
    way_id: int,
    body: schemas.ContactWayUpdateRequest,
    login: LoginUser = Depends(require_perm(PERM_CONTACTWAY_CONFIG)),
    db: Session = Depends(get_db),
) -> schemas.ContactWayItem:
    """update_contact_way 写回企微（config_id + 全量 config）→ 本地同步。"""
    row = db.execute(
        select(WeComContactWay).where(
            WeComContactWay.id == way_id, WeComContactWay.deleted == 0
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=f"活码 {way_id} 不存在")
    if row.status == 0:
        raise HTTPException(status_code=400, detail="活码已删除，请先在企微重新创建")
    create_like = schemas.ContactWayCreateRequest(
        way_name=body.way_name,
        way_type=body.way_type,
        scene=body.scene,
        user=body.user,
        skip_verify=body.skip_verify,
        state=body.state,
        auto_tag_ids=body.auto_tag_ids,
    )
    config = _normalize_config(create_like)
    client = build_contactway_client(db)
    try:
        await call_with_retry(
            lambda: client.update_contact_way(row.config_id, config)
        )
    except WeComApiError as exc:
        logger.warning("修改渠道活码失败 operator=%s way_id=%s errcode=%s",
                       login.username, way_id, exc.errcode)
        raise HTTPException(
            status_code=502,
            detail=f"企业微信返回错误（errcode={exc.errcode}）：{exc.errmsg}",
        ) from exc
    row.way_name = body.way_name[:64]
    row.way_type = body.way_type
    row.scene = body.scene
    row.member_userids = json.dumps(list(dict.fromkeys(body.user)), ensure_ascii=False)
    row.auto_tag_ids = (json.dumps(body.auto_tag_ids, ensure_ascii=False)
                        if body.auto_tag_ids else None)
    row.state = body.state or None
    row.skip_verify = 1 if body.skip_verify else 0
    row.updater = login.username[:64]
    db.add(row)
    db.add(SystemAuthLog(
        username=login.username[:64],
        action="contactway_update",
        status=1,
        remark=f"修改渠道活码 {row.way_name[:32]} config_id={row.config_id}"[:255],
    ))
    db.commit()
    return _way_item(row)


# ---------------------------------------------------------------------------
# DELETE /{way_id} 删除活码（写回企微 + 本地软删）
# ---------------------------------------------------------------------------
@router.delete("/{way_id}", response_model=schemas.ContactWayItem, summary="删除渠道活码（写回企微并软删）")
async def delete_contact_way(
    way_id: int,
    login: LoginUser = Depends(require_perm(PERM_CONTACTWAY_CONFIG)),
    db: Session = Depends(get_db),
) -> schemas.ContactWayItem:
    """del_contact_way 写回企微（二维码即刻失效）→ 本地软删（status=0 保历史）。"""
    row = db.execute(
        select(WeComContactWay).where(
            WeComContactWay.id == way_id, WeComContactWay.deleted == 0
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=f"活码 {way_id} 不存在")
    if row.status == 0:
        raise HTTPException(status_code=400, detail="活码已是删除状态")
    client = build_contactway_client(db)
    try:
        await call_with_retry(lambda: client.del_contact_way(row.config_id))
    except WeComApiError as exc:
        logger.warning("删除渠道活码失败 operator=%s way_id=%s errcode=%s",
                       login.username, way_id, exc.errcode)
        raise HTTPException(
            status_code=502,
            detail=f"企业微信返回错误（errcode={exc.errcode}）：{exc.errmsg}",
        ) from exc
    row.status = 0
    row.updater = login.username[:64]
    db.add(row)
    db.add(SystemAuthLog(
        username=login.username[:64],
        action="contactway_delete",
        status=1,
        remark=f"删除渠道活码 {row.way_name[:32]} config_id={row.config_id}"[:255],
    ))
    db.commit()
    return _way_item(row)
