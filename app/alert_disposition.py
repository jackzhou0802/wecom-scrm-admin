# -*- coding: utf-8 -*-
"""预警闭环处置服务层（V1.05 FR-ALERT-001，feat/v105-alert-disposition）。

三套预警体系各自已有 status 处理字段且类型不一（W8 int 0/1、操作预警 str、
朋友圈 int 0/1），V1.05 统一扩展为四态语义并在此**收口映射**，路由与前端不感知
各表差异（方案 B：三表扩展列，不建独立处置表，避免双状态源漂移）：

| 统一语义  | wecom_alert_record(int) | wecom_oper_log_alert(str) | wecom_moment_alert(int) |
|-----------|-------------------------|---------------------------|-------------------------|
| pending   | 0                       | "pending"                 | 0                       |
| claimed   | 3                       | "claimed"                 | 3                       |
| resolved  | 1（沿用「已处理」）      | "done"（沿用「已处理」）  | 1（沿用「已处理」）     |
| ignored   | 2                       | "ignored"                 | 2                       |

处置留痕列：
- wecom_alert_record：handle_user / handle_time（既有）/ handle_note（0015 新增）
- wecom_oper_log_alert / wecom_moment_alert：handled_by / handled_at / handle_note（0015 新增）

重复命中重置（PRD §3.4 不允许重开：同键再命中视为新待办）：
- 生成端在「同键已 resolved/ignored 再命中」时调用 reset_pending() 置回 pending
  并清空处置留痕；pending/claimed 保持不动（claimed 是进行中的待办，不算已闭环）。
"""
from datetime import datetime
from typing import Any, Dict

from sqlalchemy.orm import Session

# ---------------------------------------------------------------------------
# 统一动作与状态语义
# ---------------------------------------------------------------------------
ACTION_CLAIM = "claim"            # 认领
ACTION_RESOLVE = "resolve"        # 处理完成
ACTION_IGNORE = "ignore"          # 忽略（原因必填）
ACTION_RESET = "reset_pending"    # 重置待处置（生成端重复命中用，不对外暴露）

UNIFIED_ACTIONS = (ACTION_CLAIM, ACTION_RESOLVE, ACTION_IGNORE)

# 统一状态编码（对外 API / 前端展示用）
U_PENDING = "pending"
U_CLAIMED = "claimed"
U_RESOLVED = "resolved"
U_IGNORED = "ignored"
U_DONE = "done"  # alertcenter 表对 resolved 的既有叫法（对外仍输出 resolved）

SOURCES = ("w8", "alertcenter", "moment")

_SOURCE_LABELS: Dict[str, str] = {
    "w8": "数据预警",
    "alertcenter": "操作预警",
    "moment": "朋友圈预警",
}

_STATUS_LABELS: Dict[str, str] = {
    U_PENDING: "待处置",
    U_CLAIMED: "已认领",
    U_RESOLVED: "已处理",
    U_IGNORED: "已忽略",
}

# 动作 → 落地状态文案（路由响应 message 用）
ACTION_LABELS: Dict[str, str] = _STATUS_LABELS


def source_label(source: str) -> str:
    return _SOURCE_LABELS.get(source, source)


def unified_label(status: str) -> str:
    return _STATUS_LABELS.get(status, status)


def _raw_to_unified(source: str, raw: Any) -> str:
    """各表原始 status → 统一语义。未知值保守归 pending（展示层不吞数据）。"""
    if source == "w8":
        return {0: U_PENDING, 3: U_CLAIMED, 1: U_RESOLVED, 2: U_IGNORED}.get(
            int(raw or 0), U_PENDING
        )
    if source == "alertcenter":
        raw = str(raw or "pending")
        return {
            "pending": U_PENDING, "claimed": U_CLAIMED,
            "done": U_RESOLVED, "ignored": U_IGNORED,
        }.get(raw, U_PENDING)
    if source == "moment":
        return {0: U_PENDING, 3: U_CLAIMED, 1: U_RESOLVED, 2: U_IGNORED}.get(
            int(raw or 0), U_PENDING
        )
    return U_PENDING


def raw_to_unified(source: str, raw: Any) -> str:
    """公开别名（路由/首页聚合用）。"""
    return _raw_to_unified(source, raw)


def unified_to_raw(source: str, unified: str) -> Any:
    """统一语义 → 各表原始 status。"""
    if source == "alertcenter":
        return {
            U_PENDING: "pending", U_CLAIMED: "claimed",
            U_RESOLVED: "done", U_IGNORED: "ignored",
        }[unified]
    return {
        U_PENDING: 0, U_CLAIMED: 3, U_RESOLVED: 1, U_IGNORED: 2,
    }[unified]


def _raw_by_unified(source: str, unified: str) -> Any:
    """别名（语义同 unified_to_raw，服务层内部用）。"""
    return unified_to_raw(source, unified)


# ---------------------------------------------------------------------------
# 处置写入口（唯一收口；路由只调这两个函数）
# ---------------------------------------------------------------------------
def _write_disposition(record: Any, source: str, operator: str, note: str) -> None:
    """按来源写处置留痕列（最后写入者覆盖）。"""
    now = datetime.now()
    if source == "w8":
        record.handle_user = operator
        record.handle_time = now
        record.handle_note = note or None
    else:
        record.handled_by = operator
        record.handled_at = now
        record.handle_note = note or None


def apply_disposition(
    db: Session,
    source: str,
    record: Any,
    action: str,
    note: str = "",
    operator: str = "",
) -> str:
    """对单条预警执行处置动作，返回统一状态字符串。

    - action ∈ claim/resolve/ignore；ignore 必填 note（ValueError，路由转 400）
    - 幂等语义：同记录重复处置按「最后写入者胜」覆盖（PRD §3.8）
    - 不在此 commit（调用方按既有事务边界 commit）
    """
    if source not in SOURCES:
        raise ValueError(f"未知预警来源：{source}")
    if action == ACTION_IGNORE and not (note or "").strip():
        raise ValueError("忽略必须填写原因")
    if action == ACTION_CLAIM:
        unified = U_CLAIMED
    elif action == ACTION_RESOLVE:
        unified = U_RESOLVED
    elif action == ACTION_IGNORE:
        unified = U_IGNORED
    else:
        raise ValueError(f"未知处置动作：{action}")
    record.status = _raw_by_unified(source, unified)
    _write_disposition(record, source, operator, note)
    db.add(record)
    return unified


def reset_pending(record: Any, source: str) -> bool:
    """生成端重复命中重置：已 resolved/ignored 的同键记录置回 pending 并清留痕。

    pending/claimed 不动（返回 False，调用方按「已存在」跳过创建）。
    """
    unified = _raw_to_unified(source, record.status)
    if unified not in (U_RESOLVED, U_IGNORED):
        return False
    record.status = _raw_by_unified(source, U_PENDING)
    if source == "w8":
        record.handle_user = None
        record.handle_time = None
        record.handle_note = None
    else:
        record.handled_by = None
        record.handled_at = None
        record.handle_note = None
    return True


def pending_raw_values(source: str):
    """「未处置」= pending/claimed 的各表原始值集合（列表/聚合筛选用）。"""
    return (
        {0, 3} if source != "alertcenter" else {"pending", "claimed"}
    )
