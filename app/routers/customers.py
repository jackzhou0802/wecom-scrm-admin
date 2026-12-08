# -*- coding: utf-8 -*-
"""客户查询 API 路由（前缀 /api/v1/wecom/customers，W4）。

| 接口 | 方法 | 说明 |
|---|---|---|
| / | GET | 客户列表分页（关键字/跟进成员/门店/标签/跟进状态/添加时间范围/添加来源筛选） |
| /{external_userid} | GET | 客户详情（基础信息 + 跟进成员 + 标签） |
| /{external_userid}/follows | GET | 跟进关系明细分页 |
| /{external_userid}/reveal-unionid | POST | unionid 明文查看（仅 admin，落审计） |

行级数据权限（W3 框架接入位落地）：
- 列表/详情均以 `apply_follow_member_scope` 在 SQL 构造层注入「跟进成员 ∈ 可见域」
  条件（客户可见 = 存在任一有效跟进关系落在可见成员集合内；admin 全量）
- 不可见客户详情 → 404（防探测，评估报告 §2.2.2）；非 admin 的跟进成员明细
  同样按可见域裁剪（不泄露其它门店/成员的跟进关系）

安全（评估报告 §2.1.2 / PRD §2.3）：
- unionid 库内加密，接口层默认脱敏 `un****尾4位`；明文仅 admin 经 reveal 端点查看，
  每次落 system_auth_log 审计（action=sensitive_view）
- 响应/日志不出现 unionid 明文（reveal 响应自身除外）
"""
import json
import logging
import os
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import Select, and_, exists, func, or_, select, text as sa_text
from sqlalchemy.orm import Session

from app import schemas
from app.audit import log_access
from app.crypto import decrypt_sensitive
from app.data_scope import VisibleScope, apply_follow_member_scope, get_visible_scope
from app.db import get_db
from app.models import (
    SystemAuthLog,
    WeComAccessConfig,
    WeComCorpTag,
    WeComCustomer,
    WeComCustomerFollow,
    WeComCustomerRuleTag,
    WeComCustomerRuleTagState,
    WeComCustomerTag,
    WeComDepartment,
    WeComMember,
    WeComMemberDept,
)
from app.rbac import (
    PERM_CUSTOMER_READ,
    PERM_CUSTOMER_MARK,
    PERM_CUSTOMER_VIEW_SENSITIVE,
    LoginUser,
    require_perm,
)
from app.routers.tags import build_corptag_client
from app.sync.retry import call_with_retry
from app.sync.rule_tags import (
    lookup_rule_tag_names,
    mark_rule_tag_failed,
    persist_rule_tag_names,
    tag_names_by_user,
    type3_catalog,
    upsert_rule_tag_catalog,
)
from wecom_client.contacts import WeComApiError
from wecom_client.corptag import CUSTOMER_TAG_LIMIT

logger = logging.getLogger("wecom.customers")

router = APIRouter(prefix="/api/v1/wecom/customers", tags=["客户管理"])

# W41/W43 客户标签落库缓存 TTL（天）：SCRM_RULE_TAG_TTL_DAYS 可调；0 = 每次都实时拉 92114（禁用缓存）。
# 标签口径：规则组标签库接口不可调用，名称只从 92114 follow_user.tags 读取。
# 落 type=2 个人标签（带分组名）与 type=3 规则组标签的名称；不落 type=1 企业标签（走企业标签库）。
RULE_TAG_TTL_DAYS = max(0, int(os.getenv("SCRM_RULE_TAG_TTL_DAYS", "7")))
# 拉取失败的短 TTL（分钟）：失败也写 state（tag_count=-1），避免企微侧异常时
# 「无 state 恒判过期」导致每次翻页都重复拉取（W4 QA 实测会打满连接池）
RULE_TAG_FAIL_TTL_MINUTES = max(1, int(os.getenv("SCRM_RULE_TAG_FAIL_TTL_MINUTES", "10")))
# 客户联系约 62 万行。列表翻页、导出都不打 92114。
# 规则组标签名称按标签 id 共用：同步任务把库里的 st 标签收齐后，每种标签拉一次详情。
# 列表用本页跟进关系上的 st 标签 id 去目录里取名称。


# ---------------------------------------------------------------------------
# 内部工具：部门树上溯门店解析（门店 = 跟进成员归属部门上溯最近 is_store=1 节点）
# ---------------------------------------------------------------------------
def _load_dept_graph(db: Session) -> Dict[int, dict]:
    """加载部门图：{local_id: {parent, is_store, store_label}}。"""
    rows = db.execute(
        select(
            WeComDepartment.id,
            WeComDepartment.parent_id,
            WeComDepartment.is_store,
            WeComDepartment.store_name,
            WeComDepartment.name,
        )
    ).all()
    return {
        r[0]: {
            "parent": r[1],
            "is_store": bool(r[2]),
            "store_label": r[3] or r[4],
        }
        for r in rows
    }


def _store_label_of_dept(dept_graph: Dict[int, dict], dept_id: Optional[int]) -> Optional[str]:
    """沿 parent 上溯找最近 is_store=1 节点的门店名（含自身；找不到返回 None）。"""
    seen: Set[int] = set()
    current = dept_id
    while current is not None and current not in seen:
        seen.add(current)
        node = dept_graph.get(current)
        if node is None:
            return None
        if node["is_store"]:
            return node["store_label"]
        current = node["parent"]
    return None


def _member_store_labels(db: Session, member_ids: Set[int]) -> Dict[int, List[str]]:
    """成员 → 门店名列表（成员归属各部门上溯解析后去重）。"""
    if not member_ids:
        return {}
    dept_graph = _load_dept_graph(db)
    pairs = db.execute(
        select(WeComMemberDept.member_id, WeComMemberDept.department_id)
        .where(WeComMemberDept.member_id.in_(member_ids))
    ).all()
    result: Dict[int, Set[str]] = {}
    for member_id, dept_id in pairs:
        label = _store_label_of_dept(dept_graph, dept_id)
        if label:
            result.setdefault(member_id, set()).add(label)
    return {k: sorted(v) for k, v in result.items()}


def _store_subtree_ids(db: Session, store_local_id: int) -> Set[int]:
    """门店过滤用：门店节点 + 全部子孙部门 local id 集合（成员归属任一即可命中）。"""
    dept_graph = _load_dept_graph(db)
    children: Dict[int, List[int]] = {}
    for dept_id, node in dept_graph.items():
        if node["parent"] is not None:
            children.setdefault(node["parent"], []).append(dept_id)
    result: Set[int] = {store_local_id}
    queue = [store_local_id]
    while queue:
        current = queue.pop()
        for child in children.get(current, []):
            if child not in result:
                result.add(child)
                queue.append(child)
    return result


# ---------------------------------------------------------------------------
# 内部工具：行级可见性
# ---------------------------------------------------------------------------
def _scoped_stmt(scope: VisibleScope):
    """基础查询：客户主表 + 行级可见域（apply_follow_member_scope 唯一注入点）。

    性能（W4 P1 修复，两步）：
    1. 可见成员集合在 Python 端已算好（frozenset，规模 ≤ 成员数百级），以字面量
       IN 直传——**严禁**再包一层同表 SELECT 双重嵌套；
    2. 采用半连接（id IN (非相关子查询)）而非相关 EXISTS：相关 EXISTS 经
       SQLAlchemy 渲染后，SQLite 会因 member_id IN 字面量转投 idx_cf_member_id
       （单成员跟进上万行时选择性归零，万级数据 ~10s）；半连接的子查询与外层
       无关联，物化为临时索引后外层仅做 rowid 探测，实测 8~700 倍提速，
       MySQL 8+ 同形态走 semi-join 优化，可平滑迁移。

    语义不变：客户可见 ⟺ 存在 status=1 且 member_id ∈ 可见集合的跟进关系
    （空集 NONE 档渲染恒假条件，ALL 哨兵不加条件）。
    """
    stmt = select(WeComCustomer)
    if scope.member_ids is None:
        return stmt
    # apply_follow_member_scope：跟进成员外键列注入可见成员集合（W4 接入位落地）
    visible_ids = select(WeComCustomerFollow.customer_id).where(
        WeComCustomerFollow.status == 1
    )
    visible_ids = apply_follow_member_scope(
        visible_ids, scope, WeComCustomerFollow.member_id
    )
    return stmt.where(WeComCustomer.id.in_(visible_ids))


def _customer_visible(db: Session, customer: WeComCustomer, scope: VisibleScope) -> bool:
    """单客户可见性（详情/明文查看的 404 防探测判定）。"""
    if scope.member_ids is None:
        return True
    follow_stmt = select(func.count()).select_from(WeComCustomerFollow).where(
        WeComCustomerFollow.customer_id == customer.id,
        WeComCustomerFollow.status == 1,
    )
    follow_stmt = apply_follow_member_scope(follow_stmt, scope, WeComCustomerFollow.member_id)
    return bool(db.execute(follow_stmt).scalar())


def _follow_scope_stmt(scope: VisibleScope):
    """跟进关系查询的可见域裁剪（非 admin 只见可见成员的跟进关系）。"""
    stmt = select(WeComCustomerFollow)
    return apply_follow_member_scope(stmt, scope, WeComCustomerFollow.member_id)


# ---------------------------------------------------------------------------
# 内部工具：标签名解析（W5：wecom_corp_tag join；未同步标签库回退 tag_id）
# ---------------------------------------------------------------------------
def _resolve_tag_names(db: Session, tag_ids: Set[str]) -> Dict[str, Optional[str]]:
    """tag_id → tag_name 映射（仅取有效标签；未同步/已删的 id 不在结果 → 前端回退 id）。"""
    if not tag_ids:
        return {}
    rows = db.execute(
        select(WeComCorpTag.tag_id, WeComCorpTag.tag_name).where(
            WeComCorpTag.tag_id.in_(tag_ids),
            WeComCorpTag.status == 1,
            WeComCorpTag.deleted == 0,
        )
    ).all()
    return {tag_id: name for tag_id, name in rows}


def _tag_items(db_tag_names: Dict[str, Optional[str]], tag_ids: List[str]) -> List[schemas.CustomerTagItem]:
    """构造带名称的标签列表（名称缺失回退 None，前端展示 tag_id）。"""
    return [
        schemas.CustomerTagItem(
            tag_id=t,
            tag_name=db_tag_names.get(t),
        )
        for t in tag_ids
    ]


# ---------------------------------------------------------------------------
# GET / 客户列表
# ---------------------------------------------------------------------------
def _ngram_phrase(keyword: str) -> Optional[str]:
    """构造 ngram 布尔短语检索词；不适合走 FT 时返回 None（回退 LIKE）。

    ngram（token_size 默认 2）短语匹配近似 LIKE %kw% 子串语义；短于 2 字
    分不出 token，含引号/反斜杠会破坏布尔语法，均回退 LIKE。
    """
    kw = keyword.strip()
    if len(kw) < 2 or '"' in kw or "\\" in kw:
        return None
    return f'"{kw}"'


def _ft_keyword_cond(ft_phrase: str):
    """客户关键字 FT 条件：主表 (name, local_remark) 联合索引 + 跟进表 wecom_remark。

    依赖迁移 0016 的两个 FULLTEXT ngram 索引；索引缺失时调用方负责回退 LIKE
    （MySQL 报 Can't find FULLTEXT index，SQLite 语法报错，均被 except 捕获）。
    """
    return or_(
        sa_text(
            "MATCH (wecom_customer.name, wecom_customer.local_remark) "
            "AGAINST (:kw_ft IN BOOLEAN MODE)"
        ).bindparams(kw_ft=ft_phrase),
        exists().where(and_(
            WeComCustomerFollow.customer_id == WeComCustomer.id,
            WeComCustomerFollow.status == 1,
            sa_text(
                "MATCH (wecom_customer_follow.wecom_remark) "
                "AGAINST (:kw_ft_f IN BOOLEAN MODE)"
            ).bindparams(kw_ft_f=ft_phrase),
        )),
    )


@router.get("", response_model=schemas.CustomerListResponse, summary="客户列表分页（行级过滤）")
def list_customers(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    keyword: Optional[str] = Query(default=None, max_length=64, description="昵称/本地备注/企微备注 关键字"),
    follow_userid: Optional[str] = Query(default=None, max_length=64, description="跟进成员 wecom_userid"),
    store_dept_id: Optional[int] = Query(default=None, description="门店部门本地 id（跟进成员归属部门上溯 is_store）"),
    tag_id: Optional[str] = Query(default=None, max_length=64, description="企业标签 id"),
    follow_state: Optional[str] = Query(default=None, max_length=64, description="跟进状态（企微 state）"),
    add_way: Optional[int] = Query(default=None, description="添加来源（add_way 枚举）"),
    add_time_start: Optional[date] = Query(default=None, description="添加时间起（含）"),
    add_time_end: Optional[date] = Query(default=None, description="添加时间止（含）"),
    status: Optional[int] = Query(default=None, ge=0, le=1, description="1 有效（默认）/ 0 已流失"),
    login: LoginUser = Depends(require_perm(PERM_CUSTOMER_READ)),
    db: Session = Depends(get_db),
) -> schemas.CustomerListResponse:
    scope = get_visible_scope(login, db)
    stmt, narrow_set = build_customer_query(
        db, scope,
        keyword=keyword, follow_userid=follow_userid, store_dept_id=store_dept_id,
        tag_id=tag_id, follow_state=follow_state, add_way=add_way,
        add_time_start=add_time_start, add_time_end=add_time_end, status=status,
    )
    if stmt is None:
        # 门店 id 不存在 → 恒空（与改造前 early-return 同语义）
        return schemas.CustomerListResponse(total=0, page=page, page_size=page_size, items=[])

    # 计数先行：count 只需过滤后的行数，排序/分页仅挂取页查询（W4 P1）
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0

    # 取页：按最早跟进添加时间 desc（PRD C-01），空值置尾，稳定排序兜底 id desc
    # （两段式实现，见 _fetch_customer_page；门店 / 跟进成员筛选走窄集取页）
    rows = _fetch_customer_page(db, stmt, page, page_size, narrow_set=narrow_set)
    items = _build_customer_items(db, rows, scope)
    return schemas.CustomerListResponse(total=total, page=page, page_size=page_size, items=items)


def build_customer_query(
    db: Session,
    scope: VisibleScope,
    *,
    keyword: Optional[str] = None,
    follow_userid: Optional[str] = None,
    store_dept_id: Optional[int] = None,
    tag_id: Optional[str] = None,
    follow_state: Optional[str] = None,
    add_way: Optional[int] = None,
    add_time_start: Optional[date] = None,
    add_time_end: Optional[date] = None,
    status: Optional[int] = None,
) -> tuple[Optional[Select], Optional[Select]]:
    """构造客户筛选查询（列表分页与异步导出**共用同一套口径**，单一事实来源）。

    返回 ``(stmt, narrow_set)``：
    - stmt：已带行级可见域 + 全部筛选条件的 ``select(WeComCustomer)``，**不含排序/分页**
    - narrow_set：门店 / 跟进成员筛选的客户 id 子查询（供窄集取页优化）；无则 None
    - 门店 id 不存在时返回 ``(None, None)``，调用方按恒空处理

    抽函数原因（feat/async-export-center，2026-12-08）：导出必须与列表**逐条同口径**，
    若导出另写一份筛选拼装，两边迟早漂移（历史上 add_way 白名单、门店上溯都踩过）。
    """
    stmt = _scoped_stmt(scope)
    if status is not None:
        stmt = stmt.where(WeComCustomer.status == status)
    else:
        stmt = stmt.where(WeComCustomer.status == 1)
    if keyword:
        ft_phrase = _ngram_phrase(keyword)
        use_ft = False
        if ft_phrase is not None:
            # ngram 全文检索（W30：迁移 0016 FULLTEXT ngram 索引）：
            # 布尔短语匹配近似 LIKE %kw%，43 万客户实测 LIKE %x% 2~3.4s → FT 毫秒级
            ft_stmt = stmt.where(_ft_keyword_cond(ft_phrase))
            try:
                ft_total = db.execute(
                    select(func.count()).select_from(ft_stmt.subquery())
                ).scalar() or 0
                if ft_total > 0:
                    stmt = ft_stmt
                    use_ft = True
                # FT 零命中 → 落回 LIKE（分词边缘情形兜底，召回不变）
            except Exception:  # noqa: BLE001  无 FULLTEXT 索引的环境（SQLite/未跑 0016）→ LIKE 兜底
                db.rollback()
        if not use_ft:
            like = f"%{keyword}%"
            follow_remark = exists().where(and_(
                WeComCustomerFollow.customer_id == WeComCustomer.id,
                WeComCustomerFollow.status == 1,
                or_(WeComCustomerFollow.wecom_remark.like(like),),
            ))
            stmt = stmt.where(or_(
                WeComCustomer.name.like(like),
                WeComCustomer.local_remark.like(like),
                follow_remark,
            ))
    if follow_userid:
        # 半连接而非相关 EXISTS（口径同 _scoped_stmt；筛选集供窄集取页从跟进表索引侧驱动）
        follow_set = (
            select(WeComCustomerFollow.customer_id)
            .where(WeComCustomerFollow.status == 1, WeComCustomerFollow.wecom_userid == follow_userid)
        )
        stmt = stmt.where(WeComCustomer.id.in_(follow_set))
    else:
        follow_set = None
    if follow_state:
        stmt = stmt.where(exists().where(and_(
            WeComCustomerFollow.customer_id == WeComCustomer.id,
            WeComCustomerFollow.status == 1,
            WeComCustomerFollow.follow_state == follow_state,
        )))
    if store_dept_id is not None:
        store_dept = db.get(WeComDepartment, store_dept_id)
        if store_dept is None:
            return None, None
        closure = _store_subtree_ids(db, store_dept.id)
        # 半连接而非相关 EXISTS：相关 EXISTS 经优化器对全部客户逐行探测，线上取页 3.4s
        # （2026-12-01）；IN 子查询与外层无关联，走 idx_cf_member_status_customer 物化，count 实测持平
        store_set = (
            select(WeComCustomerFollow.customer_id)
            .where(
                WeComCustomerFollow.status == 1,
                WeComCustomerFollow.member_id.in_(
                    select(WeComMemberDept.member_id).where(
                        WeComMemberDept.department_id.in_(closure)
                    )
                ),
            )
        )
        stmt = stmt.where(WeComCustomer.id.in_(store_set))
    else:
        store_set = None
    if tag_id:
        stmt = stmt.where(exists().where(and_(
            WeComCustomerTag.customer_id == WeComCustomer.id,
            WeComCustomerTag.tag_id == tag_id,
        )))
    if add_way is not None:
        stmt = stmt.where(WeComCustomer.add_way == add_way)
    if add_time_start is not None or add_time_end is not None:
        cond = and_(WeComCustomerFollow.customer_id == WeComCustomer.id,
                    WeComCustomerFollow.status == 1)
        if add_time_start is not None:
            cond = and_(cond, WeComCustomerFollow.add_time >= datetime.combine(add_time_start, time.min))
        if add_time_end is not None:
            cond = and_(cond, WeComCustomerFollow.add_time <= datetime.combine(add_time_end, time.max))
        stmt = stmt.where(exists().where(cond))

    narrow_set = store_set if store_set is not None else follow_set
    return stmt, narrow_set


def _fetch_customer_page(
    db: Session, stmt: Select, page: int, page_size: int, narrow_set: Optional[Select] = None
) -> List[WeComCustomer]:
    """按「最早跟进添加时间 desc（空值置尾）+ id desc」取一页客户。

    性能（2026-11-26 列表慢查询修复，实测见 docs/perf_list_query_2026-11-26.md）：
    原写法 customer LEFT JOIN earliest 后整体排序，MySQL 需对全部客户逐行探测派生表并落盘
    临时表（线上 43 万客户实测 9s）。改为语义等价的「两段式」：
      head —— 最早跟进时间非空的客户：由 earliest 驱动排序，取到页后按主键回表
      tail  —— 无有效跟进、或最早跟进时间为空的客户：在原排序键 (t IS NULL, t DESC, id DESC)
               下恒排在全部 head 行之后，仅在 head 不满页时补齐
    两段顺序拼接与原单语句排序逐行一致（tests/test_w12_list_perf.py 逐页对拍）。

    stmt：已带行级可见域与全部筛选条件的 select(WeComCustomer)，不含排序/分页。
    narrow_set：门店 / 跟进成员筛选的客户 id 子查询（跟进表索引侧）；给出时走窄集取页，
      见 _fetch_customer_page_narrow。
    """
    if narrow_set is not None:
        return _fetch_customer_page_narrow(db, stmt, page, page_size, narrow_set)
    # MySQL 8 无 NULLS LAST，col.is_(None) 前置等价改造（非空 0 在前，NULL 1 置尾）
    earliest = (
        select(
            WeComCustomerFollow.customer_id.label("cid"),
            func.min(WeComCustomerFollow.add_time).label("t"),
        )
        .where(WeComCustomerFollow.status == 1)
        .group_by(WeComCustomerFollow.customer_id)
        .subquery()
    )
    stmt_head = stmt.join(earliest, earliest.c.cid == WeComCustomer.id).where(
        earliest.c.t.is_not(None)
    )
    offset = (page - 1) * page_size
    rows = list(
        db.execute(
            stmt_head.order_by(earliest.c.t.desc(), earliest.c.cid.desc())
            .offset(offset)
            .limit(page_size)
        )
        .scalars()
        .all()
    )
    if len(rows) < page_size:
        # head 已取尽，本页其后紧跟 tail。tail 在全序中的起点 = offset - head 总数：
        # head 有返回时其末行即 head 末行 → head 总数 = offset + len(rows)；
        # 仅当 head 一行未返回（页起点已在 head 之外）才需另数 head 总数
        head_total = offset + len(rows)
        if not rows and offset:
            head_total = (
                db.execute(select(func.count()).select_from(stmt_head.subquery())).scalar() or 0
            )
        stmt_tail = (
            stmt.outerjoin(earliest, earliest.c.cid == WeComCustomer.id)
            .where(or_(earliest.c.cid.is_(None), earliest.c.t.is_(None)))
            .order_by(WeComCustomer.id.desc())
            .offset(max(0, offset - head_total))
            .limit(page_size - len(rows))
        )
        rows += list(db.execute(stmt_tail).scalars().all())
    return rows


def _fetch_customer_page_narrow(
    db: Session, stmt: Select, page: int, page_size: int, narrow_set: Select
) -> List[WeComCustomer]:
    """窄集取页：门店 / 跟进成员筛选时，由跟进表索引侧的筛选客户集驱动排序分页。

    性能（2026-12-01 客户列表门店筛选翻页慢修复）：两段式要对全部客户（43 万）物化
    earliest 派生表，再让优化器逐行探测筛选条件——门店筛选线上实测取页 3.3s。本实现：
      1. nc_set  = 筛选客户 DISTINCT 集（走 idx_cf_member_status_customer / uk_userid_external）
      2. earliest 只对 nc_set 内客户 GROUP BY 求最早跟进时间（idx_cf_status_customer_add 覆盖）
      3. head / tail 切分、排序键 (t DESC, id DESC, 空值置尾) 与两段式完全一致
    线上对拍：门店 58 / 59 取页 3.3s → 0.1~0.2s，逐页结果相同。
    筛选集很大（如无筛选 43 万行）时本实现反而更慢，故仅在存在门店 / 跟进成员筛选集时启用。
    stmt 的全部筛选条件（含可见域、关键字等）仍原样作用在候选行上。
    """
    nc_set = narrow_set.distinct().subquery("nc_set")
    earliest = (
        select(
            WeComCustomerFollow.customer_id.label("cid"),
            func.min(WeComCustomerFollow.add_time).label("t"),
        )
        .where(
            WeComCustomerFollow.status == 1,
            WeComCustomerFollow.customer_id.in_(narrow_set),
        )
        .group_by(WeComCustomerFollow.customer_id)
        .subquery()
    )
    joined = select(WeComCustomer).join(nc_set, nc_set.c.customer_id == WeComCustomer.id)
    if stmt.whereclause is not None:
        joined = joined.where(stmt.whereclause)
    stmt_head = joined.join(earliest, earliest.c.cid == WeComCustomer.id).where(
        earliest.c.t.is_not(None)
    )
    offset = (page - 1) * page_size
    rows = list(
        db.execute(
            stmt_head.order_by(earliest.c.t.desc(), earliest.c.cid.desc())
            .offset(offset)
            .limit(page_size)
        )
        .scalars()
        .all()
    )
    if len(rows) < page_size:
        # 与两段式同：head 取尽后补 tail。tail = 无有效跟进、或有效跟进的 add_time 全为空的客户
        # （earliest.cid IS NULL OR earliest.t IS NULL ⇔ 不存在 add_time 非空的有效跟进）
        head_total = offset + len(rows)
        if not rows and offset:
            head_total = (
                db.execute(select(func.count()).select_from(stmt_head.subquery())).scalar() or 0
            )
        has_valid = exists().where(and_(
            WeComCustomerFollow.customer_id == WeComCustomer.id,
            WeComCustomerFollow.status == 1,
            WeComCustomerFollow.add_time.is_not(None),
        ))
        stmt_tail = (
            joined.where(~has_valid)
            .order_by(WeComCustomer.id.desc())
            .offset(max(0, offset - head_total))
            .limit(page_size - len(rows))
        )
        rows += list(db.execute(stmt_tail).scalars().all())
    return rows


def _build_customer_items(
    db: Session, rows: List[WeComCustomer], scope: VisibleScope
) -> List[schemas.CustomerItem]:
    """批量组装列表行（避免 N+1：跟进/标签/成员名/门店各一次批量查询）。"""
    if not rows:
        return []
    cids = [r.id for r in rows]
    # 跟进关系（非 admin 按可见域裁剪，不泄露其它成员的跟进）
    follow_stmt = _follow_scope_stmt(scope).where(
        WeComCustomerFollow.customer_id.in_(cids),
        WeComCustomerFollow.status == 1,
    ).order_by(WeComCustomerFollow.add_time.asc())
    follows = db.execute(follow_stmt).scalars().all()
    follows_by_customer: Dict[int, List[WeComCustomerFollow]] = {}
    for f in follows:
        follows_by_customer.setdefault(f.customer_id, []).append(f)
    # 成员名 + 门店
    member_ids = {f.member_id for f in follows if f.member_id is not None}
    member_names: Dict[int, str] = {}
    if member_ids:
        member_names = dict(
            db.execute(
                select(WeComMember.id, WeComMember.name)
                .where(WeComMember.id.in_(member_ids))
            ).all()
        )
    member_store = _member_store_labels(db, member_ids)
    # 标签（客户级聚合表）
    tag_rows = db.execute(
        select(WeComCustomerTag.customer_id, WeComCustomerTag.tag_id)
        .where(WeComCustomerTag.customer_id.in_(cids))
    ).all()
    tags_by_customer: Dict[int, List[str]] = {}
    for cid, tag_id in tag_rows:
        tags_by_customer.setdefault(cid, []).append(tag_id)
    # W5：标签名解析（批量一次查询，未同步的 id 回退展示）
    all_tag_ids = {t for ids in tags_by_customer.values() for t in ids}
    db_tag_names = _resolve_tag_names(db, all_tag_ids)
    # 规则组标签名称：只按本页 external_userid 走 idx_crt_external，不扫 62 万联系行。
    # 同一客户多个跟进人的同名标签在库里会有多行，这里只取名称。
    # W43：个人标签（tag_type=2）与规则组标签（tag_type=3）同表，按类型拆开聚合。
    rule_tags_by_euid: Dict[str, List[schemas.CustomerLiveTagItem]] = {}
    rule_tag_seen: Dict[str, Set[str]] = {}
    personal_tags_by_euid: Dict[str, List[schemas.CustomerLiveTagItem]] = {}
    personal_tag_seen: Dict[str, Set[tuple]] = {}
    euids = [r.external_userid for r in rows]
    if euids:
        for euid, group_name, tag_name, tag_type in db.execute(
            select(
                WeComCustomerRuleTag.external_userid,
                WeComCustomerRuleTag.group_name,
                WeComCustomerRuleTag.tag_name,
                WeComCustomerRuleTag.tag_type,
            )
            .where(WeComCustomerRuleTag.external_userid.in_(euids))
        ).all():
            name = (tag_name or "").strip()
            if not name:
                continue
            if tag_type == 2:
                seen = personal_tag_seen.setdefault(euid, set())
                key = (group_name or "", name)
                if key in seen:
                    continue
                seen.add(key)
                personal_tags_by_euid.setdefault(euid, []).append(
                    schemas.CustomerLiveTagItem(tag_type=2, group_name=group_name, tag_name=name)
                )
                continue
            seen = rule_tag_seen.setdefault(euid, set())
            if name in seen:
                continue
            seen.add(name)
            rule_tags_by_euid.setdefault(euid, []).append(
                schemas.CustomerLiveTagItem(tag_type=3, tag_name=name)
            )
        page_st: Dict[str, List[str]] = {}
        for follow in follows:
            try:
                ids = [str(item) for item in json.loads(follow.tag_ids or "[]") if str(item).startswith("st")]
            except (ValueError, TypeError):
                continue
            if ids:
                page_st.setdefault(follow.external_userid, []).extend(ids)
        catalog: Dict[str, str] = {}
        try:
            with db.begin_nested():
                catalog = lookup_rule_tag_names(
                    db, [tag_id for ids in page_st.values() for tag_id in ids]
                )
        except Exception as exc:  # noqa: BLE001
            # 目录表还没迁移时，列表仍用客户行上已经落库的名称，不让整页失败。
            logger.warning("规则组标签目录不可用，本页只显示客户行上已有的名称（%s）", type(exc).__name__)
            catalog = {}
        for euid, ids in page_st.items():
            seen = rule_tag_seen.setdefault(euid, set())
            for tag_id in ids:
                name = catalog.get(tag_id)
                if not name or name in seen:
                    continue
                seen.add(name)
                rule_tags_by_euid.setdefault(euid, []).append(
                    schemas.CustomerLiveTagItem(tag_type=3, tag_name=name)
                )

    items: List[schemas.CustomerItem] = []
    for r in rows:
        cfollows = follows_by_customer.get(r.id, [])
        add_time = min(
            (f.add_time for f in cfollows if f.add_time is not None), default=None
        )
        follows_brief = [
            schemas.CustomerFollowBrief(
                wecom_userid=f.wecom_userid,
                member_name=member_names.get(f.member_id or 0, "") or "",
                follow_state=f.follow_state,
                store_name=(member_store.get(f.member_id or 0) or [None])[0] if f.member_id else None,
            )
            for f in cfollows
        ]
        store_names = sorted(
            {label for f in cfollows if f.member_id
             for label in member_store.get(f.member_id, [])}
        )
        unionid = decrypt_sensitive(r.unionid_enc)
        ctag_ids = tags_by_customer.get(r.id, [])
        items.append(
            schemas.CustomerItem(
                external_userid=r.external_userid,
                name=r.name,
                avatar=r.avatar,
                type=r.type,
                gender=r.gender,
                unionid_masked=schemas.mask_unionid(unionid),
                corp_name=r.corp_name,
                add_way=r.add_way,
                add_time=add_time,
                # 企微备注取主跟进成员（最早跟进关系；cfollows 已按 add_time 升序）
                wecom_remark=(cfollows[0].wecom_remark if cfollows else None),
                follow_count=len(cfollows),
                tag_count=len(ctag_ids),
                tag_ids=ctag_ids,
                tags=_tag_items(db_tag_names, ctag_ids),
                rule_tags=rule_tags_by_euid.get(r.external_userid, []),
                personal_tags=personal_tags_by_euid.get(r.external_userid, []),
                follows=follows_brief,
                store_names=store_names,
                status=r.status or 0,
                sync_time=r.sync_time,
            )
        )
    return items


# ---------------------------------------------------------------------------
# GET /{external_userid} 客户详情
# ---------------------------------------------------------------------------
@router.get("/{external_userid}", response_model=schemas.CustomerDetail, summary="客户详情（行级 404 防探测）")
async def get_customer(
    external_userid: str,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_CUSTOMER_READ)),
    db: Session = Depends(get_db),
) -> schemas.CustomerDetail:
    customer = db.execute(
        select(WeComCustomer).where(WeComCustomer.external_userid == external_userid)
    ).scalar_one_or_none()
    if customer is None:
        raise HTTPException(status_code=404, detail=f"客户 {external_userid} 不存在")
    scope = get_visible_scope(login, db)
    if not _customer_visible(db, customer, scope):
        # 不可探测他人资源存在性（评估报告 §2.2.2 水平越权）
        raise HTTPException(status_code=404, detail=f"客户 {external_userid} 不存在")

    follow_stmt = _follow_scope_stmt(scope).where(
        WeComCustomerFollow.customer_id == customer.id,
        WeComCustomerFollow.status == 1,
    ).order_by(WeComCustomerFollow.add_time.asc())
    follows = db.execute(follow_stmt).scalars().all()
    member_ids = {f.member_id for f in follows if f.member_id is not None}
    member_names: Dict[int, str] = {}
    if member_ids:
        member_names = dict(
            db.execute(
                select(WeComMember.id, WeComMember.name).where(WeComMember.id.in_(member_ids))
            ).all()
        )
    member_store = _member_store_labels(db, member_ids)
    tags = db.execute(
        select(WeComCustomerTag.tag_id).where(WeComCustomerTag.customer_id == customer.id)
    ).scalars().all()
    # W5：标签名解析（客户级 + 各跟进关系 tag_ids 批量一次）
    follow_tag_ids = set(tags)
    for f in follows:
        try:
            follow_tag_ids.update(t for t in json.loads(f.tag_ids or "[]") if t)
        except (ValueError, TypeError):
            continue
    db_tag_names = _resolve_tag_names(db, follow_tag_ids)

    # W41 规则组标签名称：读库优先（落库缓存 + TTL）；过期/缺失才实时拉 92114 并回写。
    # 只装 type=3 的标签名称；企微不可达/未配置时降级为空，不影响详情主链路
    live_by_user = _rule_tags_from_db(db, external_userid)
    if _rule_tags_stale(db, external_userid):
        live_by_user = await _fetch_live_tags_by_user(db, external_userid)
    follow_items = [
        _follow_item(f, member_names, member_store, db_tag_names,
                     live_by_user.get(f.wecom_userid)) for f in follows
    ]
    add_time = min((f.add_time for f in follows if f.add_time is not None), default=None)
    unionid = decrypt_sensitive(customer.unionid_enc)
    store_names = sorted(
        {label for f in follows if f.member_id
         for label in member_store.get(f.member_id, [])}
    )
    # V1.0 M3：敏感详情页加载审计（仅成功路径记 view；404 探测不记）
    log_access(request, login, "view", "customer_detail",
               scope=f"external_userid={external_userid}")
    return schemas.CustomerDetail(
        external_userid=customer.external_userid,
        name=customer.name,
        avatar=customer.avatar,
        type=customer.type,
        gender=customer.gender,
        unionid_masked=schemas.mask_unionid(unionid),
        corp_name=customer.corp_name,
        corp_full_name=customer.corp_full_name,
        add_way=customer.add_way,
        local_remark=customer.local_remark,
        add_time=add_time,
        follows=follow_items,
        tags=_tag_items(db_tag_names, list(tags)),
        store_names=store_names,
        status=customer.status or 0,
        sync_time=customer.sync_time,
    )


async def _fetch_live_tags_by_user(
    db: Session, external_userid: str,
) -> Dict[str, List[schemas.CustomerLiveTagItem]]:
    """实时拉取单客户详情（92114），提取各跟进人的个人标签（type=2）与规则组标签（type=3）并落库（W41/W43）。

    - 返回 ``{跟进人 wecom_userid: [CustomerLiveTagItem]}``。规则组标签库接口不可调用，
      名称只取 92114 ``tags[].tag_name``；规则组标签不保留规则组名称（group_name），
      个人标签保留分组名。type=1 企业标签走企业标签库，不在此列。
    - 拉取成功后整客户删除重插 wecom_customer_rule_tag + 更新 state（含空结果，
      防无标签客户被反复刷新）
    - 降级原则：未配置企微接入 → 返回空 dict 且不写 state（环境级状态，配置好后
      立即可拉）；企微侧失败（errcode!=0/网络异常）→ 返回空 dict 并标记失败
      （state.tag_count=-1，走失败短 TTL 抑制重试风暴）
    - 只给「打开的这一个客户」调用。列表有约 62 万联系行，不能在翻页时打这个接口。
      批量补齐在客户同步任务里，按每轮额度进行。
    """
    by_user: Dict[str, List[schemas.CustomerLiveTagItem]] = {}
    try:
        client = build_corptag_client(db)
    except HTTPException as exc:
        # 未配置企微接入：不写 state（环境级状态，配置好后应立即可拉）
        logger.info("实时标签降级（未配置企微接入）external_userid=%s status=%s",
                    external_userid, exc.status_code)
        return by_user
    # 92114 HTTP 往返前归还连接：build 的查询未 commit 时连接保持 checkout，
    # 首屏等待 ~0.5s×并发会耗尽连接池（W4 QA 实测 QueuePool 30 槽打满 →
    # msg_poller 在事件循环上排队 30s → 全站挂起）。expire_on_commit=False，
    # commit 只读事务无副作用，后续落库/读库按需再借连接。
    if db is not None:
        db.commit()
    try:
        data = await client.get_contact(external_userid)
    except WeComApiError as exc:
        logger.warning("实时标签拉取失败 external_userid=%s errcode=%s",
                       external_userid, exc.errcode)
        _mark_rule_tags_failed(db, external_userid)
        return by_user
    except Exception:  # noqa: BLE001
        logger.warning("实时标签拉取异常 external_userid=%s", external_userid, exc_info=True)
        _mark_rule_tags_failed(db, external_userid)
        return by_user
    if data.get("errcode") != 0:
        logger.warning("实时标签响应异常 external_userid=%s errcode=%s",
                       external_userid, data.get("errcode"))
        _mark_rule_tags_failed(db, external_userid)
        return by_user
    upsert_rule_tag_catalog(db, type3_catalog(data), commit=False)
    collected = tag_names_by_user(data)
    by_user = {
        userid: [
            schemas.CustomerLiveTagItem(tag_type=tag_type, group_name=group, tag_name=name)
            for tag_type, group, name in items
        ]
        for userid, items in collected.items()
    }
    _persist_rule_tags(db, external_userid, by_user)
    return by_user


def _persist_rule_tags(
    db: Session, external_userid: str,
    by_user: Dict[str, List[schemas.CustomerLiveTagItem]],
) -> None:
    """落库客户标签（W41/W43）：整客户删除重插 + state 行更新（空结果也记 state）。

    与客户同步任务共用 app.sync.rule_tags。失败只记日志，详情仍返回这次读到的名称。
    """
    try:
        persist_rule_tag_names(
            db,
            external_userid,
            {
                userid: [
                    (t.tag_type, (t.group_name or "").strip() or None, t.tag_name)
                    for t in items if (t.tag_name or "").strip()
                ]
                for userid, items in by_user.items()
            },
        )
    except Exception:  # noqa: BLE001
        logger.warning("客户标签落库失败 external_userid=%s", external_userid, exc_info=True)


def _mark_rule_tags_failed(db: Optional[Session], external_userid: str) -> None:
    """标记该客户本轮规则组标签拉取失败（W41）：state.tag_count=-1 + fetched_at=now。

    配合 _rule_tags_stale 的失败短 TTL（默认 10 分钟）抑制重试风暴：企微侧异常
    （errcode!=0/网络故障）时不再反复触发无效拉取。未配置接入（HTTPException）
    不标记——配置好后应立即可拉。
    """
    mark_rule_tag_failed(db, external_userid)


def _rule_tags_from_db(
    db: Session, external_userid: str
) -> Dict[str, List[schemas.CustomerLiveTagItem]]:
    """读库客户标签（W41/W43）：``{跟进人 userid: [CustomerLiveTagItem]}``，无记录返回空 dict。

    个人标签（tag_type=2，带分组名）与规则组标签（tag_type=3）一并返回，
    前端按 tag_type 区分展示。
    """
    by_user: Dict[str, List[schemas.CustomerLiveTagItem]] = {}
    for rt in db.execute(
        select(WeComCustomerRuleTag).where(
            WeComCustomerRuleTag.external_userid == external_userid
        )
    ).scalars().all():
        name = (rt.tag_name or "").strip()
        if not name:
            continue
        seen = {
            (item.tag_type, item.tag_name) for item in by_user.get(rt.follow_userid, [])
        }
        if (rt.tag_type, name) in seen:
            continue
        by_user.setdefault(rt.follow_userid, []).append(
            schemas.CustomerLiveTagItem(
                tag_type=rt.tag_type, group_name=rt.group_name, tag_name=name,
            )
        )
    return by_user


def _rule_tags_stale(db: Session, external_userid: str) -> bool:
    """TTL 判定（W41）：无 state 记录、或 fetched_at 早于 TTL 截点 → 过期。

    - 成功拉取（tag_count>=0）：TTL = SCRM_RULE_TAG_TTL_DAYS（默认 7 天）
    - 拉取失败（tag_count<0）：短 TTL = SCRM_RULE_TAG_FAIL_TTL_MINUTES（默认 10 分钟），
      避免企微侧异常时同步任务和详情反复打无效请求
    - TTL=0（SCRM_RULE_TAG_TTL_DAYS=0）恒判过期，即完全禁用缓存每次实时拉
    """
    if RULE_TAG_TTL_DAYS <= 0:
        return True
    state = db.get(WeComCustomerRuleTagState, external_userid)
    if state is None:
        return True
    if state.tag_count is not None and state.tag_count < 0:
        return state.fetched_at < datetime.now() - timedelta(minutes=RULE_TAG_FAIL_TTL_MINUTES)
    return state.fetched_at < datetime.now() - timedelta(days=RULE_TAG_TTL_DAYS)


def _follow_item(f: WeComCustomerFollow, member_names: Dict[int, str],
                 member_store: Dict[int, List[str]],
                 db_tag_names: Optional[Dict[str, Optional[str]]] = None,
                 live_tags: Optional[List[schemas.CustomerLiveTagItem]] = None) -> schemas.CustomerFollowItem:
    tag_ids: List[str] = []
    if f.tag_ids:
        try:
            tag_ids = [t for t in json.loads(f.tag_ids) if t]
        except (ValueError, TypeError):
            tag_ids = []
    tag_names = db_tag_names or {}
    return schemas.CustomerFollowItem(
        wecom_userid=f.wecom_userid,
        member_name=member_names.get(f.member_id or 0, "") or "",
        follow_state=f.follow_state,
        add_way=f.add_way,
        add_time=f.add_time,
        wecom_remark=f.wecom_remark,
        oper_userid=f.oper_userid,
        tag_ids=tag_ids,
        tags=_tag_items(tag_names, tag_ids),
        live_tags=live_tags or [],
        status=f.status or 0,
        sync_time=f.sync_time,
    )


# ---------------------------------------------------------------------------
# GET /{external_userid}/follows 跟进关系明细
# ---------------------------------------------------------------------------
@router.get(
    "/{external_userid}/follows",
    response_model=schemas.CustomerFollowListResponse,
    summary="客户跟进关系明细（行级裁剪）",
)
def list_customer_follows(
    external_userid: str,
    login: LoginUser = Depends(require_perm(PERM_CUSTOMER_READ)),
    db: Session = Depends(get_db),
) -> schemas.CustomerFollowListResponse:
    customer = db.execute(
        select(WeComCustomer).where(WeComCustomer.external_userid == external_userid)
    ).scalar_one_or_none()
    if customer is None:
        raise HTTPException(status_code=404, detail=f"客户 {external_userid} 不存在")
    scope = get_visible_scope(login, db)
    if not _customer_visible(db, customer, scope):
        raise HTTPException(status_code=404, detail=f"客户 {external_userid} 不存在")
    follow_stmt = _follow_scope_stmt(scope).where(
        WeComCustomerFollow.customer_id == customer.id,
    ).order_by(WeComCustomerFollow.status.desc(), WeComCustomerFollow.add_time.asc())
    follows = db.execute(follow_stmt).scalars().all()
    member_ids = {f.member_id for f in follows if f.member_id is not None}
    member_names: Dict[int, str] = {}
    if member_ids:
        member_names = dict(
            db.execute(
                select(WeComMember.id, WeComMember.name).where(WeComMember.id.in_(member_ids))
            ).all()
        )
    member_store = _member_store_labels(db, member_ids)
    # W5：跟进明细标签名解析
    follow_tag_ids: Set[str] = set()
    for f in follows:
        try:
            follow_tag_ids.update(t for t in json.loads(f.tag_ids or "[]") if t)
        except (ValueError, TypeError):
            continue
    db_tag_names = _resolve_tag_names(db, follow_tag_ids)
    items = [_follow_item(f, member_names, member_store, db_tag_names) for f in follows]
    return schemas.CustomerFollowListResponse(total=len(items), items=items)


# ---------------------------------------------------------------------------
# POST /{external_userid}/reveal-unionid 敏感字段明文查看（仅 admin + 审计）
# ---------------------------------------------------------------------------
@router.post(
    "/{external_userid}/reveal-unionid",
    response_model=schemas.RevealUnionidResponse,
    summary="查看 unionid 明文（仅 admin，落审计）",
)
def reveal_unionid(
    external_userid: str,
    login: LoginUser = Depends(require_perm(PERM_CUSTOMER_VIEW_SENSITIVE)),
    db: Session = Depends(get_db),
) -> schemas.RevealUnionidResponse:
    customer = db.execute(
        select(WeComCustomer).where(WeComCustomer.external_userid == external_userid)
    ).scalar_one_or_none()
    if customer is None:
        raise HTTPException(status_code=404, detail=f"客户 {external_userid} 不存在")
    scope = get_visible_scope(login, db)
    if not _customer_visible(db, customer, scope):
        raise HTTPException(status_code=404, detail=f"客户 {external_userid} 不存在")
    unionid = decrypt_sensitive(customer.unionid_enc)
    # 审计：人/时间/对象必记（PRD §5.2；remark 不含明文）
    db.add(SystemAuthLog(
        username=login.username[:64],
        action="sensitive_view",
        status=1,
        remark=f"查看客户 unionid 明文 external_userid={external_userid}",
    ))
    db.commit()
    logger.info(
        "敏感字段明文查看 operator=%s object=customer external_userid=%s（日志不含明文）",
        login.username, external_userid,
    )
    if unionid is None:
        raise HTTPException(status_code=400, detail="该客户无 unionid（企微未返回或未加密落库）")
    return schemas.RevealUnionidResponse(external_userid=external_userid, unionid=unionid)


# ---------------------------------------------------------------------------
# POST /{external_userid}/tags 客户打标签（PRD C-04，W5）
# ---------------------------------------------------------------------------
def _load_follow_for_mark(
    db: Session, customer: WeComCustomer, scope: VisibleScope, wecom_userid: str
) -> WeComCustomerFollow:
    """打标签/备注的前置行级校验：加载该成员对该客户的有效跟进关系。

    - 无有效跟进关系 → 400（接口清单 §3.3：external_userid 必须是 userid 的外部联系人）
    - 跟进成员不在操作者可见域 → 403（SELF 档只能给自己名下客户操作）
    - 客户本身不可见 → 404（防探测，调用方在进入本函数前校验）
    """
    follow = db.execute(
        select(WeComCustomerFollow).where(
            WeComCustomerFollow.customer_id == customer.id,
            WeComCustomerFollow.wecom_userid == wecom_userid,
            WeComCustomerFollow.status == 1,
        )
    ).scalar_one_or_none()
    if follow is None:
        raise HTTPException(
            status_code=400,
            detail=f"成员 {wecom_userid} 与该客户不存在有效跟进关系，无法打标签（external_userid 必须是 userid 的外部联系人）",
        )
    if scope.member_ids is not None and follow.member_id not in scope.member_ids:
        raise HTTPException(
            status_code=403,
            detail="无权通过该成员操作（仅可见域内跟进成员）",
        )
    return follow


@router.post(
    "/{external_userid}/tags",
    response_model=schemas.CustomerMarkTagResponse,
    summary="客户打标签/取消标签（mark_tag 写回企微，逐项结果）",
)
async def mark_customer_tags(
    external_userid: str,
    body: schemas.CustomerMarkTagRequest,
    login: LoginUser = Depends(require_perm(PERM_CUSTOMER_MARK)),
    db: Session = Depends(get_db),
) -> schemas.CustomerMarkTagResponse:
    """给客户打/取消企业标签（PRD C-04）。

    - 行级：客户不可见 404 防探测；wecom_userid 须存在有效跟进关系且在可见域内
    - 幂等：已存在的 add / 不存在的 remove 先跳过（不调企微）
    - 候选标签只来自企业标签库（本地不得创建「本地标签」冒充企业标签）：
      未知 id / 规则组标签逐项判失败，不发起企微调用
    - 每成员每客户标签上限 3000（接口清单 §3.3）
    - 部分失败返回逐项结果（errcode + 可重试提示）；auth_error 不重试、
      rate_limit 退避重试（call_with_retry）
    """
    customer = db.execute(
        select(WeComCustomer).where(WeComCustomer.external_userid == external_userid)
    ).scalar_one_or_none()
    if customer is None:
        raise HTTPException(status_code=404, detail=f"客户 {external_userid} 不存在")
    scope = get_visible_scope(login, db)
    if not _customer_visible(db, customer, scope):
        # 不可探测他人资源存在性（评估报告 §2.2.2 水平越权）
        raise HTTPException(status_code=404, detail=f"客户 {external_userid} 不存在")
    _load_follow_for_mark(db, customer, scope, body.wecom_userid)

    add_tag = [t for t in dict.fromkeys(body.add_tag) if t]       # 去重保序
    remove_tag = [t for t in dict.fromkeys(body.remove_tag) if t]

    # 当前客户已有标签（幂等基准）
    current: Set[str] = set(
        db.execute(
            select(WeComCustomerTag.tag_id).where(WeComCustomerTag.customer_id == customer.id)
        ).scalars()
    )

    results: List[schemas.CustomerMarkTagResultItem] = []

    def _result(tag_id: str, action: str, status: str,
                errcode: Optional[int] = None, errmsg: Optional[str] = None) -> None:
        results.append(schemas.CustomerMarkTagResultItem(
            tag_id=tag_id, action=action, status=status,
            errcode=errcode, errmsg=errmsg,
        ))

    # ① 幂等跳过：add 已存在 / remove 不存在
    to_add: List[str] = []
    for t in add_tag:
        if t in current:
            _result(t, "add", "skipped", errmsg="客户已有该标签（幂等跳过）")
        else:
            to_add.append(t)
    to_remove: List[str] = []
    for t in remove_tag:
        if t not in current:
            _result(t, "remove", "skipped", errmsg="客户无该标签（幂等跳过）")
        else:
            to_remove.append(t)

    # ② 候选标签只来自企业标签库（有效 + 企业标签 type=1；规则组标签不可手动打）
    if to_add or to_remove:
        check_ids = set(to_add) | set(to_remove)
        valid_rows = db.execute(
            select(WeComCorpTag.tag_id, WeComCorpTag.tag_name).where(
                WeComCorpTag.tag_id.in_(check_ids),
                WeComCorpTag.status == 1,
                WeComCorpTag.deleted == 0,
                WeComCorpTag.tag_type == 1,
            )
        ).all()
        valid_ids = {r[0] for r in valid_rows}
        for t in list(to_add):
            if t not in valid_ids:
                _result(t, "add", "failed",
                        errmsg="标签不在企业标签库（或为规则组标签），请先同步标签库/选择企业标签")
                to_add.remove(t)
        for t in list(to_remove):
            if t not in valid_ids:
                _result(t, "remove", "failed",
                        errmsg="标签不在企业标签库（或为规则组标签），无法取消")
                to_remove.remove(t)

    # ③ 每成员每客户标签数上限（企微约束 3000）
    if to_add and len(current) + len(to_add) > CUSTOMER_TAG_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=f"打标后标签数将超过上限 {CUSTOMER_TAG_LIMIT}（当前 {len(current)}）",
        )

    # ④ 调 mark_tag 写回企微（可重试错误经 call_with_retry 退避重试）
    wecom_failed: Optional[WeComApiError] = None
    invalid_tags: List[str] = []
    if to_add or to_remove:
        client = build_corptag_client(db)
        try:
            data = await call_with_retry(
                lambda: client.mark_tag(body.wecom_userid, external_userid, to_add, to_remove)
            )
            invalid_tags = [str(t) for t in data.get("invalid_tags") or []]
        except WeComApiError as exc:
            wecom_failed = exc
            logger.warning(
                "客户打标签企微调用失败 operator=%s external_userid=%s errcode=%s",
                login.username, external_userid, exc.errcode,
            )

    if wecom_failed is not None:
        # 整批失败：逐项标记（保留 errcode 供重试提示）
        for t in to_add:
            _result(t, "add", "failed", errcode=wecom_failed.errcode,
                    errmsg=f"{wecom_failed.errmsg}（可重试）")
        for t in to_remove:
            _result(t, "remove", "failed", errcode=wecom_failed.errcode,
                    errmsg=f"{wecom_failed.errmsg}（可重试）")
    else:
        # 企微成功：本地刷新（以企微成功为准；invalid_tags 为企微侧无效标签）
        invalid_set = set(invalid_tags)
        now = datetime.now()
        for t in to_add:
            if t in invalid_set:
                _result(t, "add", "failed", errmsg="企业微信返回该标签无效（invalid_tags）")
                continue
            _result(t, "add", "success")
            db.merge(WeComCustomerTag(customer_id=customer.id, tag_id=t, sync_time=now))
        for t in to_remove:
            if t in invalid_set:
                _result(t, "remove", "failed", errmsg="企业微信返回该标签无效（invalid_tags）")
                continue
            _result(t, "remove", "success")
            db.execute(
                WeComCustomerTag.__table__.delete().where(
                    WeComCustomerTag.customer_id == customer.id,
                    WeComCustomerTag.tag_id == t,
                )
            )

    success_count = sum(1 for r in results if r.status == "success")
    skipped_count = sum(1 for r in results if r.status == "skipped")
    failed_count = sum(1 for r in results if r.status == "failed")

    # 审计（客户/成员/增删标签数；不含标签明文名防膨胀）
    db.add(SystemAuthLog(
        username=login.username[:64],
        action="customer_mark_tag",
        status=1 if failed_count == 0 else 0,
        remark=(f"客户 {external_userid} 经成员 {body.wecom_userid} "
                f"打标 {len(to_add)} 取消 {len(to_remove)}：成功 {success_count} "
                f"跳过 {skipped_count} 失败 {failed_count}")[:255],
    ))
    db.commit()

    message = "打标签完成"
    if failed_count and not success_count and not skipped_count:
        message = "打标签全部失败，请稍后重试"
        if wecom_failed is not None:
            message = f"打标签失败（errcode={wecom_failed.errcode}）：{wecom_failed.errmsg}"
    elif failed_count:
        message = "打标签部分失败，失败项可重试"

    response = schemas.CustomerMarkTagResponse(
        external_userid=external_userid,
        results=results,
        success_count=success_count,
        skipped_count=skipped_count,
        failed_count=failed_count,
        message=message,
    )
    if failed_count and not success_count and not skipped_count:
        # 全部失败：以 502 上抛结构化结果（FastAPI 允许手动构造响应体）
        return JSONResponse(status_code=502, content=jsonable_encoder(response))
    return response


# ---------------------------------------------------------------------------
# PUT /{external_userid}/remark 客户本地备注（PRD C-03，W5，不写回企微）
# ---------------------------------------------------------------------------
@router.put(
    "/{external_userid}/remark",
    response_model=schemas.CustomerRemarkResponse,
    summary="客户本地备注保存/清空（不写回企业微信）",
)
def update_customer_remark(
    external_userid: str,
    body: schemas.CustomerRemarkRequest,
    login: LoginUser = Depends(require_perm(PERM_CUSTOMER_MARK)),
    db: Session = Depends(get_db),
) -> schemas.CustomerRemarkResponse:
    """本地运营备注（PRD C-03）：仅存 wecom_customer.local_remark，V1 不写回企微。

    - 行级校验口径同打标签（客户可见 404 防探测 + 跟进关系 + 成员在可见域）
    - remark 空串 = 清空本地备注（不影响企微侧任何数据）
    """
    customer = db.execute(
        select(WeComCustomer).where(WeComCustomer.external_userid == external_userid)
    ).scalar_one_or_none()
    if customer is None:
        raise HTTPException(status_code=404, detail=f"客户 {external_userid} 不存在")
    scope = get_visible_scope(login, db)
    if not _customer_visible(db, customer, scope):
        raise HTTPException(status_code=404, detail=f"客户 {external_userid} 不存在")
    _load_follow_for_mark(db, customer, scope, body.wecom_userid)

    remark = body.remark.strip() or None
    customer.local_remark = remark[:500] if remark else None
    customer.updater = login.username[:64]
    db.add(customer)
    db.add(SystemAuthLog(
        username=login.username[:64],
        action="customer_remark_edit",
        status=1,
        remark=(f"客户 {external_userid} 经成员 {body.wecom_userid} "
                f"{'保存本地备注 ' + str(len(body.remark)) + ' 字' if remark else '清空本地备注'}")[:255],
    ))
    db.commit()
    return schemas.CustomerRemarkResponse(
        external_userid=external_userid,
        remark=customer.local_remark,
        message="本地备注已保存（不写回企业微信）" if remark else "本地备注已清空（企微数据不受影响）",
    )
