# -*- coding: utf-8 -*-
"""失败重试：指数退避（同步引擎设计 §4.2）。

- 退避策略：1s → 2s → 4s（上限 8s），最多重试 3 次；基准值可用环境变量调整（测试加速）
- 可重试错误：rate_limit（45009/45033 频控）、network_error（网络异常）
- 不可重试错误：auth_error（40013/40029/40056 等授权类）、token_expired（已在客户端层重放一次）
  → 直接抛出，由调用方记录失败并继续处理下一个对象
- 批量成员接口降级（call_members_with_degrade）：整批调用失败时二分定位到单成员，
  跳过失败成员、保住同批其余成员——离职成员/脏数据不再拖垮整批（≤100 人）
"""
import asyncio
import logging
import os
from typing import Any, Awaitable, Callable, Dict, List, Sequence, Tuple

from wecom_client.contacts import WeComApiError

logger = logging.getLogger("wecom.sync.retry")

# 重试参数（测试环境可用环境变量加速）
RETRY_MAX: int = int(os.getenv("SCRM_SYNC_RETRY_MAX", "3"))
RETRY_BASE_DELAY: float = float(os.getenv("SCRM_SYNC_RETRY_BASE", "1.0"))
RETRY_MAX_DELAY: float = float(os.getenv("SCRM_SYNC_RETRY_MAX_CAP", "8.0"))

# 批量降级熔断阈值：连续 N 个单成员都以「非成员级」错误失败 → 判定接口整体异常
# （断网/频控耗尽），不再继续二分（否则 100 人批次会放大成上百次无效调用）
DEGRADE_MAX_CONSECUTIVE_SINGLE_FAIL = 3

MEMBER_GONE_MSG = "成员已离职或不在应用可见范围，跳过"


async def call_with_retry(
    fn: Callable[[], Awaitable[Any]],
    *,
    max_retries: int = RETRY_MAX,
    base_delay: float = RETRY_BASE_DELAY,
    max_delay: float = RETRY_MAX_DELAY,
) -> Any:
    """执行异步调用，可重试错误按指数退避重试。

    - fn：无参异步工厂（每次重试重新发起调用，不复用协程对象）
    - 抛出的 WeComApiError 已脱敏，可安全记日志
    """
    attempt = 0
    while True:
        try:
            return await fn()
        except WeComApiError as exc:
            if not exc.retriable or attempt >= max_retries:
                if not exc.retriable:
                    logger.warning("不可重试错误（%s errcode=%s），直接失败", exc.error_type, exc.errcode)
                raise
            delay = min(base_delay * (2 ** attempt), max_delay)
            attempt += 1
            logger.warning(
                "可重试错误（%s errcode=%s），第 %s/%s 次重试，退避 %.2fs",
                exc.error_type, exc.errcode, attempt, max_retries, delay,
            )
            await asyncio.sleep(delay)


async def call_members_with_degrade(
    members: List[str],
    fetch: Callable[[List[str]], Awaitable[Sequence[Any]]],
    *,
    max_consecutive_single_fail: int = DEGRADE_MAX_CONSECUTIVE_SINGLE_FAIL,
) -> Tuple[List[Any], Dict[str, WeComApiError]]:
    """批量成员接口调用的「失败降级」：整批失败 → 二分定位 → 跳过失败成员。

    背景：batch/get_by_user、get_user_behavior_data、groupchat/list(owner_filter)
    都是「一次 ≤100 个成员」的批量接口。批内只要有一个成员让企微报错（离职后
    userid 失效返回 60111、脏数据等），整批 100 人一起失败——其中 99 人是无辜的。

    策略：
    - fetch(members) 正常返回 → 直接用（成功路径零额外调用）
    - fetch 抛 WeComApiError（重试已由 fetch 闭包内的 call_with_retry 做过）：
        * auth_error → 原样上抛（凭证/权限问题，降级无意义，应由任务级失败暴露）
        * 其余 → 二分成两半各自重试；到单成员仍失败 → 记入 failed 并跳过
    - 熔断：连续 N 个单成员都以「非成员级」错误失败 → 判定接口整体异常
      （断网/频控耗尽），上抛最后一个异常，不再放大调用

    Args:
        members: 本批成员 userid 列表（非空）。
        fetch: 入参为成员子集，返回该子集的**完整**聚合结果（游标分页由闭包完成）。

    Returns:
        (results, failed)：results 为各成功子集的结果顺序拼接；
        failed 为 {userid: WeComApiError}（单成员仍失败者，调用方决定记日志口径：
        exc.member_gone 为 True 表示离职/不存在，属良性跳过）。
    """
    state = {"consecutive": 0}

    async def _run(sub: List[str]) -> Tuple[List[Any], Dict[str, WeComApiError]]:
        try:
            res = await fetch(sub)
        except WeComApiError as exc:
            if exc.error_type == "auth_error":
                raise
            if len(sub) == 1:
                if not exc.member_gone:
                    state["consecutive"] += 1
                    if state["consecutive"] >= max_consecutive_single_fail:
                        raise
                return [], {sub[0]: exc}
            mid = len(sub) // 2
            left_res, left_failed = await _run(sub[:mid])
            right_res, right_failed = await _run(sub[mid:])
            return left_res + right_res, {**left_failed, **right_failed}
        state["consecutive"] = 0
        return list(res), {}

    return await _run(list(members))
