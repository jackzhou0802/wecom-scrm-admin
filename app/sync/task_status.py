# -*- coding: utf-8 -*-
"""同步任务收尾状态分档（V1.05 FR-OPS-002，feat/v105-alert-disposition）。

现状与差距：各同步模块收尾时自行写 success/partial/failed，口径不一——多数
「有失败即 partial」，个别「有失败即 failed」（customers/delta 旧路径）。FR-OPS-002
统一分档（阈值 env 可调，TBD-06 默认值经评审采纳）：

- fail == 0                      → success（绿）
- 0 < fail 且低于双阈值           → partial（黄，不触发失败告警）
- fail_ratio ≥ RATIO 或 fail ≥ CNT 或 success ≤ 0 → failed（红，计入失败告警）

- 状态词沿用既有 `partial`，不新造 partial_warn 字符串（wecom_sync_task.status
  既有枚举、任务列表筛选、scheduled-jobs 前端高亮均零改动兼容）。
- 收尾点一律调用本模块 apply_final_status(task)，禁止散落条件式（口径单一事实来源）。
"""
import os
from typing import Tuple

DEFAULT_FAIL_RATIO = 0.10   # fail_ratio ≥ 10% → failed
DEFAULT_FAIL_CNT = 100      # fail ≥ 100 条 → failed（双阈值任一命中即 failed）
DEFAULT_MIN_RATIO_TOTAL = 20  # total < 该值不做 ratio 判定（小总量 ratio 无统计意义）


def partial_fail_thresholds() -> Tuple[float, int, int]:
    """读取阈值 env（SCRM_SYNC_PARTIAL_FAIL_RATIO / _CNT / _MIN_TOTAL），非法值回退默认。"""
    try:
        ratio = float(os.environ.get("SCRM_SYNC_PARTIAL_FAIL_RATIO", "") or DEFAULT_FAIL_RATIO)
    except (TypeError, ValueError):
        ratio = DEFAULT_FAIL_RATIO
    try:
        cnt = int(str(os.environ.get("SCRM_SYNC_PARTIAL_FAIL_CNT", "") or DEFAULT_FAIL_CNT))
    except (TypeError, ValueError):
        cnt = DEFAULT_FAIL_CNT
    try:
        min_total = int(str(os.environ.get("SCRM_SYNC_PARTIAL_FAIL_MIN_TOTAL", "")
                            or DEFAULT_MIN_RATIO_TOTAL))
    except (TypeError, ValueError):
        min_total = DEFAULT_MIN_RATIO_TOTAL
    return max(0.0, min(1.0, ratio)), max(1, cnt), max(0, min_total)


def final_task_status(total: int, success: int, fail: int, *,
                      any_fail_failed: bool = False) -> str:
    """按 total/success/fail 计算收尾状态：success / partial / failed。

    - fail == 0 → success；success ≤ 0（全失败）→ failed
    - any_fail_failed=True → 任何 fail 即 failed（成员操作日志日批口径：
      缺口不自愈、次日不补拉失败日切片，原线上语义，W15 固化）
    - ratio 判定仅当 total ≥ MIN_RATIO_TOTAL（默认 20）：成员/批次粒度任务总量小
      （如 delta 3 成员挂 1 = 33%），ratio 会把可自愈的部分失败误判为 failed
      （W10 D2 失败豁免场景，2026-12-01 QA 回归发现）；小总量只按 cnt 规则
    """
    fail = int(fail or 0)
    if fail <= 0:
        return "success"
    if any_fail_failed or int(success or 0) <= 0:
        return "failed"
    ratio, cnt, min_total = partial_fail_thresholds()
    if int(total or 0) >= min_total and fail / max(int(total or 0), 1) >= ratio:
        return "failed"
    if fail >= cnt:
        return "failed"
    return "partial"


def apply_final_status(task) -> str:
    """按任务行上的 total/success/fail 收尾并写回 task.status，返回状态值。"""
    status = final_task_status(getattr(task, "total", 0),
                               getattr(task, "success", 0),
                               getattr(task, "fail", 0))
    task.status = status
    return status
