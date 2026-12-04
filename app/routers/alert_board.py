# -*- coding: utf-8 -*-
"""统一预警看板 API（feat/alert-board-v2，Agent B）。

契约来源：``docs/ALERT_BOARD_CONTRACT.md`` 第三节（看板 API 契约）与第四节
（处置后不再计数与展示）。本模块**只做聚合与归一化展示**，不含任何规则评估逻辑
（评估归 app/alerts.py / app/sync/member_oper_log.py / app/moment_alerts.py）。

三套预警体系（三张独立表）在此收口为统一的 rule_key 卡片墙与明细弹层：

| source       | 表                    | 命中日期列 | 维度键                      | 状态列类型 |
|--------------|-----------------------|-----------|-----------------------------|-----------|
| alertcenter  | wecom_oper_log_alert  | oper_date | userid（哨兵 ``__company__``）| str       |
| w8           | wecom_alert_record    | hit_date  | dimension_key               | int       |
| moment       | wecom_moment_alert    | alert_date| store_dept_id               | int       |

统一状态语义**复用** ``app/alert_disposition.py``（``raw_to_unified`` /
``unified_to_raw`` / ``pending_raw_values``），本模块不另写一套映射。

性能约定：
- 9 张卡的聚合只跑 **3 条 SQL**（每张表一条窄列查询），去重与分组在 Python 侧完成，
  禁止每张卡单独跑一轮全表扫描。
- 成员名 / 门店名解析一律批量 ``in_()``，禁止 N+1。
- 所有 JSON / 日期 / 数值解析均 try/except 兜底，单条脏数据不得让接口 500。
"""
import json
import logging
import os
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import schemas
from app.alert_disposition import (
    pending_raw_values,
    raw_to_unified,
    unified_to_raw,
)
from app.data_scope import VisibleScope, get_visible_scope
from app.db import get_db
from app.models import (
    WeComAlertRecord,
    WeComAlertRule,
    WeComDepartment,
    WeComMember,
    WeComMomentAlert,
    WeComOperLogAlert,
)
from app.rbac import PERM_ALERT_READ, LoginUser, require_perm

logger = logging.getLogger("wecom.alert_board")

router = APIRouter(prefix="/api/v1/wecom/alert-board", tags=["预警看板"])

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
# 「全公司口径」哨兵（规则 2 staff_del_customer_company 用；与 app/routers/oper_log.py
# / app.sync.member_oper_log 一致。历史沿革：原 R3 已整体取消，哨兵值沿用）
SENTINEL_COMPANY = "__company__"
COMPANY_LABEL = "全公司"

# 默认时间窗：看板默认只统计近 30 天（操作预警有 203 条历史积压，最早 7-01）
DEFAULT_WINDOW_DAYS = 30

# W8 规则 3 的定位条件（契约第一节表格）
W8_METRIC = "negative_feedback"
W8_DIMENSION = "store"

# 操作类型码 → 是否会触发预警（契约第一节「操作类型码」表；仅 2/4/21 为 true）
ALERTED_OPER_TYPES: Set[int] = {2, 4, 21}

# 兜底操作类型中文名（app/oper_types.py 由规则引擎 agent 创建，缺失时用本表）
# 操作类型中文名：**单一来源** app/oper_types.py（2026-12-04 payload 实证校正）。
# 不再保留本地副本——三份副本（oper_types / 本文件 / admin.js）正是 12-04 映射冲突的
# 根源（当时本文件与 oper_types 都按错误枚举写，与前端线上校准结果冲突）。
from app.oper_types import ALERTED_OPER_TYPES, OPER_TYPE_NAMES  # noqa: E402

_LEVEL_WEIGHT = {"high": 3, "mid": 2, "low": 1}
_LEVEL_LABEL = {"high": "高级", "mid": "中级", "low": "低级"}

_DOMAIN_LABEL = {"customer": "客户", "operation": "操作", "moment": "朋友圈"}


# ---------------------------------------------------------------------------
# 9 条预警规则元数据（契约第一节，唯一权威；字段名与 3.1 响应严格一致）
# ---------------------------------------------------------------------------
RULE_DEFS: List[Dict[str, Any]] = [
    {
        "rule_key": "staff_del_customer_member",
        "rule_name": "员工主动删除客户",
        "domain": "customer",
        "dimension": "member",
        "dimension_label": "单员工单日",
        "threshold": 10,
        "compare": ">",
        "threshold_text": "> 10 个",
        "env_key": "SCRM_OPERLOG_ALERT_DEL_MEMBER_DAILY",
        "threshold_text_tpl": "{cmp} {t} 个",
        "level": "high",
        "source": "alertcenter",
        "rule_code": "R_DEL_MEMBER",
        "description": "员工单日主动删除客户超过 10 个（已剔除离职继承/管理员分配导致的交接）",
        "description_tpl": "员工单日主动删除客户超过 {t} 个（已剔除离职继承/管理员分配导致的交接）",
        "drill_page": "operlog",
        "drill_params": {"rule_code": "R_DEL_MEMBER"},
    },
    {
        "rule_key": "staff_del_customer_company",
        "rule_name": "员工主动删除客户 · 全司",
        "domain": "customer",
        "dimension": "company",
        "dimension_label": "单公司单日",
        "threshold": 50,
        "compare": ">",
        "threshold_text": "> 50 个",
        "env_key": "SCRM_OPERLOG_ALERT_DEL_COMPANY_DAILY",
        "threshold_text_tpl": "{cmp} {t} 个",
        "level": "high",
        "source": "alertcenter",
        "rule_code": "R_DEL_COMPANY",
        "description": "全公司单日主动删除客户超过 50 个（已剔除离职继承/管理员分配导致的交接）",
        "description_tpl": "全公司单日主动删除客户超过 {t} 个（已剔除离职继承/管理员分配导致的交接）",
        "drill_page": "operlog",
        "drill_params": {"rule_code": "R_DEL_COMPANY"},
    },
    {
        "rule_key": "customer_block_store",
        "rule_name": "客户拉黑/删除成员",
        "domain": "customer",
        "dimension": "store",
        "dimension_label": "单门店单日",
        "threshold": 50,
        "compare": ">",
        "threshold_text": "> 50 个",
        "threshold_text_tpl": "{cmp} {t} 个",
        "level": "high",
        "source": "w8",
        "rule_code": None,
        "description": "门店单日客户拉黑/删除成员超过 50 个（官方 negative_feedback 口径，不做交接剔除）",
        "description_tpl": "门店单日客户拉黑/删除成员超过 {t} 个（官方 negative_feedback 口径，不做交接剔除）",
        "drill_page": "stats",
        # 卡片为聚合结果，无单一门店；前端点开明细行时用该行 store_dept_id 覆盖
        "drill_params": {"store_dept_id": None},
    },
    {
        "rule_key": "new_device_login",
        "rule_name": "新设备登录",
        "domain": "operation",
        "dimension": "member",
        "dimension_label": "单员工单日",
        "threshold": 3,
        "compare": ">",
        "threshold_text": "> 3 次",
        "env_key": "SCRM_OPERLOG_ALERT_NEW_DEVICE_DAILY",
        "threshold_text_tpl": "{cmp} {t} 次",
        "level": "low",
        "source": "alertcenter",
        "rule_code": "R_NEW_DEVICE",
        "description": "员工单日新设备登录超过 3 次",
        "description_tpl": "员工单日新设备登录超过 {t} 次",
        "drill_page": "operlog",
        "drill_params": {"rule_code": "R_NEW_DEVICE"},
    },
    {
        "rule_key": "device_lock_company",
        "rule_name": "锁定设备",
        "domain": "operation",
        "dimension": "company",
        "dimension_label": "单日涉及员工",
        "threshold": 10,
        "compare": ">",
        "threshold_text": "> 10 人",
        "env_key": "SCRM_OPERLOG_ALERT_DEVICE_LOCK_USERS",
        "threshold_text_tpl": "{cmp} {t} 人",
        "level": "low",
        "source": "alertcenter",
        "rule_code": "R_DEVICE_LOCK",
        "description": "单日锁定设备涉及员工超过 10 人（命中值 = 去重成员数）",
        "description_tpl": "单日锁定设备涉及员工超过 {t} 人（命中值 = 去重成员数）",
        "drill_page": "operlog",
        "drill_params": {"rule_code": "R_DEVICE_LOCK"},
    },
    {
        "rule_key": "moment_deliver_rate_low",
        "rule_name": "朋友圈送达率偏低",
        "domain": "moment",
        "dimension": "store",
        "dimension_label": "单门店单日",
        "threshold": 80,
        "compare": "<",
        "threshold_text": "< 80%",
        "moment_const": "PUBLISH_RATE_LIMIT",
        "threshold_text_tpl": "{cmp} {t}%",
        "level": "mid",
        "source": "moment",
        "rule_code": "deliver_rate_low",
        "description": "门店企业朋友圈送达率低于 80%",
        "description_tpl": "门店企业朋友圈送达率低于 {t}%",
        "drill_page": "moments",
        "drill_params": {"rule_code": "deliver_rate_low"},
    },
    {
        "rule_key": "moment_reach_drop",
        "rule_name": "朋友圈触达骤降",
        "domain": "moment",
        "dimension": "store",
        "dimension_label": "单门店单日",
        "threshold": 40,
        "compare": "<=",
        "threshold_text": "≤ 均值 40%",
        "moment_const": "REACH_DROP_RATIO",
        "threshold_text_tpl": "≤ 均值 {t}%",
        "level": "mid",
        "source": "moment",
        "rule_code": "reach_drop",
        "description": "门店当日触达 ≤ 前 7 个有数据日均值的 40%，且当日有企业任务",
        "description_tpl": "门店当日触达 ≤ 前 {base_days} 个有数据日均值的 {t}%，且当日有企业任务",
        "drill_page": "moments",
        "drill_params": {"rule_code": "reach_drop"},
    },
    {
        "rule_key": "moment_reach_spike",
        "rule_name": "朋友圈触达大增",
        "domain": "moment",
        "dimension": "store",
        "dimension_label": "单门店单日",
        "threshold": 400,
        "compare": ">=",
        "threshold_text": "≥ 均值 400%",
        "moment_const": "REACH_SPIKE_RATIO",
        "threshold_text_tpl": "≥ 均值 {t}%",
        "level": "low",
        "source": "moment",
        "rule_code": "reach_spike",
        "description": "门店当日触达 ≥ 前 7 个有数据日均值的 400%，且基准 ≥ 1000",
        "description_tpl": "门店当日触达 ≥ 前 {base_days} 个有数据日均值的 {t}%，且基准 ≥ {spike_baseline}",
        "drill_page": "moments",
        "drill_params": {"rule_code": "reach_spike"},
    },
    {
        "rule_key": "moment_no_publish",
        "rule_name": "企业朋友圈断更",
        "domain": "moment",
        "dimension": "store",
        "dimension_label": "单门店连续天数",
        "threshold": 3,
        "compare": ">",
        "threshold_text": "> 3 天",
        "moment_const": "NO_PUBLISH_DAYS",
        "threshold_text_tpl": "{cmp} {t} 天",
        "level": "mid",
        "source": "moment",
        "rule_code": "no_publish",
        "description": "门店连续超过 3 天无企业朋友圈任务",
        "description_tpl": "门店连续超过 {t} 天无企业朋友圈任务",
        "drill_page": "moments",
        "drill_params": {"rule_code": "no_publish"},
    },
]

RULE_BY_KEY: Dict[str, Dict[str, Any]] = {r["rule_key"]: r for r in RULE_DEFS}

# rule_code → rule_key 反查（各表按 rule_code 落库，卡片按 rule_key 聚合）
_ALERTCENTER_CODE_TO_KEY: Dict[str, str] = {
    r["rule_code"]: r["rule_key"] for r in RULE_DEFS if r["source"] == "alertcenter"
}
_MOMENT_CODE_TO_KEY: Dict[str, str] = {
    r["rule_code"]: r["rule_key"] for r in RULE_DEFS if r["source"] == "moment"
}

UNIFIED_STATUS_ALL = "all"
_UNIFIED_STATUS_CHOICES = ("pending", "claimed", "resolved", "ignored", UNIFIED_STATUS_ALL)


# ---------------------------------------------------------------------------
# 通用小工具（全部带兜底，脏数据不得抛异常）
# ---------------------------------------------------------------------------
def _parse_json_obj(raw: Any) -> Dict[str, Any]:
    """JSON 文本 → dict；空值/坏值/非 dict 一律回退空 dict（绝不抛异常）。"""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _int_or_none(value: Any) -> Optional[int]:
    """宽松取整：None / 非数字 → None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _as_date(value: Any) -> Optional[date]:
    """宽松取日期：date/datetime/ISO 字符串 → date；坏值 → None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _iso(value: Optional[date]) -> Optional[str]:
    return value.isoformat() if isinstance(value, date) else None


def _window_start(include_history: bool) -> Optional[date]:
    """默认时间窗起点；include_history=True → None（不限）。"""
    if include_history:
        return None
    return date.today() - timedelta(days=DEFAULT_WINDOW_DAYS)


def _yesterday() -> date:
    """预警数据是 T-1：today_new 以「昨天」为口径。"""
    return date.today() - timedelta(days=1)


# ---------------------------------------------------------------------------
# 阈值 / 文案的真实来源解析（2026-12-04 修复「展示与判定脱钩」）
# ---------------------------------------------------------------------------
# 背景：RULE_DEFS 里的 threshold / threshold_text / description 原为硬编码常量，
# 与实际判定来源脱钩——运维改阈值后卡片仍显示旧值，运营据此判断必然出错。
# 真实判定来源按 source 分三类：
#   alertcenter → env SCRM_OPERLOG_ALERT_*（与 app.sync.member_oper_log._threshold 同口径）
#   w8          → wecom_alert_rule 表（当前启用规则的 threshold / compare）
#   moment      → app.moment_alerts 模块级常量（import 时已读 env）
# 任何解析异常一律回退 RULE_DEFS 静态值：**看板不得因阈值解析失败而 500**。
def _env_int(env_key: Optional[str], default: int) -> int:
    """读阈值 env（与 app.routers.oper_log._alert_threshold 同口径）。"""
    if not env_key:
        return default
    raw = os.environ.get(env_key)
    if not raw:
        return default
    try:
        return max(1, int(str(raw).strip()))
    except (TypeError, ValueError):
        return default


def _fmt_tpl(tpl: str, **kw: Any) -> str:
    """模板格式化；模板本身写坏时原样返回，绝不抛异常。"""
    try:
        return tpl.format(**kw)
    except (KeyError, IndexError, ValueError):
        return tpl


def _resolve_rule_meta(db: Session, rule: Dict[str, Any]) -> Dict[str, Any]:
    """返回 rule 的副本，threshold / compare / threshold_text / description 换成真实来源值。

    调用方：cards（卡片墙）与 records（明细兜底阈值）。records 的明细行还会优先
    取记录自身的 rule_snapshot / detail.threshold（命中时快照），本函数只提供兜底。
    """
    out = dict(rule)
    src = rule.get("source")
    threshold = rule["threshold"]
    compare = rule["compare"]
    extra: Dict[str, Any] = {}
    try:
        if src == "alertcenter":
            threshold = _env_int(rule.get("env_key"), threshold)
        elif src == "w8":
            # 与 _fetch_w8_rows 的规则子查询同口径（status=1 + deleted=0），
            # 保证「卡片阈值」与「卡片统计的记录」来自同一批规则。
            row = db.execute(
                select(WeComAlertRule.threshold, WeComAlertRule.compare)
                .where(
                    WeComAlertRule.metric == W8_METRIC,
                    WeComAlertRule.dimension == W8_DIMENSION,
                    WeComAlertRule.status == 1,
                    WeComAlertRule.deleted == 0,
                )
                .order_by(WeComAlertRule.id.asc())
                .limit(1)
            ).first()
            if row is not None:
                n = _int_or_none(row[0])
                if n is not None:
                    threshold = n
                if row[1]:
                    compare = str(row[1])
        elif src == "moment":
            from app import moment_alerts as _ma  # 延迟导入：模块级常量已读 env

            const = rule.get("moment_const")
            if const:
                n = _int_or_none(getattr(_ma, const, None))
                if n is not None:
                    threshold = n
            for kw_key, const_name in (
                ("base_days", "BASELINE_DAYS"),
                ("spike_baseline", "REACH_SPIKE_BASELINE"),
            ):
                n = _int_or_none(getattr(_ma, const_name, None))
                if n is not None:
                    extra[kw_key] = n
    except Exception:  # noqa: BLE001
        logger.exception(
            "规则 %s 阈值解析失败，回退 RULE_DEFS 静态默认值", rule.get("rule_key")
        )
        threshold = rule["threshold"]
        compare = rule["compare"]
        extra = {}

    out["threshold"] = threshold
    out["compare"] = compare
    out["threshold_text"] = _fmt_tpl(
        rule.get("threshold_text_tpl") or rule["threshold_text"],
        t=threshold, cmp=compare, **extra
    )
    out["description"] = _fmt_tpl(
        rule.get("description_tpl") or rule["description"],
        t=threshold, cmp=compare, **extra
    )
    return out


# ---------------------------------------------------------------------------
# 可见域（行级数据权限）
# ---------------------------------------------------------------------------
def _visible_store_ids(db: Session, scope: VisibleScope) -> Optional[frozenset]:
    """可见门店（本地部门 id）集合 = 可见部门 ∩ is_store=1；None=不限（ALL）。

    口径与 stats._visible_store_ids / moments._visible_store_ids 一致
    （此处独立实现，避免 routers 循环依赖）。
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


def _store_in_scope(db: Session, scope: VisibleScope, store_dept_id: int) -> bool:
    """门店下钻参数是否落在可见域内（越权门店 → False，查询恒空，不报错）。"""
    visible = _visible_store_ids(db, scope)
    if visible is None:
        return True
    return store_dept_id in visible


def _store_member_userids(db: Session, store_dept_id: int) -> Set[str]:
    """门店 → 成员 userid 集合（复用 stats 的 TTL 缓存映射；失败回退空集）。"""
    try:
        from app.routers.stats import _member_store_ids_cached  # 延迟导入防循环依赖
    except Exception:  # noqa: BLE001
        logger.warning("stats._member_store_ids_cached 不可用，门店下钻降级为空集")
        return set()
    try:
        m2stores = _member_store_ids_cached(db)
    except Exception:  # noqa: BLE001
        logger.exception("成员→门店映射读取失败，门店下钻降级为空集")
        return set()
    mids = [mid for mid, sids in m2stores.items() if store_dept_id in (sids or set())]
    if not mids:
        return set()
    return set(
        db.execute(
            select(WeComMember.wecom_userid).where(WeComMember.id.in_(mids))
        ).scalars()
    )


def _alertcenter_scope_users(scope: VisibleScope) -> Optional[Set[str]]:
    """操作预警可见 userid 集合：可见成员 ∪ 全公司哨兵；None=不限。

    - ALL 档 → None（不加条件）
    - 非 ALL 且可见成员为空（NONE 档）→ 空集（什么都看不到，**不放行哨兵**，
      否则 NONE 账号会看到全公司口径预警）
    """
    if scope.wecom_userids is None:
        return None
    if not scope.wecom_userids:
        return set()
    return set(scope.wecom_userids) | {SENTINEL_COMPANY}


# ---------------------------------------------------------------------------
# 批量名称解析（禁止 N+1）
# ---------------------------------------------------------------------------
def _member_name_map(db: Session, userids: Sequence[str]) -> Dict[str, str]:
    ids = {u for u in userids if u and u != SENTINEL_COMPANY}
    if not ids:
        return {}
    rows = db.execute(
        select(WeComMember.wecom_userid, WeComMember.name).where(
            WeComMember.wecom_userid.in_(ids)
        )
    ).all()
    return {uid: (name or "") for uid, name in rows}


def _store_name_map(db: Session, dept_ids: Sequence[Any]) -> Dict[int, str]:
    ids: Set[int] = set()
    for d in dept_ids:
        n = _int_or_none(d)
        if n:
            ids.add(n)
    if not ids:
        return {}
    rows = db.execute(
        select(WeComDepartment.id, WeComDepartment.name, WeComDepartment.store_name).where(
            WeComDepartment.id.in_(ids)
        )
    ).all()
    return {rid: (store_name or name or "") for rid, name, store_name in rows}


def _member_store_name_map(db: Session, userids: Sequence[str]) -> Dict[str, str]:
    """成员 userid → 门店名（多门店「、」连接；未匹配门店 → HO）。

    复用 stats 的成员→门店映射与门店名映射；任何异常降级为空 dict（store_name=""）。
    """
    ids = {u for u in userids if u and u != SENTINEL_COMPANY}
    if not ids:
        return {}
    try:
        from app.routers.stats import _member_store_ids_cached
    except Exception:  # noqa: BLE001
        return {}
    try:
        m2stores = _member_store_ids_cached(db)
        id2uid = dict(
            db.execute(
                select(WeComMember.id, WeComMember.wecom_userid).where(
                    WeComMember.wecom_userid.in_(ids)
                )
            ).all()
        )
    except Exception:  # noqa: BLE001
        logger.exception("成员→门店映射读取失败，store_name 降级为空")
        return {}
    uid2stores = {id2uid[mid]: sids for mid, sids in m2stores.items() if mid in id2uid}
    name_map = _store_name_map(
        db, [sid for sids in uid2stores.values() for sid in (sids or set())]
    )
    out: Dict[str, str] = {}
    for uid in ids:
        sids = uid2stores.get(uid) or set()
        names = [name_map[sid] for sid in sorted(sids) if sid in name_map and name_map[sid]]
        if sids and names:
            out[uid] = "、".join(names)
        elif sids:
            out[uid] = ""
        else:
            out[uid] = "HO"
    return out


# ---------------------------------------------------------------------------
# 操作预警（alertcenter）命中值 / 文案派生（表本身无 hit_value 列）
# ---------------------------------------------------------------------------
_HIT_VALUE_KEYS = ("real_cnt", "hit_value", "member_cnt", "oplog_cnt", "total", "cnt")


def _alertcenter_hit_value(detail: Dict[str, Any]) -> int:
    """从 detail JSON 派生命中值。

    优先级：real_cnt（剔除交接后的真实值）> hit_value > member_cnt（去重成员数）
    > oplog_cnt > total > cnt；再降级取 items[].cnt 最大值；全缺失 → 0。
    """
    for key in _HIT_VALUE_KEYS:
        if key in detail:
            n = _int_or_none(detail.get(key))
            if n is not None:
                return n
    items = detail.get("items")
    if isinstance(items, list):
        best = 0
        for it in items:
            if isinstance(it, dict):
                n = _int_or_none(it.get("cnt"))
                if n is not None and n > best:
                    best = n
        return best
    return 0


def _alertcenter_detail_text(detail: Dict[str, Any], hit_value: int) -> str:
    """契约口径文案：「操作日志 N − 交接 M = 真实 K」；字段缺失时降级为可读文本。"""
    oplog = _int_or_none(detail.get("oplog_cnt"))
    transfer = _int_or_none(detail.get("transfer_cnt"))
    real = _int_or_none(detail.get("real_cnt"))
    if oplog is not None and transfer is not None and real is not None:
        text = f"操作日志 {oplog} − 交接 {transfer} = 真实 {real}"
        if detail.get("suspect_transfer"):
            text += "（疑似交接批量转移）"
        return text
    parts: List[str] = []
    if oplog is not None:
        parts.append(f"操作日志 {oplog}")
    if transfer is not None:
        parts.append(f"交接 {transfer}")
    if real is not None:
        parts.append(f"真实 {real}")
    if not parts:
        return f"命中值 {hit_value}"
    return "；".join(parts)


# ---------------------------------------------------------------------------
# cards：每张表一条窄列查询 + Python 侧去重分组（禁止每卡一轮全表扫描）
# ---------------------------------------------------------------------------
def _fetch_alertcenter_rows(
    db: Session,
    scope: VisibleScope,
    win_start: Optional[date],
    rule_codes: Optional[Sequence[str]] = None,
    statuses: Optional[Sequence[Any]] = None,
    start: Optional[date] = None,
    end: Optional[date] = None,
    userids: Optional[Set[str]] = None,
) -> List[Tuple]:
    """操作预警窄列查询（id/日期/规则码/userid/状态/detail）。"""
    stmt = select(
        WeComOperLogAlert.id,
        WeComOperLogAlert.oper_date,
        WeComOperLogAlert.rule_code,
        WeComOperLogAlert.userid,
        WeComOperLogAlert.status,
        WeComOperLogAlert.detail,
    ).where(WeComOperLogAlert.deleted == 0)
    codes = list(rule_codes) if rule_codes is not None else list(_ALERTCENTER_CODE_TO_KEY)
    if not codes:
        return []
    stmt = stmt.where(WeComOperLogAlert.rule_code.in_(codes))
    raw_statuses = list(statuses) if statuses is not None else list(pending_raw_values("alertcenter"))
    if not raw_statuses:
        return []
    stmt = stmt.where(WeComOperLogAlert.status.in_(raw_statuses))
    lo = start or win_start
    if lo is not None:
        stmt = stmt.where(WeComOperLogAlert.oper_date >= lo)
    if end is not None:
        stmt = stmt.where(WeComOperLogAlert.oper_date <= end)
    scope_users = _alertcenter_scope_users(scope)
    if scope_users is not None:
        if not scope_users:
            return []
        stmt = stmt.where(WeComOperLogAlert.userid.in_(scope_users))
    if userids is not None:
        if not userids:
            return []
        stmt = stmt.where(WeComOperLogAlert.userid.in_(userids))
    stmt = stmt.order_by(WeComOperLogAlert.id.desc())
    return list(db.execute(stmt).all())


def _fetch_w8_rows(
    db: Session,
    scope: VisibleScope,
    win_start: Optional[date],
    statuses: Optional[Sequence[Any]] = None,
    start: Optional[date] = None,
    end: Optional[date] = None,
    store_dept_id: Optional[int] = None,
) -> List[Tuple]:
    """W8 预警记录窄列查询（规则 3：metric=negative_feedback + dimension=store）。

    规则子查询必须同时过滤 ``status=1``（启用）与 ``deleted=0``（未逻辑删除）：
    规则管理页把规则停用/删除后，看板不应再统计其记录——否则运营会误判
    「规则还在生效」，卡片数字与规则管理页状态永久对不上（2026-12-04 修复）。
    """
    rule_ids = (
        select(WeComAlertRule.id)
        .where(
            WeComAlertRule.metric == W8_METRIC,
            WeComAlertRule.dimension == W8_DIMENSION,
            WeComAlertRule.status == 1,
            WeComAlertRule.deleted == 0,
        )
        .scalar_subquery()
    )
    stmt = select(
        WeComAlertRecord.id,
        WeComAlertRecord.hit_date,
        WeComAlertRecord.dimension_key,
        WeComAlertRecord.status,
        WeComAlertRecord.hit_value,
    ).where(
        WeComAlertRecord.deleted == 0,
        WeComAlertRecord.alert_rule_id.in_(rule_ids),
    )
    raw_statuses = list(statuses) if statuses is not None else list(pending_raw_values("w8"))
    if not raw_statuses:
        return []
    stmt = stmt.where(WeComAlertRecord.status.in_(raw_statuses))
    lo = start or win_start
    if lo is not None:
        stmt = stmt.where(WeComAlertRecord.hit_date >= lo)
    if end is not None:
        stmt = stmt.where(WeComAlertRecord.hit_date <= end)
    visible_stores = _visible_store_ids(db, scope)
    if visible_stores is not None:
        if not visible_stores:
            return []
        stmt = stmt.where(
            WeComAlertRecord.dimension_key.in_({str(sid) for sid in visible_stores})
        )
    if store_dept_id is not None:
        stmt = stmt.where(WeComAlertRecord.dimension_key == str(store_dept_id))
    stmt = stmt.order_by(WeComAlertRecord.id.desc())
    return list(db.execute(stmt).all())


def _fetch_moment_rows(
    db: Session,
    scope: VisibleScope,
    win_start: Optional[date],
    rule_codes: Optional[Sequence[str]] = None,
    statuses: Optional[Sequence[Any]] = None,
    start: Optional[date] = None,
    end: Optional[date] = None,
    store_dept_id: Optional[int] = None,
) -> List[Tuple]:
    """朋友圈预警窄列查询。"""
    stmt = select(
        WeComMomentAlert.id,
        WeComMomentAlert.alert_date,
        WeComMomentAlert.rule_code,
        WeComMomentAlert.store_dept_id,
        WeComMomentAlert.status,
        WeComMomentAlert.hit_value,
    ).where(WeComMomentAlert.deleted == 0)
    codes = list(rule_codes) if rule_codes is not None else list(_MOMENT_CODE_TO_KEY)
    if not codes:
        return []
    stmt = stmt.where(WeComMomentAlert.rule_code.in_(codes))
    raw_statuses = list(statuses) if statuses is not None else list(pending_raw_values("moment"))
    if not raw_statuses:
        return []
    stmt = stmt.where(WeComMomentAlert.status.in_(raw_statuses))
    lo = start or win_start
    if lo is not None:
        stmt = stmt.where(WeComMomentAlert.alert_date >= lo)
    if end is not None:
        stmt = stmt.where(WeComMomentAlert.alert_date <= end)
    visible_stores = _visible_store_ids(db, scope)
    if visible_stores is not None:
        if not visible_stores:
            return []
        stmt = stmt.where(WeComMomentAlert.store_dept_id.in_(sorted(visible_stores)))
    if store_dept_id is not None:
        stmt = stmt.where(WeComMomentAlert.store_dept_id == store_dept_id)
    stmt = stmt.order_by(WeComMomentAlert.id.desc())
    return list(db.execute(stmt).all())


class _CardAgg:
    """单张卡的聚合累加器。"""

    __slots__ = ("pending", "claimed", "today_new", "max_hit_value", "latest_hit_date", "seen")

    def __init__(self) -> None:
        self.pending = 0
        self.claimed = 0
        self.today_new = 0
        self.max_hit_value: Optional[int] = None
        self.latest_hit_date: Optional[date] = None
        self.seen: Set[Tuple[str, str]] = set()

    def add(self, dedup_key: Tuple[str, str], unified: str, hit_date: Optional[date],
            hit_value: int, yesterday: date) -> None:
        """去重：同 (hit_date, dimension_key) 只保留一条。

        调用方按 **id 降序**喂入（各 fetch 函数 order_by id.desc()），
        因此「先到先得」= 保留 id 最大那条（契约 §4 去重口径）。
        """
        if dedup_key in self.seen:
            return
        self.seen.add(dedup_key)
        if unified == "pending":
            self.pending += 1
        elif unified == "claimed":
            self.claimed += 1
        else:
            return
        if hit_date is not None and hit_date == yesterday:
            self.today_new += 1
        if hit_value is not None and (self.max_hit_value is None or hit_value > self.max_hit_value):
            self.max_hit_value = hit_value
        if hit_date is not None and (self.latest_hit_date is None or hit_date > self.latest_hit_date):
            self.latest_hit_date = hit_date


@router.get(
    "/cards",
    response_model=schemas.AlertBoardCardsResponse,
    summary="预警看板卡片墙（只统计未处置 pending+claimed）",
)
def get_alert_board_cards(
    include_history: bool = Query(
        default=False, description="true=统计全量历史（默认只统计近 30 天）"
    ),
    login: LoginUser = Depends(require_perm(PERM_ALERT_READ)),
    db: Session = Depends(get_db),
) -> schemas.AlertBoardCardsResponse:
    """9 张卡全部返回（无数据的卡 pending_count=0 也返回）。

    聚合成本：三张表各一条窄列查询（3 条 SQL），去重与分组在 Python 侧完成。
    """
    win_start = _window_start(include_history)
    yesterday = _yesterday()
    scope = get_visible_scope(login, db)
    aggs: Dict[str, _CardAgg] = {r["rule_key"]: _CardAgg() for r in RULE_DEFS}

    # ① 操作预警（规则 1/2/4/5）
    try:
        for _id, oper_date, rule_code, userid, status, detail in _fetch_alertcenter_rows(
            db, scope=scope, win_start=win_start
        ):
            rule_key = _ALERTCENTER_CODE_TO_KEY.get(rule_code)
            if not rule_key:
                continue
            unified = raw_to_unified("alertcenter", status)
            hit_date = _as_date(oper_date)
            hit_value = _alertcenter_hit_value(_parse_json_obj(detail))
            aggs[rule_key].add(
                (str(hit_date), str(userid or "")), unified, hit_date, hit_value, yesterday
            )
    except Exception:  # noqa: BLE001
        logger.exception("操作预警卡片聚合失败（该来源降级为 0，不影响其他卡）")

    # ② W8 数据预警（规则 3）
    try:
        for _id, hit_date, dimension_key, status, hit_value in _fetch_w8_rows(
            db, scope=scope, win_start=win_start
        ):
            unified = raw_to_unified("w8", status)
            hd = _as_date(hit_date)
            aggs["customer_block_store"].add(
                (str(hd), str(dimension_key or "")),
                unified,
                hd,
                _int_or_none(hit_value) or 0,
                yesterday,
            )
    except Exception:  # noqa: BLE001
        logger.exception("W8 预警卡片聚合失败（该来源降级为 0，不影响其他卡）")

    # ③ 朋友圈预警（规则 6/7/8/9）
    try:
        for _id, alert_date, rule_code, store_dept_id, status, hit_value in _fetch_moment_rows(
            db, scope=scope, win_start=win_start
        ):
            rule_key = _MOMENT_CODE_TO_KEY.get(rule_code)
            if not rule_key:
                continue
            unified = raw_to_unified("moment", status)
            hd = _as_date(alert_date)
            aggs[rule_key].add(
                (str(hd), str(store_dept_id)),
                unified,
                hd,
                _int_or_none(hit_value) or 0,
                yesterday,
            )
    except Exception:  # noqa: BLE001
        logger.exception("朋友圈预警卡片聚合失败（该来源降级为 0，不影响其他卡）")

    cards: List[schemas.AlertBoardCard] = []
    total_pending = 0
    by_level = {"high": 0, "mid": 0, "low": 0}
    total_today_new = 0
    latest: Optional[date] = None
    for rule_static in RULE_DEFS:
        # 阈值 / 文案换成真实判定来源（env / DB / moment 常量），不再用硬编码值
        rule = _resolve_rule_meta(db, rule_static)
        agg = aggs[rule["rule_key"]]
        total_pending += agg.pending
        by_level[rule["level"]] = by_level.get(rule["level"], 0) + agg.pending
        total_today_new += agg.today_new
        if agg.latest_hit_date is not None and (latest is None or agg.latest_hit_date > latest):
            latest = agg.latest_hit_date
        cards.append(
            schemas.AlertBoardCard(
                rule_key=rule["rule_key"],
                rule_name=rule["rule_name"],
                domain=rule["domain"],
                domain_label=_DOMAIN_LABEL.get(rule["domain"], rule["domain"]),
                dimension=rule["dimension"],
                dimension_label=rule["dimension_label"],
                threshold=rule["threshold"],
                compare=rule["compare"],
                threshold_text=rule["threshold_text"],
                level=rule["level"],
                level_label=_LEVEL_LABEL.get(rule["level"], rule["level"]),
                pending_count=agg.pending,
                claimed_count=agg.claimed,
                today_new=agg.today_new,
                latest_hit_date=agg.latest_hit_date,
                max_hit_value=agg.max_hit_value,
                description=rule["description"],
                drill=schemas.AlertBoardDrill(
                    modal=True, page=rule["drill_page"], params=dict(rule["drill_params"])
                ),
            )
        )

    # 排序：level 权重降序 → pending_count 降序 → rule_key 升序
    cards.sort(
        key=lambda c: (-_LEVEL_WEIGHT.get(c.level, 0), -c.pending_count, c.rule_key)
    )

    return schemas.AlertBoardCardsResponse(
        summary=schemas.AlertBoardSummary(
            total_pending=total_pending,
            high=by_level.get("high", 0),
            mid=by_level.get("mid", 0),
            low=by_level.get("low", 0),
            today_new=total_today_new,
            latest_hit_date=latest,
        ),
        cards=cards,
    )


# ---------------------------------------------------------------------------
# records：弹层明细（三表归一化）
# ---------------------------------------------------------------------------
def _status_raw_filter(source: str, status: str) -> List[Any]:
    """统一态 → 该表原始 status 列表（all → 四态全量）。

    注意：各 fetch 函数的 ``statuses=None`` 表示「只取未处置」（cards 用），
    因此这里必须返回显式列表，不能用 None 表达「不过滤」。
    """
    if status == UNIFIED_STATUS_ALL:
        if source == "alertcenter":
            return ["pending", "claimed", "done", "ignored"]
        return [0, 1, 2, 3]
    return [unified_to_raw(source, status)]


def _w8_dimension_of(snapshot: Dict[str, Any]) -> str:
    dim = snapshot.get("dimension")
    return str(dim) if dim else W8_DIMENSION


@router.get(
    "/records",
    response_model=schemas.AlertBoardRecordsResponse,
    summary="预警看板弹层明细（三表归一化；status 输出统一态）",
)
def get_alert_board_records(
    rule_key: str = Query(..., max_length=64, description="契约第一节的 rule_key（必填）"),
    status: str = Query(
        default="pending", description="pending|claimed|resolved|ignored|all"
    ),
    start: Optional[date] = Query(default=None, description="命中日期起（含）"),
    end: Optional[date] = Query(default=None, description="命中日期止（含）"),
    store_dept_id: Optional[int] = Query(default=None, description="门店筛选（本地部门 id）"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    include_history: bool = Query(
        default=False, description="true=不限时间窗（默认近 30 天；显式传 start 时以 start 为准）"
    ),
    login: LoginUser = Depends(require_perm(PERM_ALERT_READ)),
    db: Session = Depends(get_db),
) -> schemas.AlertBoardRecordsResponse:
    rule = RULE_BY_KEY.get(rule_key)
    if rule is None:
        raise HTTPException(status_code=400, detail=f"未知 rule_key：{rule_key}")
    if status not in _UNIFIED_STATUS_CHOICES:
        raise HTTPException(
            status_code=400,
            detail=f"非法 status：{status}（可选 {'/'.join(_UNIFIED_STATUS_CHOICES)}）",
        )

    source = rule["source"]
    scope = get_visible_scope(login, db)
    win_start = _window_start(include_history)
    raw_statuses = _status_raw_filter(source, status)
    # 兜底阈值取真实判定来源；明细行会优先用记录自身的命中时快照（见各 _build_*）
    rule = _resolve_rule_meta(db, rule)

    # 门店下钻守卫：越权门店 → 恒空（不报错，防探测）
    if store_dept_id is not None and not _store_in_scope(db, scope, store_dept_id):
        return schemas.AlertBoardRecordsResponse(
            total=0, page=page, page_size=page_size, items=[]
        )

    # ---- 第一步：窄列取候选 id（去重 + 分页在 Python 侧完成，避免大结果集） ----
    if source == "alertcenter":
        userids: Optional[Set[str]] = None
        if store_dept_id is not None:
            userids = _store_member_userids(db, store_dept_id)
            if not userids:
                return schemas.AlertBoardRecordsResponse(
                    total=0, page=page, page_size=page_size, items=[]
                )
        candidates = [
            (rid, _as_date(oper_date), str(userid or ""))
            for rid, oper_date, _code, userid, _st, _detail in _fetch_alertcenter_rows(
                db,
                scope=scope,
                win_start=win_start,
                rule_codes=[rule["rule_code"]],
                statuses=raw_statuses,
                start=start,
                end=end,
                userids=userids,
            )
        ]
    elif source == "w8":
        candidates = [
            (rid, _as_date(hit_date), str(dimension_key or ""))
            for rid, hit_date, dimension_key, _st, _hv in _fetch_w8_rows(
                db,
                scope=scope,
                win_start=win_start,
                statuses=raw_statuses,
                start=start,
                end=end,
                store_dept_id=store_dept_id,
            )
        ]
    else:  # moment
        candidates = [
            (rid, _as_date(alert_date), str(store_dept_id_col))
            for rid, alert_date, _code, store_dept_id_col, _st, _hv in _fetch_moment_rows(
                db,
                scope=scope,
                win_start=win_start,
                rule_codes=[rule["rule_code"]],
                statuses=raw_statuses,
                start=start,
                end=end,
                store_dept_id=store_dept_id,
            )
        ]

    # 去重：同 (hit_date, dimension_key) 只保留 id 最大那条
    # （candidates 已按 id 降序，先到先得）
    dedup: Dict[Tuple[str, str], Tuple[int, Optional[date], str]] = {}
    for rid, hd, dim in candidates:
        key = (str(hd), dim)
        if key not in dedup:
            dedup[key] = (rid, hd, dim)
    ordered = sorted(
        dedup.values(),
        key=lambda t: (t[1] or date.min, t[0]),
        reverse=True,
    )
    total = len(ordered)
    offset = (page - 1) * page_size
    page_ids = [t[0] for t in ordered[offset : offset + page_size]]
    if not page_ids:
        return schemas.AlertBoardRecordsResponse(
            total=total, page=page, page_size=page_size, items=[]
        )

    # ---- 第二步：按 id 批量取完整行 + 归一化 ----
    if source == "alertcenter":
        items = _build_alertcenter_items(db, rule, page_ids)
    elif source == "w8":
        items = _build_w8_items(db, rule, page_ids)
    else:
        items = _build_moment_items(db, rule, page_ids)

    return schemas.AlertBoardRecordsResponse(
        total=total, page=page, page_size=page_size, items=items
    )


def _build_alertcenter_items(
    db: Session, rule: Dict[str, Any], page_ids: List[int]
) -> List[schemas.AlertBoardRecordItem]:
    rows = db.execute(
        select(WeComOperLogAlert).where(WeComOperLogAlert.id.in_(page_ids))
    ).scalars().all()
    by_id = {r.id: r for r in rows}
    userids = [r.userid for r in rows if r.userid and r.userid != SENTINEL_COMPANY]
    name_map = _member_name_map(db, userids)
    store_map = _member_store_name_map(db, userids)
    out: List[schemas.AlertBoardRecordItem] = []
    for rid in page_ids:
        r = by_id.get(rid)
        if r is None:
            continue
        detail = _parse_json_obj(r.detail)
        hit_value = _alertcenter_hit_value(detail)
        is_company = r.userid == SENTINEL_COMPANY
        # 阈值优先取评估引擎写入 detail 的命中时阈值；缺失才回退当前 env 值
        rec_threshold = _int_or_none(detail.get("threshold"))
        if rec_threshold is None:
            rec_threshold = rule["threshold"]
        # 成员名解析不到（成员已从通讯录删除/未同步）时回退裸 userid，
        # 避免前端出现空维度名（空串比裸 id 更难排查）
        member_name = name_map.get(r.userid) or (r.userid or "")
        out.append(
            schemas.AlertBoardRecordItem(
                id=r.id,
                source="alertcenter",
                rule_key=rule["rule_key"],
                rule_name=rule["rule_name"],
                level=rule["level"],
                hit_date=_as_date(r.oper_date),
                dimension_key=r.userid or "",
                dimension_name=COMPANY_LABEL if is_company else member_name,
                store_name="" if is_company else store_map.get(r.userid, ""),
                hit_value=hit_value,
                threshold=rec_threshold,
                detail=detail,
                detail_text=_alertcenter_detail_text(detail, hit_value),
                status=raw_to_unified("alertcenter", r.status),
                handled_by=r.handled_by,
                handled_at=r.handled_at,
                handle_note=r.handle_note,
            )
        )
    return out


def _build_w8_items(
    db: Session, rule: Dict[str, Any], page_ids: List[int]
) -> List[schemas.AlertBoardRecordItem]:
    rows = db.execute(
        select(WeComAlertRecord).where(WeComAlertRecord.id.in_(page_ids))
    ).scalars().all()
    by_id = {r.id: r for r in rows}
    store_keys: List[str] = []
    member_keys: List[str] = []
    dims: Dict[int, str] = {}
    for r in rows:
        dim = _w8_dimension_of(_parse_json_obj(r.rule_snapshot))
        dims[r.id] = dim
        key = r.dimension_key or ""
        if not key:
            continue
        if dim == "store":
            store_keys.append(key)
        else:
            member_keys.append(key)
    store_name_map = _store_name_map(db, store_keys)
    member_name_map = _member_name_map(db, member_keys)
    out: List[schemas.AlertBoardRecordItem] = []
    for rid in page_ids:
        r = by_id.get(rid)
        if r is None:
            continue
        dim = dims.get(r.id, W8_DIMENSION)
        key = r.dimension_key or ""
        if dim == "store":
            sid = _int_or_none(key)
            # 门店名解析不到（部门被删/未同步）时回退裸 id，避免空维度名
            name = (store_name_map.get(sid, "") if sid is not None else "") or key
            store_name = name
        else:
            name = member_name_map.get(key) or key
            store_name = ""
        snapshot = _parse_json_obj(r.rule_snapshot)
        hit_value = _int_or_none(r.hit_value) or 0
        # 阈值优先取命中时快照（规则事后被改/删，记录仍按当时口径可追溯）；
        # 快照缺失或脏值才回退当前生效规则值。
        snap_threshold = _int_or_none(snapshot.get("threshold"))
        rec_threshold = snap_threshold if snap_threshold is not None else rule["threshold"]
        rec_compare = str(snapshot.get("compare") or "") or rule["compare"]
        out.append(
            schemas.AlertBoardRecordItem(
                id=r.id,
                source="w8",
                rule_key=rule["rule_key"],
                rule_name=rule["rule_name"],
                level=rule["level"],
                hit_date=_as_date(r.hit_date),
                dimension_key=key,
                dimension_name=name,
                store_name=store_name,
                hit_value=hit_value,
                threshold=rec_threshold,
                detail=snapshot,
                detail_text=(
                    f"{rule['rule_name']}：命中值 {hit_value}"
                    f"（阈值 {rec_compare} {rec_threshold}）"
                ),
                status=raw_to_unified("w8", r.status),
                handled_by=r.handle_user,
                handled_at=r.handle_time,
                handle_note=r.handle_note,
            )
        )
    return out


def _build_moment_items(
    db: Session, rule: Dict[str, Any], page_ids: List[int]
) -> List[schemas.AlertBoardRecordItem]:
    rows = db.execute(
        select(WeComMomentAlert).where(WeComMomentAlert.id.in_(page_ids))
    ).scalars().all()
    by_id = {r.id: r for r in rows}
    out: List[schemas.AlertBoardRecordItem] = []
    for rid in page_ids:
        r = by_id.get(rid)
        if r is None:
            continue
        text = r.detail or ""
        out.append(
            schemas.AlertBoardRecordItem(
                id=r.id,
                source="moment",
                rule_key=rule["rule_key"],
                rule_name=rule["rule_name"],
                level=rule["level"],
                hit_date=_as_date(r.alert_date),
                dimension_key=str(r.store_dept_id),
                dimension_name=r.store_name or str(r.store_dept_id),
                store_name=r.store_name or "",
                hit_value=_int_or_none(r.hit_value) or 0,
                threshold=rule["threshold"],
                # moment 的 detail 是纯文本：包成 {"text": ...}，原文另放 detail_text
                detail={"text": text},
                detail_text=text,
                status=raw_to_unified("moment", r.status),
                handled_by=r.handled_by,
                handled_at=r.handled_at,
                handle_note=r.handle_note,
            )
        )
    return out


# ---------------------------------------------------------------------------
# oper-types：18 种操作类型中文名映射（前端缓存，禁止再出现「类型 N」）
# ---------------------------------------------------------------------------
@router.get(
    "/oper-types",
    response_model=schemas.AlertBoardOperTypesResponse,
    summary="操作类型码 → 中文名映射（18 种；alerted 标记是否会触发预警）",
)
def get_alert_board_oper_types(
    login: LoginUser = Depends(require_perm(PERM_ALERT_READ)),
) -> schemas.AlertBoardOperTypesResponse:
    names: Dict[int, str] = dict(OPER_TYPE_NAMES)
    items = [
        schemas.AlertBoardOperTypeItem(
            code=code, name=names[code], alerted=code in ALERTED_OPER_TYPES
        )
        for code in sorted(names)
    ]
    return schemas.AlertBoardOperTypesResponse(items=items)
