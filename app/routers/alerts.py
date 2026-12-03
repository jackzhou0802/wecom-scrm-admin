# -*- coding: utf-8 -*-
"""预警规则与预警记录 API 路由（W8，PRD S-04/S-05）。

前缀两组：
- /api/v1/wecom/alert-rules 规则 CRUD + 手动评估（PERM_ALERT_CONFIG：admin/ops_manager）
- /api/v1/wecom/alerts      预警记录列表/标记处理（站内通知列表；未处理=未读）

| 接口 | 方法 | 说明 |
|---|---|---|
| /api/v1/wecom/alert-rules | POST | 创建预警规则 |
| /api/v1/wecom/alert-rules | GET | 规则列表（含停用） |
| /api/v1/wecom/alert-rules/{id} | PUT | 更新规则 |
| /api/v1/wecom/alert-rules/{id} | DELETE | 删除规则（逻辑删） |
| /api/v1/wecom/alert-rules/evaluate | POST | 手动触发一轮评估（可选 stat_date 补拉口径） |
| /api/v1/wecom/alerts | GET | 预警记录分页（status/hit_date 筛选 + unread 未读数） |
| /api/v1/wecom/alerts/{id} | PUT | 标记已处理 / 重置未处理 |

权限与行级（PRD §2.2/§2.3）：
- 规则配置/手动评估/处理：wecom:alert:config 仅 admin/ops_manager
- 记录查看：wecom:alert:read 五角色（wecom_member ❌）；
  行级 = 配置权限全量；其余角色仅见「通知对象含本人（'*' 全员）」的记录
- 通知对象取值顺序：记录 rule_snapshot.notify_targets（规则被改/删仍可追溯），
  快照缺失时回退关联规则当前值
"""
import json
import logging
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import schemas
from app.alerts import evaluate_alerts
from app.db import get_db
from app.models import WeComAlertRecord, WeComAlertRule, WeComDepartment, WeComMember
from app.rbac import (
    PERM_ALERT_CONFIG,
    PERM_ALERT_HANDLE,
    PERM_ALERT_READ,
    LoginUser,
    require_auth,
    require_perm,
)

logger = logging.getLogger("wecom.alerts")

rules_router = APIRouter(prefix="/api/v1/wecom/alert-rules", tags=["预警规则"])
records_router = APIRouter(prefix="/api/v1/wecom/alerts", tags=["预警记录"])


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
ALERT_RULE_NOT_FOUND = "预警规则不存在"
ALERT_RECORD_NOT_FOUND = "预警记录不存在"


def _parse_json_list(raw: Optional[str]) -> List[str]:
    """JSON Text 列 → 字符串列表（坏值/空回退空列表）。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return [str(x) for x in data if x is not None]
    except (TypeError, ValueError):
        pass
    return []


def _snapshot_dict(record: WeComAlertRecord) -> Dict[str, Any]:
    """记录快照 JSON → dict（坏值回退空 dict）。"""
    if not record.rule_snapshot:
        return {}
    try:
        data = json.loads(record.rule_snapshot)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def _record_notify_targets(record: WeComAlertRecord, db: Session) -> List[str]:
    """记录的通知对象：快照优先，回退关联规则当前值。"""
    targets = _snapshot_dict(record).get("notify_targets")
    if isinstance(targets, list) and targets:
        return [str(x) for x in targets if x is not None]
    rule = db.get(WeComAlertRule, record.alert_rule_id)
    if rule is not None:
        targets = _parse_json_list(rule.notify_targets)
        if targets:
            return targets
    return []


def _can_see_record(record: WeComAlertRecord, login: LoginUser, db: Session) -> bool:
    """行级：配置权限全量（路由层已判定），否则通知对象含本人（'*'=全员）。"""
    targets = _record_notify_targets(record, db)
    return "*" in targets or login.username in targets


def _rule_item(rule: WeComAlertRule) -> schemas.AlertRuleItem:
    return schemas.AlertRuleItem(
        id=rule.id,
        rule_name=rule.rule_name,
        metric=rule.metric,
        dimension=rule.dimension,
        threshold=int(rule.threshold or 0),
        compare=rule.compare or ">=",
        stat_period=rule.stat_period or "day",
        stat_period_n=(int(rule.stat_period_n) if rule.stat_period_n is not None else None),
        scope=(_parse_json_list(rule.scope) or None),
        notify_targets=_parse_json_list(rule.notify_targets),
        status=(rule.status or 0),
        creator_name=rule.creator or "",
        create_time=rule.create_time,
        update_time=rule.update_time,
    )


def _apply_rule_fields(rule: WeComAlertRule, body: schemas.AlertRuleCreateRequest, username: str) -> None:
    """创建/更新共用字段写入（scope/notify_targets 序列化为 JSON Text）。"""
    rule.rule_name = body.rule_name
    rule.metric = body.metric
    rule.dimension = body.dimension
    rule.threshold = body.threshold
    rule.compare = body.compare
    rule.stat_period = body.stat_period
    rule.stat_period_n = body.stat_period_n
    rule.scope = json.dumps(body.scope, ensure_ascii=False) if body.scope else None
    rule.notify_targets = json.dumps(body.notify_targets, ensure_ascii=False) if body.notify_targets else None
    rule.status = body.status
    rule.updater = username
    rule.update_time = datetime.now()


def _dimension_name_map(db: Session, records: List[WeComAlertRecord]) -> Dict[str, str]:
    """dimension_key → 展示名：store 规则解析门店名、member 规则解析成员名。"""
    store_keys: List[int] = []
    member_keys: List[str] = []
    for rec in records:
        dim = _snapshot_dict(rec).get("dimension")
        key = rec.dimension_key
        if not key:
            continue
        if dim == "store":
            try:
                store_keys.append(int(key))
            except (TypeError, ValueError):
                pass
        else:
            member_keys.append(key)
    names: Dict[str, str] = {}
    if store_keys:
        for rid, name, store_name in db.execute(
            select(
                WeComDepartment.id, WeComDepartment.name, WeComDepartment.store_name
            ).where(WeComDepartment.id.in_(store_keys))
        ).all():
            names[str(rid)] = store_name or name or ""
    if member_keys:
        for uid, name in db.execute(
            select(WeComMember.wecom_userid, WeComMember.name).where(
                WeComMember.wecom_userid.in_(member_keys)
            )
        ).all():
            names[uid] = name or ""
    return names


def _record_item(record: WeComAlertRecord, snapshot: Dict[str, Any], name: str) -> schemas.AlertRecordItem:
    return schemas.AlertRecordItem(
        id=record.id,
        alert_rule_id=record.alert_rule_id,
        rule_name=record.rule_name,
        metric=snapshot.get("metric"),
        dimension=snapshot.get("dimension"),
        threshold=snapshot.get("threshold"),
        compare=snapshot.get("compare"),
        period_key=record.period_key or "day",
        hit_value=int(record.hit_value or 0),
        hit_date=record.hit_date,
        dimension_key=record.dimension_key or "",
        dimension_name=name,
        status=(record.status or 0),
        handle_time=record.handle_time,
        handle_user=record.handle_user,
        handle_note=record.handle_note,
        create_time=record.create_time,
    )


# ---------------------------------------------------------------------------
# 规则 CRUD（PERM_ALERT_CONFIG）
# ---------------------------------------------------------------------------
@rules_router.post("", response_model=schemas.AlertRuleItem, summary="创建预警规则")
def create_alert_rule(
    body: schemas.AlertRuleCreateRequest,
    login: LoginUser = Depends(require_perm(PERM_ALERT_CONFIG)),
    db: Session = Depends(get_db),
) -> schemas.AlertRuleItem:
    rule = WeComAlertRule(creator=login.username)
    _apply_rule_fields(rule, body, login.username)
    db.add(rule)
    db.commit()
    db.refresh(rule)
    logger.info(
        "预警规则已创建 id=%s name=%s metric=%s dimension=%s threshold=%s operator=%s",
        rule.id, rule.rule_name, rule.metric, rule.dimension, rule.threshold, login.username,
    )
    return _rule_item(rule)


@rules_router.get("", response_model=schemas.AlertRuleListResponse, summary="预警规则列表（含停用）")
def list_alert_rules(
    status: Optional[int] = Query(default=None, ge=0, le=1, description="1 启用 / 0 停用"),
    login: LoginUser = Depends(require_perm(PERM_ALERT_CONFIG)),
    db: Session = Depends(get_db),
) -> schemas.AlertRuleListResponse:
    stmt = select(WeComAlertRule).where(WeComAlertRule.deleted == 0)
    if status is not None:
        stmt = stmt.where(WeComAlertRule.status == status)
    rows = db.execute(stmt.order_by(WeComAlertRule.id.desc())).scalars().all()
    return schemas.AlertRuleListResponse(
        total=len(rows), items=[_rule_item(r) for r in rows]
    )


@rules_router.put("/{rule_id}", response_model=schemas.AlertRuleItem, summary="更新预警规则")
def update_alert_rule(
    rule_id: int,
    body: schemas.AlertRuleCreateRequest,
    login: LoginUser = Depends(require_perm(PERM_ALERT_CONFIG)),
    db: Session = Depends(get_db),
) -> schemas.AlertRuleItem:
    rule = db.get(WeComAlertRule, rule_id)
    if rule is None or rule.deleted:
        raise HTTPException(status_code=404, detail=ALERT_RULE_NOT_FOUND)
    _apply_rule_fields(rule, body, login.username)
    db.add(rule)
    db.commit()
    db.refresh(rule)
    logger.info(
        "预警规则已更新 id=%s name=%s operator=%s", rule.id, rule.rule_name, login.username
    )
    return _rule_item(rule)


@rules_router.delete("/{rule_id}", summary="删除预警规则（逻辑删；历史记录保留快照）")
def delete_alert_rule(
    rule_id: int,
    login: LoginUser = Depends(require_perm(PERM_ALERT_CONFIG)),
    db: Session = Depends(get_db),
) -> dict:
    rule = db.get(WeComAlertRule, rule_id)
    if rule is None or rule.deleted:
        raise HTTPException(status_code=404, detail=ALERT_RULE_NOT_FOUND)
    rule.deleted = 1
    rule.status = 0
    rule.updater = login.username
    rule.update_time = datetime.now()
    db.add(rule)
    db.commit()
    logger.info("预警规则已删除 id=%s name=%s operator=%s", rule.id, rule.rule_name, login.username)
    return {"id": rule.id, "deleted": True}


# ---------------------------------------------------------------------------
# 手动评估（PERM_ALERT_CONFIG）
# ---------------------------------------------------------------------------
@rules_router.post(
    "/evaluate",
    response_model=schemas.AlertEvaluateResponse,
    summary="手动触发一轮预警评估（同规则同周期去重；可选 stat_date 历史口径）",
)
def evaluate_alert_rules(
    stat_date: Optional[date] = Query(default=None, description="统计日（默认今日；补拉历史时传历史日）"),
    login: LoginUser = Depends(require_perm(PERM_ALERT_CONFIG)),
    db: Session = Depends(get_db),
) -> schemas.AlertEvaluateResponse:
    target = stat_date or date.today()
    created = evaluate_alerts(db, stat_date=target)
    return schemas.AlertEvaluateResponse(
        created=created,
        stat_date=target,
        message=f"评估完成：新生成 {created} 条预警记录（同规则同周期已去重）",
    )


# ---------------------------------------------------------------------------
# 预警记录列表（PERM_ALERT_READ；行级=通知对象含本人，配置权限全量）
# ---------------------------------------------------------------------------
@records_router.get(
    "",
    response_model=schemas.AlertRecordListResponse,
    summary="预警记录分页（站内通知；未处理=未读；含 unread 未读数）",
)
def list_alert_records(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    status: Optional[int] = Query(default=None, ge=0, le=3, description="0 待处置 / 1 已处理 / 2 已忽略 / 3 已认领（V1.05 四态）"),
    rule_id: Optional[int] = Query(default=None, description="按规则筛选"),
    hit_date_start: Optional[date] = Query(default=None, description="命中日期起（含）"),
    hit_date_end: Optional[date] = Query(default=None, description="命中日期止（含）"),
    login: LoginUser = Depends(require_perm(PERM_ALERT_READ)),
    db: Session = Depends(get_db),
) -> schemas.AlertRecordListResponse:
    # 配置权限 → 全量（含 unread 全量未读数）；否则行级过滤（通知对象含本人）
    has_config = login.has_perm(PERM_ALERT_CONFIG)
    stmt = select(WeComAlertRecord).where(WeComAlertRecord.deleted == 0)
    if status is not None:
        stmt = stmt.where(WeComAlertRecord.status == status)
    if rule_id is not None:
        stmt = stmt.where(WeComAlertRecord.alert_rule_id == rule_id)
    if hit_date_start is not None:
        stmt = stmt.where(WeComAlertRecord.hit_date >= hit_date_start)
    if hit_date_end is not None:
        stmt = stmt.where(WeComAlertRecord.hit_date <= hit_date_end)
    stmt = stmt.order_by(WeComAlertRecord.id.desc())

    if has_config:
        total = db.execute(
            select(func.count()).select_from(stmt.subquery())
        ).scalar() or 0
        unread_stmt = stmt.where(WeComAlertRecord.status == 0)
        unread = db.execute(
            select(func.count()).select_from(unread_stmt.subquery())
        ).scalar() or 0
        rows = (
            db.execute(stmt.offset((page - 1) * page_size).limit(page_size))
            .scalars()
            .all()
        )
    else:
        # 行级：先取全量候选再按「通知对象含本人」过滤（快照优先回退规则，
        # 规则可被逻辑删——不能仅靠 SQL join 规则表，Python 过滤口径固化）
        rows_all = db.execute(stmt).scalars().all()
        rows = [r for r in rows_all if _can_see_record(r, login, db)]
        total = len(rows)
        unread = sum(1 for r in rows if (r.status or 0) == 0)
        rows = rows[(page - 1) * page_size : (page - 1) * page_size + page_size]

    name_map = _dimension_name_map(db, rows)
    items = [
        _record_item(r, _snapshot_dict(r), name_map.get(r.dimension_key or "", ""))
        for r in rows
    ]
    return schemas.AlertRecordListResponse(
        total=int(total), unread=int(unread), page=page, page_size=page_size, items=items
    )


# ---------------------------------------------------------------------------
# 标记处理（PERM_ALERT_CONFIG：admin/ops_manager）
# ---------------------------------------------------------------------------
@records_router.put("/{record_id}", response_model=schemas.AlertRecordItem, summary="标记预警已处理 / 重置未处理")
def handle_alert_record(
    record_id: int,
    body: schemas.AlertRecordHandleRequest,
    login: LoginUser = Depends(require_auth),
    db: Session = Depends(get_db),
) -> schemas.AlertRecordItem:
    # V1.05 FR-ALERT-001：处置权限 any-of（wecom:alert:handle 或既有 wecom:alert:config）
    if not (login.has_perm(PERM_ALERT_HANDLE) or login.has_perm(PERM_ALERT_CONFIG)):
        raise HTTPException(status_code=403, detail="无处置权限（需 wecom:alert:handle）")
    if body.status == 2 and not (body.note or "").strip():
        raise HTTPException(status_code=400, detail="忽略必须填写原因")
    record = db.get(WeComAlertRecord, record_id)
    if record is None or record.deleted:
        raise HTTPException(status_code=404, detail=ALERT_RECORD_NOT_FOUND)
    record.status = body.status
    if body.status == 0:
        # 重置待处置：清处置留痕（生成端重复命中同口径）
        record.handle_user = None
        record.handle_time = None
        record.handle_note = None
    else:
        record.handle_user = login.username
        record.handle_time = datetime.now()
        record.handle_note = (body.note or "").strip() or None
    record.updater = login.username
    record.update_time = datetime.now()
    db.add(record)
    db.commit()
    db.refresh(record)
    logger.info(
        "预警记录已处理 id=%s status=%s operator=%s", record.id, record.status, login.username
    )
    name_map = _dimension_name_map(db, [record])
    return _record_item(record, _snapshot_dict(record), name_map.get(record.dimension_key or "", ""))
