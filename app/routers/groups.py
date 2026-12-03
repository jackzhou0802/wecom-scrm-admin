# -*- coding: utf-8 -*-
"""客户群查询 API 路由（前缀 /api/v1/wecom/groups，W6）。

| 接口 | 方法 | 说明 |
|---|---|---|
| / | GET | 客户群列表分页（keyword/owner_userid/store_dept_id/member_count 区间/create_time 范围/status 筛选） |
| /store-options | GET | 「所属门店」筛选选项（scope 感知：ALL 全量门店；DEPT/SELF 仅可见门店，带可见群数） |
| /{chat_id} | GET | 群详情（基础信息 + 成员列表，含内部/外部身份标注 + unionid 脱敏） |

所属门店口径（PRD v4.3 G-01，与客户列表 C-01 同一解析器）：
- 客户群按**群主**归属门店：群主成员的归属部门沿部门树上溯到最近的 is_store=1 节点；
  群主没有任何归属部门能上溯到门店 → 该群 store_dept_id / store_name 均为 None，不出现在任何门店选项中
- 门店筛选 = 群主 ∈ 「门店子树（门店节点 + 全部子孙部门）内任一归属部门的成员」，
  以**非相关 IN 子查询**注入 owner_member_id（不同表、无相关 EXISTS，W4 P1 性能纪律）
- 行级可见域仍然先行注入：门店参数只会在可见范围内**收窄**，越权门店值自然得空集

行级数据权限（W3 框架接入位落地，PRD §2.3）：
- 群可见 ⟺ 群主 owner_member_id ∈ 可见成员集合（SELF 档 = 仅自己为群主的群，
  wecom_member 角色天然受限；DEPT/SUB 按部门闭包内的群主；admin 全量）
- 注入方式（W4 P1 性能教训，**严禁相关 EXISTS / 同表嵌套**）：
  apply_follow_member_scope 直接把可见成员集合以**字面量 IN** 注入
  owner_member_id 列，配 idx_gc_owner_member_status 复合索引一次命中；
  计数先行（count 不卷排序），列表压测万级数据三档 ≤2s
- 不可见群详情 → 404（与不存在 chat_id 的响应逐字节一致，防探测，
  评估报告 §2.2.2 水平越权）

安全（评估报告 §2.1.2 / PRD §2.3）：
- 外部成员 unionid 库内加密，接口层默认脱敏 `un****尾4位`（同 W4 客户口径）；
  响应/日志不出现 unionid 明文
"""
import logging
from datetime import date, datetime, time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import delete as sa_delete, func, select
from sqlalchemy.orm import Session

from app import schemas
from app.audit import log_access
from app.crypto import decrypt_sensitive
from app.data_scope import VisibleScope, apply_follow_member_scope, get_visible_scope
from app.db import get_db
from app.models import (
    WeComCustomer,
    WeComDepartment,
    WeComGroupChat,
    WeComGroupMember,
    WeComGroupTag,
    WeComMember,
    WeComMemberDept,
)
from app.rbac import (
    PERM_GROUP_MARK,
    PERM_GROUP_READ,
    PERM_STAT_READ,
    LoginUser,
    require_auth,
    require_perm,
)
# 门店解析器复用客户列表（customers.py）的同一实现，保证「所属门店」口径全系统一致
from app.routers.customers import _load_dept_graph, _store_subtree_ids

logger = logging.getLogger("wecom.groups")

router = APIRouter(prefix="/api/v1/wecom/groups", tags=["客户群管理"])

# 404 防探测：不存在与不可见共用常量消息（不回显 chat_id，响应逐字节一致）
GROUP_NOT_FOUND_MSG = "客户群不存在"


# ---------------------------------------------------------------------------
# 内部工具：行级可见性
# ---------------------------------------------------------------------------
def _scoped_stmt(scope: VisibleScope):
    """基础查询：客户群主表 + 行级可见域（群主 ∈ 可见成员集合）。

    性能口径（W4 P1 教训）：可见成员集合在 Python 端已算好（frozenset），
    经 apply_follow_member_scope 以字面量 IN 直传 owner_member_id，配
    (owner_member_id, status) 复合索引——无相关 EXISTS、无同表嵌套；
    ALL 哨兵不加条件（admin 全量），空集合（NONE 档）渲染恒假条件。
    """
    stmt = select(WeComGroupChat)
    return apply_follow_member_scope(stmt, scope, WeComGroupChat.owner_member_id)


def _group_visible(db: Session, group: WeComGroupChat, scope: VisibleScope) -> bool:
    """单群可见性（详情的 404 防探测判定）：群主 ∈ 可见成员集合。"""
    if scope.member_ids is None:
        return True
    return group.owner_member_id in scope.member_ids


def _owner_names(db: Session, owner_userids: List[str]) -> Dict[str, str]:
    """群主 userid → 成员姓名映射（批量一次查询，防 N+1）。"""
    if not owner_userids:
        return {}
    rows = db.execute(
        select(WeComMember.wecom_userid, WeComMember.name).where(
            WeComMember.wecom_userid.in_(owner_userids)
        )
    ).all()
    return {userid: (name or "") for userid, name in rows}


# ---------------------------------------------------------------------------
# 内部工具：群主 → 所属门店解析
# ---------------------------------------------------------------------------
def _member_store_depts(
    db: Session, member_ids
) -> Dict[int, List[Dict[str, Any]]]:
    """成员 → 归属门店列表 ``[{dept_id, name}]``（按门店名排序，防 N+1：两次批量查询）。

    口径：成员的每个归属部门沿 parent 上溯到**最近**的 is_store=1 节点；
    跨部门归属到同一门店只记一次；全部归属都上溯不到门店的成员不出现在结果中。
    """
    ids = [m for m in (member_ids or []) if m is not None]
    if not ids:
        return {}
    dept_graph = _load_dept_graph(db)
    pairs = db.execute(
        select(WeComMemberDept.member_id, WeComMemberDept.department_id)
        .where(WeComMemberDept.member_id.in_(ids))
    ).all()
    found: Dict[int, Dict[int, str]] = {}
    for member_id, dept_id in pairs:
        seen = set()
        current = dept_id
        while current is not None and current not in seen:
            seen.add(current)
            node = dept_graph.get(current)
            if node is None:
                break
            if node["is_store"]:
                found.setdefault(member_id, {})[current] = node["store_label"]
                break
            current = node["parent"]
    return {
        mid: [
            {"dept_id": dept_id, "name": name}
            for dept_id, name in sorted(stores.items(), key=lambda kv: (kv[1], kv[0]))
        ]
        for mid, stores in found.items()
    }


def _group_store_fields(
    owner_stores: Dict[int, List[Dict[str, Any]]], owner_member_id: Optional[int]
) -> Tuple[Optional[int], Optional[str]]:
    """群列表项的 (store_dept_id, store_name)：主门店 = 排序后第一个；跨门店用顿号拼接。"""
    stores = owner_stores.get(owner_member_id or 0) or []
    if not stores:
        return None, None
    return stores[0]["dept_id"], "、".join(s["name"] for s in stores)


def _empty_store_page(page: int, page_size: int) -> schemas.GroupListResponse:
    return schemas.GroupListResponse(total=0, page=page, page_size=page_size, items=[])


def _owner_ids_in_store(db: Session, store_dept_id: int):
    """群主候选子查询：归属部门落在门店子树内的成员 id（非相关 IN 子查询）。"""
    store_dept = db.get(WeComDepartment, store_dept_id)
    if store_dept is None:
        return None
    closure = _store_subtree_ids(db, store_dept.id)
    return select(WeComMemberDept.member_id).where(
        WeComMemberDept.department_id.in_(closure)
    )


# ---------------------------------------------------------------------------
# GET /store-options 「所属门店」筛选选项（必须注册在 /{chat_id} 之前）
# ---------------------------------------------------------------------------
def _store_options_guard(
    for_menu: bool = Query(default=False, description="门店菜单模式（与默认模式权限点不同）"),
    login: LoginUser = Depends(require_auth),
) -> LoginUser:
    """store-options 权限守卫：默认模式按客户群权限（筛选下拉）；
    for_menu=1（左侧门店菜单数据源）归属**统计域**——按 wecom:stat:read 校验，
    避免角色配置了 stat:read 但去掉 group:read 时门店菜单静默消失。"""
    need = PERM_STAT_READ if for_menu else PERM_GROUP_READ
    if not login.has_perm(need):
        raise HTTPException(status_code=403, detail="无操作权限，请联系管理员")
    return login


@router.get(
    "/store-options",
    response_model=schemas.GroupStoreOptionsResponse,
    summary="「所属门店」筛选选项（scope 感知：ALL 全量门店；DEPT/SELF 仅可见门店）",
)
def list_group_store_options(
    # 注意：默认值必须用普通标量而非 Query()——直调路由函数的测试里
    # Query 实例恒为真值，会把默认模式误判成 for_menu=1（FastAPI 两种写法等价）
    for_menu: bool = False,
    login: LoginUser = Depends(_store_options_guard),
    db: Session = Depends(get_db),
) -> schemas.GroupStoreOptionsResponse:
    """门店筛选选项（W11 §8.2 改造为 scope 感知，运营看板/客户群列表共用）。

    - ALL 档（scope.dept_ids 为 None）：返回**全部** is_store=1 门店
      （含暂无群的门店，group_count=0）
    - DEPT/SUB/SELF 档：仅返回**有可见群**的门店（可见群主名下正常群
      归属的门店；群主本部门不一定是门店节点——W6 口径以群的门店归属
      为准，销售组群主的群同样计入其上级门店）。无任何可见群 → 返回
      空列表，前端下拉仅「全部」
    - group_count：该门店下正常状态且群主 ∈ 可见成员的群数（沿用 W6 口径，
      群主跨多门店时计入每一个所属门店）
    - 行级注入纪律：可见门店集合经 get_visible_scope 统一计算（唯一注入点），
      本路由不自行拼接任何可见域条件
    """
    scope = get_visible_scope(login, db)
    stmt = select(
        WeComDepartment.id, WeComDepartment.store_name, WeComDepartment.name
    ).where(
        WeComDepartment.is_store == 1
    ).order_by(WeComDepartment.order_no, WeComDepartment.wecom_dept_id)
    dept_rows = db.execute(stmt).all()
    if not dept_rows:
        return schemas.GroupStoreOptionsResponse(items=[])

    # 群数统计：可见群主 → 归属门店映射（与列表「所属门店」同一解析口径）
    rows = db.execute(
        select(WeComGroupChat.owner_member_id, func.count(WeComGroupChat.id))
        .where(WeComGroupChat.status == 1)
        .group_by(WeComGroupChat.owner_member_id)
    ).all()
    counted: Dict[int, int] = {}
    for owner_member_id, cnt in rows:
        if owner_member_id is None:
            continue
        if scope.member_ids is not None and owner_member_id not in scope.member_ids:
            continue  # 行级可见域：群主不在可见成员集合内 → 不计入任何门店
        counted[owner_member_id] = counted.get(owner_member_id, 0) + int(cnt or 0)
    owner_stores = _member_store_depts(db, list(counted.keys()))
    per_store: Dict[int, int] = {}
    for owner_member_id, cnt in counted.items():
        for store in owner_stores.get(owner_member_id, []):
            per_store[store["dept_id"]] = per_store.get(store["dept_id"], 0) + cnt

    # for_menu 菜单口径：可见成员归属的门店集合（复用 _member_store_depts；
    # DEPT/SUB/SELF 档不要求该店有可见群——店长名下暂无群也保留菜单项，
    # 与统计行级可见域（成员维度）语义一致。ALL 档无需计算）
    menu_store_ids: Optional[set] = None
    if for_menu and not scope.unrestricted:
        menu_store_ids = set()
        for stores in _member_store_depts(db, list(scope.member_ids or [])).values():
            for st in stores:
                menu_store_ids.add(st["dept_id"])

    items = []
    for dept_id, store_name, name in dept_rows:
        cnt = per_store.get(dept_id, 0)
        if scope.unrestricted:
            pass  # ALL 档：全量门店
        elif for_menu:
            if menu_store_ids is None or dept_id not in menu_store_ids:
                continue  # 菜单口径：仅可见成员归属的门店
        elif cnt == 0:
            continue  # 非 ALL 档：仅列有可见群的门店（无可见群 → 下拉仅「全部」）
        items.append(schemas.GroupStoreOption(
            dept_id=dept_id,
            name=(store_name or name or ""),
            group_count=cnt,
        ))
    return schemas.GroupStoreOptionsResponse(items=items)


# ---------------------------------------------------------------------------
# GET / 客户群列表
# ---------------------------------------------------------------------------
@router.get("", response_model=schemas.GroupListResponse, summary="客户群列表分页（行级过滤）")
def list_groups(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    keyword: Optional[str] = Query(default=None, max_length=64, description="群名称关键字"),
    owner_userid: Optional[str] = Query(default=None, max_length=64, description="群主 wecom_userid"),
    store_dept_id: Optional[int] = Query(
        default=None, description="所属门店部门本地 id（群主归属部门上溯 is_store；门店选项见 /store-options）"
    ),
    member_count_min: Optional[int] = Query(default=None, ge=0, description="成员数下限（含）"),
    member_count_max: Optional[int] = Query(default=None, ge=0, description="成员数上限（含）"),
    create_time_start: Optional[date] = Query(default=None, description="建群时间起（含）"),
    create_time_end: Optional[date] = Query(default=None, description="建群时间止（含）"),
    status: Optional[int] = Query(default=None, ge=0, le=1, description="1 正常（默认）/ 0 已解散"),
    login: LoginUser = Depends(require_perm(PERM_GROUP_READ)),
    db: Session = Depends(get_db),
) -> schemas.GroupListResponse:
    scope = get_visible_scope(login, db)
    stmt = _scoped_stmt(scope)
    if status is not None:
        stmt = stmt.where(WeComGroupChat.status == status)
    else:
        stmt = stmt.where(WeComGroupChat.status == 1)
    if keyword:
        stmt = stmt.where(WeComGroupChat.name.like(f"%{keyword}%"))
    if owner_userid:
        stmt = stmt.where(WeComGroupChat.owner == owner_userid)
    if store_dept_id is not None:
        owners_in_store = _owner_ids_in_store(db, store_dept_id)
        if owners_in_store is None:
            # 门店部门不存在：直接空页（与客户列表口径一致，不回显门店 id）
            return _empty_store_page(page, page_size)
        stmt = stmt.where(WeComGroupChat.owner_member_id.in_(owners_in_store))
    if member_count_min is not None:
        stmt = stmt.where(WeComGroupChat.member_count >= member_count_min)
    if member_count_max is not None:
        stmt = stmt.where(WeComGroupChat.member_count <= member_count_max)
    if create_time_start is not None:
        stmt = stmt.where(WeComGroupChat.create_time >= datetime.combine(create_time_start, time.min))
    if create_time_end is not None:
        stmt = stmt.where(WeComGroupChat.create_time <= datetime.combine(create_time_end, time.max))

    # 计数先行：count 只含过滤条件，排序/分页仅挂取页查询（W4 P1）
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0

    # 排序：建群时间 desc（空值置尾），稳定排序兜底 id desc
    # MySQL 8 无 NULLS LAST，col.is_(None) 前置等价改造（非空 0 在前，NULL 1 置尾）
    stmt = stmt.order_by(
        WeComGroupChat.create_time.is_(None),
        WeComGroupChat.create_time.desc(),
        WeComGroupChat.id.desc(),
    )
    rows = (
        db.execute(stmt.offset((page - 1) * page_size).limit(page_size))
        .scalars()
        .all()
    )
    owner_map = _owner_names(db, [r.owner for r in rows])
    owner_stores = _member_store_depts(db, [r.owner_member_id for r in rows])
    # 群本地标签批量解析（G-01：单查 IN 页内 chat_id，行数 ≤ 页大小×标签数）
    tag_map: Dict[str, List[str]] = {}
    if rows:
        for cid, tname in db.execute(
            select(WeComGroupTag.chat_id, WeComGroupTag.tag_name).where(
                WeComGroupTag.chat_id.in_([r.chat_id for r in rows])
            )
        ).all():
            tag_map.setdefault(cid, []).append(tname)
    items = []
    for r in rows:
        store_dept_id_out, store_name_out = _group_store_fields(owner_stores, r.owner_member_id)
        items.append(
            schemas.GroupItem(
                chat_id=r.chat_id,
                name=r.name,
                owner=r.owner,
                owner_name=owner_map.get(r.owner, ""),
                member_count=r.member_count or 0,
                create_time=r.create_time,
                status=r.status or 0,
                sync_time=r.sync_time,
                store_dept_id=store_dept_id_out,
                store_name=store_name_out,
                tags=sorted(tag_map.get(r.chat_id, [])),
            )
        )
    return schemas.GroupListResponse(total=total, page=page, page_size=page_size, items=items)


# ---------------------------------------------------------------------------
# PUT /{chat_id}/tags 群标签本地维护（G-01，整体替换）
# ---------------------------------------------------------------------------
@router.put("/{chat_id}/tags", response_model=schemas.GroupTagsSetResponse,
            summary="设置群标签（本地维护，整体替换；空列表=清空）")
def set_group_tags(
    chat_id: str,
    body: schemas.GroupTagsSetRequest,
    login: LoginUser = Depends(require_perm(PERM_GROUP_MARK)),
    db: Session = Depends(get_db),
) -> schemas.GroupTagsSetResponse:
    """企微群接口不返回标签（wecom_client.groupchat 无 tag 字段）→ 本地维护。

    - 404 防探测口径与详情一致（不存在与不可见同响应）
    - 整体替换：先删后插；去重/裁剪/上限 20 个/单名 ≤32 字在服务端收口
    - 同步引擎不写本表，人工维护不会被同步覆盖
    """
    group = db.execute(
        select(WeComGroupChat).where(WeComGroupChat.chat_id == chat_id)
    ).scalar_one_or_none()
    scope = get_visible_scope(login, db)
    if group is None or not _group_visible(db, group, scope):
        raise HTTPException(status_code=404, detail=GROUP_NOT_FOUND_MSG)

    names: List[str] = []
    for t in (body.tags or [])[:20]:
        t = (t or "").strip()[:32]
        if t and t not in names:
            names.append(t)
    db.execute(
        sa_delete(WeComGroupTag).where(WeComGroupTag.chat_id == chat_id)
    )
    for n in names:
        db.add(WeComGroupTag(chat_id=chat_id, tag_name=n, creator=login.username,
                             updater=login.username))
    db.commit()
    return schemas.GroupTagsSetResponse(chat_id=chat_id, tags=names)


# ---------------------------------------------------------------------------
# GET /{chat_id} 群详情
# ---------------------------------------------------------------------------
@router.get("/{chat_id}", response_model=schemas.GroupDetail, summary="客户群详情（行级 404 防探测）")
def get_group(
    chat_id: str,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_GROUP_READ)),
    db: Session = Depends(get_db),
) -> schemas.GroupDetail:
    group = db.execute(
        select(WeComGroupChat).where(WeComGroupChat.chat_id == chat_id)
    ).scalar_one_or_none()
    if group is None:
        # 常量消息：不回显资源标识，保证与「不可见」分支逐字节一致（防探测）
        raise HTTPException(status_code=404, detail=GROUP_NOT_FOUND_MSG)
    scope = get_visible_scope(login, db)
    if not _group_visible(db, group, scope):
        # 不可见与不存在响应逐字节一致（防探测，评估报告 §2.2.2 水平越权）
        raise HTTPException(status_code=404, detail=GROUP_NOT_FOUND_MSG)

    # 成员列表（有效在前，入群时间升序）
    members = db.execute(
        select(WeComGroupMember).where(WeComGroupMember.chat_id == chat_id)
        .order_by(WeComGroupMember.status.desc(), WeComGroupMember.join_time.asc())
    ).scalars().all()

    # 名称批量解析（防 N+1）：内部成员 → wecom_member；外部成员 → wecom_customer
    internal_ids = [m.member_userid for m in members if m.member_type == 1]
    external_ids = [m.member_userid for m in members if m.member_type == 2]
    name_map: Dict[str, str] = {}
    if internal_ids:
        rows = db.execute(
            select(WeComMember.wecom_userid, WeComMember.name).where(
                WeComMember.wecom_userid.in_(internal_ids)
            )
        ).all()
        name_map.update({uid: (name or "") for uid, name in rows})
    if external_ids:
        rows = db.execute(
            select(WeComCustomer.external_userid, WeComCustomer.name).where(
                WeComCustomer.external_userid.in_(external_ids)
            )
        ).all()
        name_map.update({uid: (name or "") for uid, name in rows})

    owner_map = _owner_names(db, [group.owner])
    member_items = [
        schemas.GroupMemberItem(
            member_userid=m.member_userid,
            member_type=m.member_type or 1,
            member_name=name_map.get(m.member_userid) or None,
            # 外部成员 unionid 脱敏（同 W4 客户口径；内部成员恒 None）
            unionid_masked=(
                schemas.mask_unionid(decrypt_sensitive(m.unionid_enc))
                if m.member_type == 2 else None
            ),
            join_time=m.join_time,
            status=m.status or 0,
        )
        for m in members
    ]
    # V1.0 M3：敏感详情页加载审计（仅成功路径记 view；404 探测不记）
    log_access(request, login, "view", "group_detail", scope=f"chat_id={chat_id}")
    return schemas.GroupDetail(
        chat_id=group.chat_id,
        name=group.name,
        owner=group.owner,
        owner_name=owner_map.get(group.owner, ""),
        notice=group.notice,
        member_count=group.member_count or 0,
        create_time=group.create_time,
        status=group.status or 0,
        sync_time=group.sync_time,
        members=member_items,
    )
