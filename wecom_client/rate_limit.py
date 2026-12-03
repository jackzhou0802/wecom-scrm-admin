# -*- coding: utf-8 -*-
"""请求频控（防腐层基础设施）。

规范来源：《同步引擎设计》§4.1 + 性能审查报告 2026-11-26（P0-1/P2-6/P2-9）

并发模型（两层分离）：
- **速率（进程级共享）**：`_IntervalPacer` 最小间隔节奏器——threading.Lock +
  time.monotonic 实现，**不绑定事件循环**，全进程按接口组共享。多任务并发时
  合计 QPS 收敛在 1/min_interval（默认 10 QPS），不再出现「每任务各建限流器
  合计 10N QPS」的假共享（P0-1）。
- **并发度（任务级）**：asyncio.Semaphore 按任务/调用方各自持有，loop 内使用
  （cron 任务每次 asyncio.run 新建 loop，任务级实例天然 loop 安全）。

预约式节奏：reserve() 在 threading.Lock 内只做时间占位（返回需等待秒数），
等待在锁外进行——并发协程按间隔步进错峰出站，吞吐不受持锁 sleep 钳制（P2-6）。

接口形态预留 Redis：阶段二接入 Redis 令牌桶时，替换 Pacer 为分布式实现，
调用方无需改动。
"""
import asyncio
import os
import threading
import time
from typing import Dict, Optional

# 进程级共享节奏的最小间隔（秒）：10 QPS 起步，env 可调。
# 所有任务/路由共享同一 pacer → 合计出站 QPS ≤ 1/interval。
SHARED_API_MIN_INTERVAL = float(os.getenv("SCRM_API_MIN_INTERVAL", "0.1"))

_SHARED_PACER_NAME = "wecom-api"


class _IntervalPacer:
    """进程级最小间隔节奏器（预约式，loop 无关）。

    reserve() 登记一次请求并返回需等待的秒数：并发协程依次得到
    t, t+interval, t+2*interval... 的出站槽位，等待期间不占锁。
    """

    __slots__ = ("_min_interval", "_lock", "_last")

    def __init__(self, min_interval: float) -> None:
        self._min_interval = max(0.0, float(min_interval))
        self._lock = threading.Lock()
        self._last = 0.0

    def reserve(self) -> float:
        """占位一次请求，返回需等待的秒数（0 = 立即出站）。"""
        if self._min_interval <= 0:
            return 0.0
        with self._lock:
            now = time.monotonic()
            base = now if self._last <= 0.0 else max(now, self._last + self._min_interval)
            self._last = base
            return base - now


class RateLimiter:
    """频控器：任务级并发信号量 + （可共享的）最小间隔节奏。

    用法::

        async with RateLimiter(max_concurrency=5, min_interval=0.1):
            await httpx_get(...)

    - min_interval：独立节奏（不传 pacer 时的旧行为，兼容存量调用方）
    - pacer：注入进程级共享节奏器（推荐——多任务合计 QPS 收敛），
      注入后 min_interval 被忽略
    """

    def __init__(self, max_concurrency: int = 5, min_interval: float = 0.1,
                 pacer: Optional[_IntervalPacer] = None) -> None:
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._pacer = pacer if pacer is not None else _IntervalPacer(min_interval)

    async def __aenter__(self) -> "RateLimiter":
        await self._semaphore.acquire()
        wait = self._pacer.reserve()
        if wait > 0:
            await asyncio.sleep(wait)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self._semaphore.release()
        return False  # 不吞异常


# ---------------------------------------------------------------------------
# 进程级共享节奏器注册表（按接口组；阶段二 Redis 化时替换实现）
# ---------------------------------------------------------------------------
_shared_pacers: Dict[str, _IntervalPacer] = {}
_pacers_guard = threading.Lock()


def get_shared_api_pacer(min_interval: Optional[float] = None) -> _IntervalPacer:
    """进程级共享 API 节奏器（wecom-api 组：所有企微业务接口共用）。

    首次调用以 min_interval 固化（默认 SCRM_API_MIN_INTERVAL，0.1s=10 QPS）；
    后续调用忽略不同间隔（同组统一节奏）。
    """
    with _pacers_guard:
        pacer = _shared_pacers.get(_SHARED_PACER_NAME)
        if pacer is None:
            interval = SHARED_API_MIN_INTERVAL if min_interval is None else float(min_interval)
            pacer = _IntervalPacer(interval)
            _shared_pacers[_SHARED_PACER_NAME] = pacer
        return pacer


def get_default_rate_limiter() -> RateLimiter:
    """绑定共享节奏器的默认限流器（单事件循环内使用）。

    ⚠️ asyncio 信号量绑定首次 acquire 的事件循环——本单例仅适合主事件循环
    调用方（routers/msg_poller 直连点）；cron/后台任务请各自构建
    ``RateLimiter(max_concurrency=N, pacer=get_shared_api_pacer())``。
    """
    global default_rate_limiter
    if default_rate_limiter is None:
        default_rate_limiter = RateLimiter(max_concurrency=5, pacer=get_shared_api_pacer())
    return default_rate_limiter


default_rate_limiter: Optional[RateLimiter] = None

# 主事件循环共享限流器惰性单例（routers 直连点注入用）
_shared_rate_limiter: Optional[RateLimiter] = None


def get_shared_rate_limiter() -> RateLimiter:
    """主事件循环调用方（routers / msg_poller）的共享限流器。

    直连 client 的调用点（tags/transfers/contactway/msg_receipt）一律注入，
    消灭零防护出站（P2-9）。跨 loop 安全性同 get_default_rate_limiter 的警告。
    """
    global _shared_rate_limiter
    if _shared_rate_limiter is None:
        _shared_rate_limiter = RateLimiter(max_concurrency=5, pacer=get_shared_api_pacer())
    return _shared_rate_limiter
