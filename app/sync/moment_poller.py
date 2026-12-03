# -*- coding: utf-8 -*-
"""朋友圈两阶段回执后台轮询器（PRD §3.4 P-03，moment_design §1.4）。

形态（与 msg_poller.py 同构，额外支持 submitting 阶段 A + 定时列表对账）：
- 常驻协程（FastAPI lifespan 挂载），独立 SessionLocal 每 tick 处理 due 任务
- 阶段 A（status=submitting 且有 jobid）：resolve_moment_job 换 moment_id
  （submitting → created / failed）
- 阶段 B（status=created/confirming 且有 moment_id）：refresh_moment_task
  跟回执（created → confirming → done / partial）
- 定时对账：默认每 30 分钟（SCRM_MOMENT_SYNC_INTERVAL_SECONDS）跑一轮
  sync_moment_list（filter_type=0、近 30 天、limit=20 分页）

调度（指数拉长，防频控）：
- interval = BASE（前 FAST_ROUNDS 轮，默认 30s×10 ≈ 创建后 5 分钟内密集轮询）
- 之后 min(MAX, BASE × 2^(n - FAST_ROUNDS))（30s→60s→…→1h 封顶）
- 窗口：创建后 WINDOW_HOURS（默认 24h；与 jobid 24h 有效期一致）内正常轮询；
  超窗后降频到 MAX（1h）——最后一轮由 refresh_moment_task 把仍有未发表的
  任务收敛为 partial，此后不再进入候选（终态不轮询）
- 绝对终态 failed/done/partial 不轮询（done/partial 允许手动刷新再拉一轮）

测试加速：SCRM_MOMENT_POLL_BASE_SECONDS / SCRM_MOMENT_POLL_FAST_ROUNDS /
SCRM_MOMENT_POLL_MAX_SECONDS / SCRM_MOMENT_POLL_WINDOW_HOURS /
SCRM_MOMENT_POLL_TICK_SECONDS / SCRM_MOMENT_SYNC_INTERVAL_SECONDS
"""
import asyncio
import logging
import os
import time
from datetime import datetime, timedelta
from typing import List, Optional

from sqlalchemy import or_, select

from app.db import SessionLocal
from app.models import WeComMomentTask
from app.moment_contracts import (
    MOMENT_STATUS_CONFIRMING,
    MOMENT_STATUS_CREATED,
    MOMENT_STATUS_SUBMITTING,
)
from app.sync.moment_receipt import (
    build_moment_client,
    recalc_all_delivered_counts,
    refresh_moment_task,
    resolve_moment_job,
    sync_moment_list,
)

logger = logging.getLogger("wecom.sync.moment_poller")

# 阶段 A / B 跟踪状态（来自契约单一事实来源；failed/done/partial 不轮询）
STAGE_A_STATUSES = (MOMENT_STATUS_SUBMITTING,)
STAGE_B_STATUSES = (MOMENT_STATUS_CREATED, MOMENT_STATUS_CONFIRMING)
ACTIVE_STATUSES = STAGE_A_STATUSES + STAGE_B_STATUSES


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
        return value if value > 0 else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, "") or default)
        return value if value >= 0 else default
    except ValueError:
        return default


# 轮询参数（默认值 = 生产口径；env 可加速供测试）
POLL_BASE_SECONDS = _env_float("SCRM_MOMENT_POLL_BASE_SECONDS", 30.0)
POLL_FAST_ROUNDS = _env_int("SCRM_MOMENT_POLL_FAST_ROUNDS", 10)
POLL_MAX_SECONDS = _env_float("SCRM_MOMENT_POLL_MAX_SECONDS", 3600.0)
POLL_WINDOW_HOURS = _env_float("SCRM_MOMENT_POLL_WINDOW_HOURS", 24.0)
POLL_TICK_SECONDS = _env_float("SCRM_MOMENT_POLL_TICK_SECONDS", POLL_BASE_SECONDS)
# 列表对账周期（默认 30 分钟；P-01-A4「定时每 30 分钟一次」）
SYNC_INTERVAL_SECONDS = _env_float("SCRM_MOMENT_SYNC_INTERVAL_SECONDS", 1800.0)


def next_interval_seconds(poll_count: int) -> float:
    """第 poll_count+1 轮的轮询间隔（纯函数，便于单测）。

    - 前 FAST_ROUNDS 轮：BASE（密集跟踪企微创建结果与成员确认）
    - 之后：min(MAX, BASE × 2^(n - FAST_ROUNDS + 1))（指数拉长：首轮翻倍起步）
    """
    n = max(int(poll_count), 0)
    if n < POLL_FAST_ROUNDS:
        return POLL_BASE_SECONDS
    backoff = POLL_BASE_SECONDS * (2 ** (n - POLL_FAST_ROUNDS + 1))
    return min(POLL_MAX_SECONDS, backoff)


def is_in_window(task: WeComMomentTask, now: Optional[datetime] = None) -> bool:
    """任务是否处于 24h 轮询窗口内（创建时间起算）。"""
    now = now or datetime.now()
    return (now - task.create_time) < timedelta(hours=POLL_WINDOW_HOURS)


def is_due(task: WeComMomentTask, now: Optional[datetime] = None) -> bool:
    """任务本轮是否 due：活跃（阶段 A 有 jobid / 阶段 B 有 moment_id）+ 间隔到期。

    窗口内按指数拉长间隔；超窗后降频到 MAX（1h）——留给 refresh_moment_task
    把仍有未发表的任务收敛为 partial 的最后一轮，收敛后退出候选集。
    """
    if task.status == MOMENT_STATUS_SUBMITTING:
        if not task.jobid:
            return False
    elif task.status in STAGE_B_STATUSES:
        if not task.moment_id:
            return False
    else:
        return False
    now = now or datetime.now()
    last = task.last_poll_time
    interval = next_interval_seconds(task.poll_count or 0)
    if not is_in_window(task, now):
        interval = max(interval, POLL_MAX_SECONDS)
    if last is None:
        return True
    return (now - last).total_seconds() >= interval


def _due_tasks() -> List[WeComMomentTask]:
    """拉取当前 due 的任务（独立 Session，调用方负责关闭）。"""
    db = SessionLocal()
    try:
        now = datetime.now()
        candidates = db.execute(
            select(WeComMomentTask).where(
                WeComMomentTask.status.in_(ACTIVE_STATUSES),
                WeComMomentTask.deleted == 0,
                or_(
                    WeComMomentTask.jobid.isnot(None),
                    WeComMomentTask.moment_id.isnot(None),
                ),
            ).limit(200)
        ).scalars().all()
        return [t for t in candidates if is_due(t, now)]
    finally:
        db.close()


# 最近一轮对账时间（monotonic；进程级，poll_loop 单协程读写无需锁）
_last_sync_at: float = 0.0


async def run_once() -> int:
    """执行一轮轮询（供后台循环与测试显式调用）。返回本轮处理的任务数。"""
    tasks = _due_tasks()
    processed = 0
    for task in tasks:
        db = SessionLocal()
        try:
            fresh = db.get(WeComMomentTask, task.id)
            if fresh is None or not is_due(fresh):
                continue
            try:
                client = build_moment_client(db)
            except ValueError as exc:
                logger.warning("朋友圈轮询跳过（配置不可用）task_id=%s: %s", fresh.id, exc)
                # 配置缺失不消耗轮次：只更新 last_poll_time 防忙转
                fresh.last_poll_time = datetime.now()
                db.add(fresh)
                db.commit()
                continue
            if fresh.status in STAGE_A_STATUSES:
                await resolve_moment_job(db, client, fresh)
            else:
                await refresh_moment_task(db, client, fresh)
            processed += 1
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("朋友圈轮询单任务异常 task_id=%s", task.id)
        finally:
            db.close()
    if processed:
        logger.info("朋友圈轮询完成：本轮处理 %s 个任务", processed)

    # ---------------- 定时列表对账（默认每 30 分钟一轮） ----------------
    global _last_sync_at
    now = time.monotonic()
    if now - _last_sync_at >= SYNC_INTERVAL_SECONDS:
        _last_sync_at = now
        db = SessionLocal()
        try:
            client = build_moment_client(db)
            # import_missing=True：后台定时同步把企微侧新出现（本地无）的发表
            # 自动导入本地表（status=created，随阶段 B 轮询跟回执收敛）
            await sync_moment_list(db, client, import_missing=True)
            # 任务级送达计数全量重算（0014，~5s 后台低频；总览聚合读冗余列）
            refreshed = recalc_all_delivered_counts(db)
            logger.info("朋友圈送达计数重算完成：updated=%s tasks", refreshed)
        except ValueError as exc:
            logger.warning("朋友圈定时对账跳过（配置不可用）: %s", exc)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("朋友圈定时对账异常（下轮再试）")
        finally:
            db.close()
    return processed


async def poll_loop(stop_event: Optional[asyncio.Event] = None) -> None:
    """常驻轮询循环（FastAPI lifespan 挂载；stop_event 置位即退出）。"""
    global _last_sync_at
    _last_sync_at = 0.0  # 启动后第一轮 tick 即触发一次对账（进页对账由前端另行触发）
    logger.info(
        "朋友圈回执轮询器已启动：base=%.1fs fast=%d轮 max=%.1fs window=%.1fh "
        "tick=%.1fs sync_interval=%.0fs",
        POLL_BASE_SECONDS, POLL_FAST_ROUNDS, POLL_MAX_SECONDS, POLL_WINDOW_HOURS,
        POLL_TICK_SECONDS, SYNC_INTERVAL_SECONDS,
    )
    while True:
        if stop_event is not None and stop_event.is_set():
            logger.info("朋友圈回执轮询器收到停止信号，退出")
            return
        try:
            await run_once()
        except Exception:  # noqa: BLE001
            logger.exception("朋友圈轮询循环异常（继续下一轮）")
        # tick 节拍内可被打断（测试加速 tick 时快速响应 stop）
        if stop_event is not None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=POLL_TICK_SECONDS)
                logger.info("朋友圈回执轮询器收到停止信号，退出")
                return
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(POLL_TICK_SECONDS)


class MomentReceiptPoller:
    """lifespan 管理的轮询器壳：start() 挂协程，stop() 优雅取消。"""

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(poll_loop(self._stop_event))
        logger.info("朋友圈回执轮询器协程已挂载")

    async def stop(self) -> None:
        if self._task is None:
            return
        if self._stop_event is not None:
            self._stop_event.set()
        try:
            await asyncio.wait_for(self._task, timeout=5.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        finally:
            self._task = None
            self._stop_event = None
            logger.info("朋友圈回执轮询器协程已停止")


# 进程级单例（main.py lifespan 挂载；T04 接线）
moment_poller = MomentReceiptPoller()
