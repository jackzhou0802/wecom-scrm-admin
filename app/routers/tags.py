# -*- coding: utf-8 -*-
"""企业标签库管理 API（前缀 /api/v1/wecom/tags，W5）。

| 接口 | 方法 | 说明 |
|---|---|---|
| / | GET | 标签库分页（keyword/tag_type/group_id/status 筛选；wecom:tag:read，含 viewer） |
| / | POST | 新增企业标签（add_corp_tag 写回企微 + 本地回显；wecom:tag:write 仅 admin/ops_manager） |
| /{tag_id} | DELETE | 删除企业标签（del_corp_tag 写回 + 本地软删；wecom:tag:write） |

规范来源：
- PRD §3.1.5 C-05：标签库与企微一致 + 新增回显；**本地不得创建「本地标签」冒充
  企业标签**——新增/删除全部直连企微，企微成功才落本地
- PRD §2.2 权限矩阵：标签库查看（admin/ops_manager/store_leader/ops_specialist/viewer
  ✅，wecom_member ❌）；新增/删除（仅 admin/ops_manager）
- 数据库设计 §2.7/§4.5：tag_type=1 企业标签；规则组标签（type=3）不可本地创建

写操作全部落 system_auth_log 审计（action=tag_create / tag_delete）。
"""
import logging
import time
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import schemas
from app.crypto import DecryptError, EnvelopeCipher, safe_decrypt
from app.db import get_db
from app.models import (
    SystemAuthLog,
    WeComAccessConfig,
    WeComCorpTag,
    WeComCustomer,
    WeComCustomerFollow,
    WeComCustomerRuleTag,
    WeComCustomerTag,
    WeComDepartment,
    WeComMemberDept,
)
from app.rbac import (
    PERM_TAG_READ,
    PERM_TAG_WRITE,
    LoginUser,
    require_perm,
)
from app.sync.retry import call_with_retry
from wecom_client.contacts import WeComApiError
from wecom_client.corptag import CorpTagClient
from wecom_client.rate_limit import get_shared_rate_limiter

logger = logging.getLogger("wecom.tags")

router = APIRouter(prefix="/api/v1/wecom/tags", tags=["企业标签库"])

# 规则组标签不可本地创建（PRD C-05 / 数据库设计 §4.5）
CORP_TAG_TYPE = 1


# ---------------------------------------------------------------------------
# 内部工具：客户端构建（解密仅内存；customers.py 打标签复用）
# ---------------------------------------------------------------------------
def build_corptag_client(db: Session) -> CorpTagClient:
    """从启用中的接入配置解密自建应用 Secret 构建 CorpTagClient。

    未配置 / 解密失败 → 400/500（引导先完成企微接入配置）。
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
    return CorpTagClient(cfg.id, cfg.corp_id, secret, rate_limiter=get_shared_rate_limiter())


def _tag_item(row: WeComCorpTag, customer_cnt: int = 0, pct: float = 0.0) -> schemas.CorpTagItem:
    return schemas.CorpTagItem(
        tag_id=row.tag_id,
        tag_name=row.tag_name,
        group_id=row.group_id,
        group_name=row.group_name,
        tag_type=row.tag_type or 1,
        status=row.status if row.status is not None else 1,
        sync_time=row.sync_time,
        customer_cnt=customer_cnt,
        pct=pct,
    )


def _pct(cnt: int, base: int) -> float:
    return round(cnt / base * 100, 1) if base else 0.0


def _store_member_ids(db: Session, store_dept_id: int) -> Optional[List[int]]:
    """门店及其下级部门里的成员。部门不存在返回 None，没有成员返回空列表。

    成员列表走 idx_md_department_id。后续跟进关系统计用
    idx_cf_member_status_customer（member_id, status, customer_id），
    不再把部门子查询套进每一条聚合里。
    """
    dept = db.get(WeComDepartment, store_dept_id)
    if dept is None:
        return None
    # 延迟导入：customers 在模块加载时引用本文件的 build_corptag_client
    from app.routers.customers import _store_subtree_ids

    closure = _store_subtree_ids(db, dept.id)
    if not closure:
        return []
    rows = db.execute(
        select(WeComMemberDept.member_id).where(
            WeComMemberDept.department_id.in_(list(closure))
        )
    ).all()
    return list({int(row[0]) for row in rows if row[0] is not None})


def _tag_customer_usage(db: Session, store_dept_id: Optional[int]):
    """已落库的客户标签计数。不访问企业微信。一次页面只应调用一次。

    返回 (tag_id → 有效客户数, 占比分母, 至少有一条客户标签的有效客户数)。
    wecom_customer_tag 对 (customer_id, tag_id) 唯一，按 tag_id 的 count()
    就是去重客户数，不必再 COUNT(DISTINCT)。
    分母：不选门店时是全部有效客户；选门店时是该门店跟进关系上的有效客户。
    门店不存在或门店下没有成员时，直接返回空，不再扫描客户标签表。
    """
    member_ids: Optional[List[int]] = None
    if store_dept_id is not None:
        member_ids = _store_member_ids(db, store_dept_id)
        if not member_ids:
            return {}, 0, 0

    active_customer = (WeComCustomer.id == WeComCustomerTag.customer_id) & (WeComCustomer.status == 1)
    if member_ids is None:
        dist_stmt = (
            select(WeComCustomerTag.tag_id, func.count())
            .select_from(WeComCustomerTag)
            .join(WeComCustomer, active_customer)
            .group_by(WeComCustomerTag.tag_id)
        )
        tagged_stmt = (
            select(func.count(func.distinct(WeComCustomerTag.customer_id)))
            .select_from(WeComCustomerTag)
            .join(WeComCustomer, active_customer)
        )
        total_stmt = select(func.count()).select_from(WeComCustomer).where(WeComCustomer.status == 1)
    else:
        follow_ok = (
            (WeComCustomer.id == WeComCustomerFollow.customer_id)
            & (WeComCustomer.status == 1)
        )
        store_customers = (
            select(WeComCustomerFollow.customer_id)
            .join(WeComCustomer, follow_ok)
            .where(
                WeComCustomerFollow.status == 1,
                WeComCustomerFollow.member_id.in_(member_ids),
            )
        )
        dist_stmt = (
            select(WeComCustomerTag.tag_id, func.count())
            .select_from(WeComCustomerTag)
            .where(WeComCustomerTag.customer_id.in_(store_customers))
            .group_by(WeComCustomerTag.tag_id)
        )
        tagged_stmt = (
            select(func.count(func.distinct(WeComCustomerTag.customer_id)))
            .select_from(WeComCustomerTag)
            .where(WeComCustomerTag.customer_id.in_(store_customers))
        )
        total_stmt = (
            select(func.count(func.distinct(WeComCustomerFollow.customer_id)))
            .select_from(WeComCustomerFollow)
            .join(WeComCustomer, follow_ok)
            .where(
                WeComCustomerFollow.status == 1,
                WeComCustomerFollow.member_id.in_(member_ids),
            )
        )
    dist = {tid: int(n or 0) for tid, n in db.execute(dist_stmt).all()}
    total = int(db.execute(total_stmt).scalar() or 0)
    tagged = int(db.execute(tagged_stmt).scalar() or 0)
    return dist, total, tagged


RULE_TAG_GROUP = "规则组标签"


_RULE_USAGE_TTL_SECONDS = 300
_rule_usage_cache: dict = {}


def _rule_name_usage(db: Session, store_dept_id: Optional[int]) -> dict:
    """规则组标签名称 → 有效客户数，带 5 分钟内存缓存。

    「全部」要扫约 48 万行，线上实测 4 秒。这批数据只在客户同步后才变，
    每次打开页面都重算没有必要。缓存按门店分开，空结果（表不可用）不缓存。
    """
    now = time.monotonic()
    hit = _rule_usage_cache.get(store_dept_id)
    if hit is not None and now - hit[0] < _RULE_USAGE_TTL_SECONDS:
        return dict(hit[1])
    usage = _compute_rule_name_usage(db, store_dept_id)
    if usage:
        _rule_usage_cache[store_dept_id] = (now, usage)
    return dict(usage)


def _compute_rule_name_usage(db: Session, store_dept_id: Optional[int]) -> dict:
    """读 wecom_customer_rule_tag 统计规则组标签人数，不访问企业微信。

    线上实测：规则组标签 id（st 开头）不在跟进关系标签里，也不在 wecom_customer_tag，
    只有客户详情读回来的名称落在 wecom_customer_rule_tag。所以规则组标签按名称统计，
    同名标签算同一个。不选门店时用外连接，名称还在、客户都已流失的标签人数为 0。
    选门店时只统计这个门店跟进关系上的有效客户。表不可用时返回空，不让页面失败。
    """
    rule = WeComCustomerRuleTag
    try:
        with db.begin_nested():
            if store_dept_id is None:
                stmt = (
                    select(rule.tag_name, func.count(func.distinct(WeComCustomer.id)))
                    .select_from(rule)
                    .join(
                        WeComCustomer,
                        (WeComCustomer.external_userid == rule.external_userid)
                        & (WeComCustomer.status == 1),
                        isouter=True,
                    )
                    .where(rule.tag_name != "", rule.tag_type == 3)
                    .group_by(rule.tag_name)
                )
            else:
                member_ids = _store_member_ids(db, store_dept_id)
                if not member_ids:
                    return {}
                store_customers = (
                    select(WeComCustomerFollow.customer_id).where(
                        WeComCustomerFollow.status == 1,
                        WeComCustomerFollow.member_id.in_(member_ids),
                    )
                )
                stmt = (
                    select(rule.tag_name, func.count(func.distinct(WeComCustomer.id)))
                    .select_from(rule)
                    .join(
                        WeComCustomer,
                        (WeComCustomer.external_userid == rule.external_userid)
                        & (WeComCustomer.status == 1),
                    )
                    .where(rule.tag_name != "", rule.tag_type == 3, WeComCustomer.id.in_(store_customers))
                    .group_by(rule.tag_name)
                )
            rows = db.execute(stmt).all()
    except Exception as exc:  # noqa: BLE001
        logger.warning("规则组标签人数不可用（%s）", type(exc).__name__)
        return {}
    return {str(name): int(n or 0) for name, n in rows if name}


def _rule_tag_stats(usage: dict, base: int, hide_zero: bool) -> List[schemas.TagStat]:
    """规则组标签行。tag_id 与名称相同，没有组名。"""
    stats: List[schemas.TagStat] = []
    for name, cnt in usage.items():
        if hide_zero and cnt <= 0:
            continue
        stats.append(schemas.TagStat(
            tag_id=name,
            tag_name=name,
            group_name=RULE_TAG_GROUP,
            customer_cnt=cnt,
            pct=_pct(cnt, base),
        ))
    stats.sort(key=lambda item: (-item.customer_cnt, item.tag_name))
    return stats


def _usage_summary(
    db: Session, dist: dict, base: int, tagged: int,
    rule_usage: Optional[dict] = None, hide_zero: bool = False,
) -> dict:
    """覆盖率、规则组标签、孤儿标签。st 开头的 id 不算孤儿，孤儿最多 50 条。"""
    rule_tags = _rule_tag_stats(rule_usage or {}, base, hide_zero)
    pairs: List[tuple] = []
    if dist:
        library_ids = set(db.execute(
            select(WeComCorpTag.tag_id).where(
                WeComCorpTag.status == 1, WeComCorpTag.deleted == 0,
            )
        ).scalars().all())
        pairs = [
            (tid, int(cnt)) for tid, cnt in dist.items()
            if cnt and tid not in library_ids and not str(tid).startswith("st")
        ]
        pairs.sort(key=lambda item: (-item[1], item[0]))
    orphans = [
        schemas.TagStat(
            tag_id=tid, tag_name="", group_name=None,
            customer_cnt=cnt, pct=_pct(cnt, base),
        )
        for tid, cnt in pairs[:50]
    ]
    return {
        "total_customers": base,
        "tagged_customers": tagged,
        "untagged_customers": max(base - tagged, 0),
        "coverage_rate": _pct(tagged, base),
        "orphans": orphans,
        "orphan_cnt": len(pairs),
        "rule_tags": rule_tags,
    }


# ---------------------------------------------------------------------------
# GET / 标签库分页
# ---------------------------------------------------------------------------
@router.get("", response_model=schemas.CorpTagListResponse, summary="企业标签库分页（含 viewer）")
def list_corp_tags(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    keyword: Optional[str] = Query(default=None, max_length=64, description="标签名/分组名关键字"),
    tag_type: Optional[int] = Query(default=None, ge=1, le=3, description="1 企业标签 / 3 规则组标签"),
    group_id: Optional[str] = Query(default=None, max_length=64, description="标签组 id 筛选"),
    status: Optional[int] = Query(default=None, ge=0, le=1, description="1 有效（默认）/ 0 已删除"),
    # 默认值用普通标量：直调路由时 Query() 实例恒为真，会把「全部」误判成指定门店
    store_dept_id: Optional[int] = None,
    with_usage: bool = False,
    login: LoginUser = Depends(require_perm(PERM_TAG_READ)),
    db: Session = Depends(get_db),
) -> schemas.CorpTagListResponse:
    """企业标签库。with_usage=1 时附带已落库的客户数和占比，不访问企业微信。

    store_dept_id 为空（全部）时返回符合筛选的全部标签，人数为 0 的也返回。
    指定门店时只返回该门店至少有 1 名有效客户打上的标签。
    """
    stmt = select(WeComCorpTag).where(WeComCorpTag.deleted == 0)
    if status is not None:
        stmt = stmt.where(WeComCorpTag.status == status)
    else:
        stmt = stmt.where(WeComCorpTag.status == 1)
    if tag_type is not None:
        stmt = stmt.where(WeComCorpTag.tag_type == tag_type)
    if group_id:
        stmt = stmt.where(WeComCorpTag.group_id == group_id)
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(or_(
            WeComCorpTag.tag_name.like(like),
            WeComCorpTag.group_name.like(like),
        ))
    usage: Optional[dict] = None
    base = 0
    summary: dict = {}
    if with_usage or store_dept_id is not None:
        usage, base, tagged = _tag_customer_usage(db, store_dept_id)
        summary = _usage_summary(
            db, usage, base, tagged,
            rule_usage=_rule_name_usage(db, store_dept_id),
            hide_zero=store_dept_id is not None,
        )
    order = (WeComCorpTag.group_id.asc(), WeComCorpTag.id.asc())
    # 标签库只有几百行。选门店时在内存里去掉 0 人标签，避免把规则组标签 id 拼进超长 IN。
    if store_dept_id is not None and usage is not None:
        matched = db.execute(stmt.order_by(*order)).scalars().all()
        matched = [row for row in matched if int(usage.get(row.tag_id, 0)) > 0]
        total = len(matched)
        rows = matched[(page - 1) * page_size: page * page_size]
    else:
        total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
        rows = (
            db.execute(stmt.order_by(*order).offset((page - 1) * page_size).limit(page_size))
            .scalars().all()
        )
    items: List[schemas.CorpTagItem] = []
    for row in rows:
        cnt = int(usage.get(row.tag_id, 0)) if usage is not None else 0
        items.append(_tag_item(row, cnt, _pct(cnt, base) if usage is not None else 0.0))
    return schemas.CorpTagListResponse(
        total=total, page=page, page_size=page_size, items=items, **summary,
    )


# ---------------------------------------------------------------------------
# POST / 新增企业标签（写回企微 + 本地回显）
# ---------------------------------------------------------------------------
@router.post("", response_model=schemas.CorpTagCreateResponse, summary="新增企业标签（写回企微并回显）")
async def create_corp_tag(
    body: schemas.CorpTagCreateRequest,
    login: LoginUser = Depends(require_perm(PERM_TAG_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.CorpTagCreateResponse:
    """add_corp_tag 写回企微 → 成功后本地落库回显。

    - 只允许企业标签（type=1）；规则组标签不在本端点创建（PRD C-05）
    - **必须选分组**：企业微信要求标签归属标签组（官方文档 92117），不支持「独立标签」；
      不传 group_id 直接 400，不发请求。新建分组请在企业微信管理后台操作后同步标签库
    - group_id 校验本地标签库存在该分组（防手滑拼错 id；分组名随回显）
    - 同名标签由企微侧约束（同名不报错会重复创建，本地不做唯一性拦截，
      以企微返回 tag_id 为准）
    """
    if not body.group_id:
        raise HTTPException(
            status_code=400,
            detail="企业微信要求标签必须归属标签组：请选择分组（新建分组请在企业微信管理后台操作后同步标签库）",
        )
    group = db.execute(
        select(WeComCorpTag).where(
            WeComCorpTag.group_id == body.group_id,
            WeComCorpTag.status == 1,
            WeComCorpTag.deleted == 0,
        ).limit(1)
    ).scalar_one_or_none()
    if group is None:
        raise HTTPException(
            status_code=400,
            detail="分组不存在：请先同步标签库后重试",
        )
    client = build_corptag_client(db)
    try:
        data = await call_with_retry(
            lambda: client.add_corp_tag(body.group_id, body.tag_name)
        )
    except WeComApiError as exc:
        logger.warning("新增企业标签失败 operator=%s errcode=%s", login.username, exc.errcode)
        raise HTTPException(
            status_code=502,
            detail=f"企业微信返回错误（errcode={exc.errcode}）：{exc.errmsg}",
        ) from exc
    tag_id = str(data.get("tag_id") or "")
    if not tag_id:
        raise HTTPException(status_code=502, detail="企业微信未返回 tag_id，新增结果未知，请同步标签库核对")
    # 分组名以企微返回为准，其次本地分组
    group_name = data.get("group_name") or (group.group_name if group else None)
    # 本地回显（upsert：同名重试场景下按 tag_id 唯一）
    row = db.execute(
        select(WeComCorpTag).where(WeComCorpTag.tag_id == tag_id)
    ).scalar_one_or_none()
    now = datetime.now()
    if row is None:
        row = WeComCorpTag(
            tag_id=tag_id,
            tag_name=body.tag_name[:64],
            group_id=body.group_id,
            group_name=group_name,
            tag_type=CORP_TAG_TYPE,
            status=1,
            sync_time=now,
            creator=login.username[:64], updater=login.username[:64],
        )
        db.add(row)
    else:
        row.tag_name = body.tag_name[:64]
        row.group_id = body.group_id
        row.group_name = group_name
        row.status = 1
        row.sync_time = now
        row.updater = login.username[:64]
        db.add(row)
    db.add(SystemAuthLog(
        username=login.username[:64],
        action="tag_create",
        status=1,
        remark=f"新增企业标签 tag_id={tag_id} name={body.tag_name[:32]}",
    ))
    db.commit()
    return schemas.CorpTagCreateResponse(
        tag_id=tag_id,
        tag_name=row.tag_name,
        group_id=row.group_id,
        group_name=row.group_name,
        tag_type=CORP_TAG_TYPE,
    )


# ---------------------------------------------------------------------------
# DELETE /{tag_id} 删除企业标签（写回企微 + 本地软删）
# ---------------------------------------------------------------------------
@router.delete("/{tag_id}", response_model=schemas.CorpTagDeleteResponse, summary="删除企业标签（写回企微并软删）")
async def delete_corp_tag(
    tag_id: str,
    login: LoginUser = Depends(require_perm(PERM_TAG_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.CorpTagDeleteResponse:
    row = db.execute(
        select(WeComCorpTag).where(WeComCorpTag.tag_id == tag_id)
    ).scalar_one_or_none()
    if row is None or row.deleted == 1:
        raise HTTPException(status_code=404, detail=f"标签 {tag_id} 不存在")
    if row.tag_type == 3:
        raise HTTPException(status_code=400, detail="规则组标签请在企业微信管理后台删除（本系统不提供规则组删除）")
    client = build_corptag_client(db)
    try:
        await call_with_retry(lambda: client.del_corp_tag(tag_id=tag_id))
    except WeComApiError as exc:
        logger.warning("删除企业标签失败 operator=%s tag_id=%s errcode=%s", login.username, tag_id, exc.errcode)
        raise HTTPException(
            status_code=502,
            detail=f"企业微信返回错误（errcode={exc.errcode}）：{exc.errmsg}",
        ) from exc
    row.status = 0
    row.sync_time = datetime.now()
    row.updater = login.username[:64]
    db.add(row)
    db.add(SystemAuthLog(
        username=login.username[:64],
        action="tag_delete",
        status=1,
        remark=f"删除企业标签 tag_id={tag_id} name={row.tag_name[:32]}",
    ))
    db.commit()
    return schemas.CorpTagDeleteResponse(tag_id=tag_id)


# ---------------------------------------------------------------------------
# GET /stores 标签库门店筛选项（须在 /{tag_id} 之外，用独立路径）
# ---------------------------------------------------------------------------
@router.get(
    "/stores",
    response_model=schemas.TagStoreOptionsResponse,
    summary="标签库门店筛选项（is_store=1 的有效部门）",
)
def list_tag_stores(
    login: LoginUser = Depends(require_perm(PERM_TAG_READ)),
    db: Session = Depends(get_db),
) -> schemas.TagStoreOptionsResponse:
    """门店来自本地部门表已标记 is_store=1 的有效节点，不访问企业微信。"""
    rows = db.execute(
        select(WeComDepartment.id, WeComDepartment.store_name, WeComDepartment.name)
        .where(
            WeComDepartment.is_store == 1,
            WeComDepartment.status == 1,
            WeComDepartment.deleted == 0,
        )
        .order_by(WeComDepartment.order_no, WeComDepartment.wecom_dept_id)
    ).all()
    items = [
        schemas.TagStoreOption(id=row[0], name=(row[1] or row[2] or "未命名门店"))
        for row in rows
    ]
    return schemas.TagStoreOptionsResponse(items=items)


# ---------------------------------------------------------------------------
# GET /analysis 标签分布分析（FR-SEG-001，V1.2：总部视角结构分析）
# ---------------------------------------------------------------------------
@router.get(
    "/analysis",
    response_model=schemas.TagAnalysisResponse,
    summary="标签分布分析（FR-SEG-001）：有效客户打标分布/覆盖率/孤儿标签（总部视角，企业级口径）",
)
def tag_analysis(
    top: int = Query(default=50, ge=1, le=200, description="每组展示标签数上限（按客户数降序取前 N）"),
    store_dept_id: Optional[int] = None,
    login: LoginUser = Depends(require_perm(PERM_TAG_READ)),
    db: Session = Depends(get_db),
) -> schemas.TagAnalysisResponse:
    """标签分布/结构分析（PRD FR-SEG-001 / US-05）。

    口径：
    - 不选门店：基数 = wecom_customer.status=1（有效客户，同数据质量页归属率分母）；
    - 指定门店：基数 = 该门店跟进关系上的有效客户（与客户列表门店筛选同一棵部门树）；
    - 打标分布 = wecom_customer_tag 按 tag_id 聚合 COUNT(DISTINCT customer_id)
      （customer_id = wecom_customer.id 内部主键；走 idx_ct_tag_id 索引），
      只统计 status=1 客户（流失客户的历史标签不计入分布）；
    - 标签名/分组解析 = wecom_corp_tag（status=1 有效行）；分布中出现但标签库
      已删/未同步的 tag_id 归入 orphans（孤儿标签，提示标签库同步缺口）；
    - 覆盖率 = ≥1 个标签的客户 / 当前基数（本地维护侧口径，与企微侧不可互校）；
    - 人数只读已落库数据，打开本接口不访问企业微信。
    """
    dist, total_customers, tagged_customers = _tag_customer_usage(db, store_dept_id)

    # 标签库解析（有效行）
    tag_rows = db.execute(
        select(
            WeComCorpTag.tag_id, WeComCorpTag.tag_name,
            WeComCorpTag.group_id, WeComCorpTag.group_name,
        ).where(WeComCorpTag.status == 1, WeComCorpTag.deleted == 0)
    ).all()
    tag_meta = {r[0]: r for r in tag_rows}

    # 只统计企业标签。规则组标签是另一份数据，由 GET / 的 rule_tags 单独返回。
    groups_map: dict = {}
    orphans: List[schemas.TagStat] = []
    for tid, cnt in dist.items():
        if str(tid).startswith("st"):
            continue
        meta = tag_meta.get(tid)
        if meta is None:
            orphans.append(schemas.TagStat(
                tag_id=tid, tag_name="", group_name=None,
                customer_cnt=cnt,
                pct=(round(cnt / total_customers * 100, 1) if total_customers else 0.0),
            ))
            continue
        gid = meta[2] or "__none__"
        g = groups_map.setdefault(gid, {
            "group_id": meta[2],
            "group_name": meta[3] or "未分组",
            "tags": [],
        })
        g["tags"].append(schemas.TagStat(
            tag_id=tid, tag_name=meta[1], group_name=meta[3],
            customer_cnt=cnt,
            pct=(round(cnt / total_customers * 100, 1) if total_customers else 0.0),
        ))
    groups: List[schemas.TagGroupStat] = []
    for g in groups_map.values():
        g["tags"].sort(key=lambda t: (-t.customer_cnt, t.tag_id))
        groups.append(schemas.TagGroupStat(
            group_id=g["group_id"], group_name=g["group_name"],
            tag_cnt=len(g["tags"]), customer_cnt_sum=sum(t.customer_cnt for t in g["tags"]),
            tags=g["tags"][:top],
        ))
    groups.sort(key=lambda g: (-g.customer_cnt_sum, g.group_name or ""))
    orphans.sort(key=lambda t: -t.customer_cnt)

    coverage = (round(tagged_customers / total_customers * 100, 1)
                if total_customers else 0.0)
    return schemas.TagAnalysisResponse(
        total_customers=total_customers,
        tagged_customers=tagged_customers,
        untagged_customers=max(total_customers - tagged_customers, 0),
        coverage_rate=coverage,
        groups=groups,
        orphans=orphans[:top],
        orphan_cnt=len(orphans),
    )
