# -*- coding: utf-8 -*-
"""预警引擎（PRD S-04/S-05，W8）。

评估时机：
- 统计同步落库后自动评估（app/sync/runner.py 的 finally 钩子——失败/部分数据也评估，
  口径：部分数据也评估，宁缺勿漏按当日已有数据判定）
- 手动触发：POST /api/v1/wecom/alert-rules/evaluate（配置权限）

评估算法（evaluate_alerts）：
- 加载启用规则（status=1 且未删）
- 每条规则按 metric/dimension/统计周期聚合：
  * day 周期：窗口 [stat_date, stat_date]
  * n_days 周期：窗口 [stat_date-(N-1), stat_date]（窗口终点=统计日）
  * dimension=store：GROUP BY 门店（scope 限定门店部门 id 集合，空=全部）
  * dimension=member：GROUP BY 成员（scope 限定成员集合，空=全部）
  * **metric=new_contact（2026-12-04 起）走本地真实新增口径**：wecom_customer_follow
    的 add_time 落在窗口内且 add_way∈1..16（主动添加），与 stats 全站新增口径一致；
    官方 92132 new_contact_cnt 混入继承/分配（add_way=201/202）且不可剔除，不再用于评估。
    门店维度按「成员 → 部门树上溯最近 is_store=1」归属（复用 moment_alerts._user_store_map），
    未归属门店（HO）成员不计入任一门店（与官方表 store_dept_id IS NOT NULL 行为一致）
  * metric=negative_feedback 仍走官方 wecom_stat_daily（客户删除/拉黑，官方口径不含交接）
    —— 契约规则 3「客户拉黑/删除成员 · 单门店」（rule_key=customer_block_store，
    level=high，阈值 >50）即 metric=negative_feedback + dimension=store：
    按 `wecom_stat_daily.store_dept_id` 聚合 `negative_feedback_cnt`（该表是**成员粒度**，
    门店口径须 SUM 后比阈值；`store_dept_id IS NOT NULL AND != 0`——HO 哨兵不是门店，
    其流失量不并入任一门店、也不单独作为一桶报警，见 _evaluate 内注释），
    **不做交接剔除**（契约第二节实证：官方流失基本不含交接）。
    阈值/比较方向全部来自 wecom_alert_rule 表，本模块不硬编码。
- 命中（threshold compare 聚合值）→ 生成预警记录
- **同规则同周期去重**：(alert_rule_id, hit_date, dimension_key) 唯一约束 +
  先查后插双保险——同一 hit_date 内多次评估只生成一条（不重复推送）；
  跨日（窗口滑动/次日统计）hit_date 变化 → 生成新记录（跨周期不去重）
- 停用规则不参与评估

通知渠道（S-05）：
- 本包仅**站内**：预警记录列表即通知列表，「未处理」即「未读」
- 企微消息 / 邮件：接口位预留（NOTIFY_CHANNELS 枚举 + 后续接入点），不实现

行级（记录查看，routers/alerts.py 落地）：
- 配置权限（admin/ops_manager）全量；其余角色仅见通知对象含本人的记录
  （notify_targets 为 username 列表，'*' 表示全员）
"""
import json
import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.calibers import ADD_WAY_ACTIVE
from app.models import (
    WeComAlertRecord,
    WeComAlertRule,
    WeComCustomerFollow,
    WeComStatDaily,
)

logger = logging.getLogger("wecom.alerts")

# 通知渠道枚举（S-05：本包仅站内；其余为接口位预留）
NOTIFY_CHANNELS = ("inapp", "wecom_msg", "email")
ENABLED_CHANNELS = ("inapp",)  # 企微消息/邮件接入时追加（TODO: W 后续包）

# 指标 → 官方统计列映射（metric 白名单）。
# new_contact 仅作白名单校验与历史兼容：2026-12-04 起评估改走本地真实新增口径
# （见 _new_contact_groups_local），不再聚合该列。
METRIC_COLUMNS = {
    "new_contact": WeComStatDaily.new_contact_cnt,
    "negative_feedback": WeComStatDaily.negative_feedback_cnt,
}

OPERATOR = "admin"


def _parse_scope(raw: Optional[str]) -> Optional[List[str]]:
    """解析规则 scope JSON → 集合（None/空=不限）。"""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, list) and data:
            return [str(x) for x in data if x is not None]
    except (TypeError, ValueError):
        pass
    return None


def rule_snapshot_dict(rule: WeComAlertRule) -> Dict[str, Any]:
    """命中时的规则快照（规则被改/删后记录仍可读、可追溯）。"""
    return {
        "rule_name": rule.rule_name,
        "metric": rule.metric,
        "dimension": rule.dimension,
        "threshold": rule.threshold,
        "compare": rule.compare,
        "stat_period": rule.stat_period,
        "stat_period_n": rule.stat_period_n,
        "scope": _parse_scope(rule.scope),
        "notify_targets": _parse_scope(rule.notify_targets),
        "notify_channels": list(ENABLED_CHANNELS),
    }


def _rule_window(rule: WeComAlertRule, stat_date: date) -> Tuple[date, date, str]:
    """规则的统计窗口与周期标识。

    - day：[stat_date, stat_date]，period_key="day"
    - n_days：[stat_date-(N-1), stat_date]，period_key=f"n_days:{N}"
      （窗口终点=统计日——去重键 hit_date 用窗口终点，同日内多次评估只一条）
    """
    if rule.stat_period == "n_days" and rule.stat_period_n:
        n = max(int(rule.stat_period_n), 1)
        return stat_date - timedelta(days=n - 1), stat_date, f"n_days:{n}"
    return stat_date, stat_date, "day"


def _metric_column(metric: str):
    col = METRIC_COLUMNS.get(metric)
    if col is None:
        raise ValueError(f"非法预警指标: {metric}")
    return col


def _hit(threshold: int, compare: str, value: int) -> bool:
    """阈值比较。

    支持 compare ∈ {>, >=, <, <=, ==}（未知值按历史默认 ">=" 处理，向后兼容）。
    契约规则 3「客户拉黑/删除成员 · 单门店」语义是「> 50」，需要严格大于——
    若规则行以 compare=">" 配置（阈值由 wecom_alert_rule 表决定，本模块**不硬编码**），
    必须按严格大于判定，否则 50 会被误判命中。
    """
    if compare == ">":
        return value > threshold
    if compare == "<":
        return value < threshold
    if compare == "<=":
        return value <= threshold
    if compare == "==":
        return value == threshold
    return value >= threshold


def _new_contact_groups_local(
    db: Session,
    dimension: str,
    window_start: date,
    window_end: date,
    scope: Optional[List[str]],
) -> List[Tuple[str, int]]:
    """「新增客户」按维度聚合 [(dimension_key, 命中值)]——本地真实新增口径。

    口径与 stats 全站新增一致（2026-12-04）：wecom_customer_follow 中 add_time
    落在 [window_start 0 点, window_end+1 日 0 点) 且 add_way∈1..16（主动添加）
    的关系行数（客户 × 跟进成员，不去重）；不按 status 过滤（当日添加当日解除
    官方同样计入新增）。官方 92132 new_contact_cnt 混入继承/分配且不可剔除。

    - dimension=member：GROUP BY wecom_userid；scope 为 userid 集合（空=全部）
    - dimension=store：先按成员聚合，再按「成员 → 部门树上溯最近 is_store=1」
      归属（复用 moment_alerts._user_store_map，与 groups/stats 同口径）；一成员
      多店则各店各计一次；未归属门店（HO）成员不计入任一门店；scope 为门店本地
      部门 id 集合（JSON 数字列表），过滤归属门店
    """
    day_start = datetime.combine(window_start, time.min)
    day_end = datetime.combine(window_end, time.min) + timedelta(days=1)
    stmt = (
        select(WeComCustomerFollow.wecom_userid, func.count())
        .where(
            WeComCustomerFollow.add_time >= day_start,
            WeComCustomerFollow.add_time < day_end,
            WeComCustomerFollow.add_way.in_(ADD_WAY_ACTIVE),
            WeComCustomerFollow.wecom_userid.isnot(None),
        )
        .group_by(WeComCustomerFollow.wecom_userid)
    )
    if dimension != "store" and scope is not None:
        stmt = stmt.where(WeComCustomerFollow.wecom_userid.in_(scope))
    rows = db.execute(stmt).all()

    if dimension != "store":
        return [(str(uid), int(cnt or 0)) for uid, cnt in rows if uid]

    # 门店维度：成员计数 → 归属门店（部门树上溯 is_store=1）
    from app.moment_alerts import _user_store_map

    uid_store = _user_store_map(db, [str(uid) for uid, _ in rows if uid])
    scope_ids: Optional[set] = None
    if scope is not None:
        scope_ids = set()
        for x in scope:
            try:
                scope_ids.add(int(x))
            except (TypeError, ValueError):
                continue
    totals: Dict[int, int] = {}
    for uid, cnt in rows:
        for sid in uid_store.get(str(uid), {}):
            if scope_ids is not None and sid not in scope_ids:
                continue
            totals[sid] = totals.get(sid, 0) + int(cnt or 0)
    return [(str(sid), v) for sid, v in totals.items()]


def _reset_rehit(db, record_id: int) -> None:
    """同键已 resolved/ignored 再命中 → 重置 pending 并清处置留痕（V1.05 FR-ALERT-001）。"""
    from app.alert_disposition import reset_pending

    rec = db.get(WeComAlertRecord, record_id)
    if rec is not None and reset_pending(rec, "w8"):
        db.add(rec)


def evaluate_alerts(db: Session, stat_date: Optional[date] = None) -> int:
    """对全部启用规则执行一轮评估（阻塞至完成）。返回新生成的记录数。

    - stat_date：统计日（默认今日；补拉历史日期时传历史日，
      day 规则命中该日、n_days 窗口以该日为终点）
    - 去重：同规则同 hit_date 同 dimension_key 只一条（先查后插 +
      uk_rule_date_key 唯一约束兜底）
    """
    stat_date = stat_date or date.today()
    rules = db.execute(
        select(WeComAlertRule).where(
            WeComAlertRule.status == 1, WeComAlertRule.deleted == 0
        )
    ).scalars().all()
    if not rules:
        return 0

    created = 0
    now = datetime.now()
    for rule in rules:
        try:
            if rule.metric not in METRIC_COLUMNS:
                raise ValueError(f"非法预警指标: {rule.metric}")
            window_start, window_end, period_key = _rule_window(rule, stat_date)
            scope = _parse_scope(rule.scope)
            if rule.metric == "new_contact":
                # 本地真实新增口径（add_way∈1..16），与 stats 全站一致
                groups = _new_contact_groups_local(
                    db, rule.dimension, window_start, window_end, scope
                )
            else:
                col = _metric_column(rule.metric)
                stmt = (
                    select(
                        WeComStatDaily.store_dept_id if rule.dimension == "store"
                        else WeComStatDaily.member_userid,
                        func.sum(col),
                    )
                    .where(
                        WeComStatDaily.stat_date >= window_start,
                        WeComStatDaily.stat_date <= window_end,
                    )
                    .group_by(
                        WeComStatDaily.store_dept_id if rule.dimension == "store"
                        else WeComStatDaily.member_userid
                    )
                )
                if rule.dimension == "store":
                    stmt = stmt.where(WeComStatDaily.store_dept_id.isnot(None))
                    # 契约规则 3「客户拉黑/删除成员 · 单门店」只统计**真实门店**：
                    # store_dept_id=0 是「未匹配到门店」的 HO 哨兵（见
                    # app/routers/oper_log.py 的 STORE_HO_DEPT_ID），HO 不是门店，
                    # 其流失量不并入任一门店，也不单独作为一桶报警。
                    stmt = stmt.where(WeComStatDaily.store_dept_id != 0)
                    if scope is not None:
                        # scope 为门店本地部门 id 集合（JSON 数字列表）
                        stmt = stmt.where(
                            WeComStatDaily.store_dept_id.in_([int(x) for x in scope])
                        )
                else:
                    if scope is not None:
                        stmt = stmt.where(WeComStatDaily.member_userid.in_(scope))
                groups = [(g, int(t or 0)) for g, t in db.execute(stmt).all()]

            for group_key, value in groups:
                group_key = str(group_key) if group_key is not None else ""
                if not group_key:
                    continue
                if not _hit(int(rule.threshold), rule.compare or ">=", value):
                    continue
                exists_id = db.execute(
                    select(WeComAlertRecord.id).where(
                        WeComAlertRecord.alert_rule_id == rule.id,
                        WeComAlertRecord.hit_date == window_end,
                        WeComAlertRecord.dimension_key == group_key,
                    )
                ).scalar_one_or_none()
                if exists_id is not None:
                    # 同规则同周期（hit_date+dimension_key）不重复推送；
                    # V1.05 FR-ALERT-001：已 resolved/ignored 再命中 → 重置 pending（新待办）
                    _reset_rehit(db, exists_id)
                    continue
                db.add(
                    WeComAlertRecord(
                        alert_rule_id=rule.id,
                        rule_name=rule.rule_name,
                        rule_snapshot=json.dumps(
                            rule_snapshot_dict(rule), ensure_ascii=False
                        ),
                        hit_value=value,
                        hit_date=window_end,
                        dimension_key=group_key,
                        period_key=period_key,
                        status=0,
                        creator=OPERATOR,
                        updater=OPERATOR,
                    )
                )
                created += 1
            db.commit()
        except Exception:  # noqa: BLE001  单规则失败不影响其余规则评估
            db.rollback()
            logger.exception("预警规则评估异常 rule_id=%s", rule.id)
    if created:
        logger.info("预警评估完成 stat_date=%s：新生成 %s 条记录", stat_date, created)
    return created
