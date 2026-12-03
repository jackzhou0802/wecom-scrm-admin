# -*- coding: utf-8 -*-
"""群发回执后台轮询器（PRD M-04，W7）。

形态（与同步任务 runner 的关系）：
- 同步任务（runner.py）：一次性批量拉取，手动/定时触发，跑完即止
- 回执轮询（本模块）：**常驻协程**，跟踪活跃群发任务（created/confirming），
  在成员确认窗口内周期性拉取回执并推进状态机——群发的「成员确认 → 发送」
  发生在企微成员客户端侧，服务端只能轮询感知
- FastAPI lifespan 启动 asyncio.create_task 挂载，独立 SessionLocal 每 tick
  处理 due 任务，任何异常都收敛为日志，绝不阻塞/拖垮事件循环

调度（指数拉长，防频控）：
- interval = BASE（前 FAST_ROUNDS 轮，默认 30s×10 ≈ 创建后 5 分钟内密集轮询）
- 之后 min(MAX, BASE × 2^(n - FAST_ROUNDS))（30s→60s→…→1h 封顶）
- 窗口：创建后 WINDOW_HOURS（默认 24h）内才轮询，超窗即停（成员确认任务
  企微侧 24h 过期，本地状态停留在 confirming，可手动刷新兜底）
- 终态（done/partial/canceled/failed）任务不轮询

测试加速：SCRM_MSG_POLL_BASE_SECONDS / SCRM_MSG_POLL_FAST_ROUNDS /
SCRM_MSG_POLL_MAX_SECONDS / SCRM_MSG_POLL_WINDOW_HOURS / SCRM_MSG_POLL_TICK_SECONDS
（tick = 外层循环节拍，默认取 BASE）
"""
import asyncio
import logging
import os
import time
from datetime import datetime, timedelta
from typing import List, Optional

from sqlalchemy import select

from app.db import SessionLocal
from app.models import WeComMsgTask
from app.sync.msg_receipt import ACTIVE_STATUSES, build_groupmsg_client, refresh_msg_task

logger = logging.getLogger("wecom.sync.msg_poller")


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
POLL_BASE_SECONDS = _env_float("SCRM_MSG_POLL_BASE_SECONDS", 30.0)
POLL_FAST_ROUNDS = _env_int("SCRM_MSG_POLL_FAST_ROUNDS", 10)
POLL_MAX_SECONDS = _env_float("SCRM_MSG_POLL_MAX_SECONDS", 3600.0)
POLL_WINDOW_HOURS = _env_float("SCRM_MSG_POLL_WINDOW_HOURS", 24.0)
POLL_TICK_SECONDS = _env_float("SCRM_MSG_POLL_TICK_SECONDS", POLL_BASE_SECONDS)


def next_interval_seconds(poll_count: int) -> float:
    """第 poll_count+1 轮的轮询间隔（纯函数，便于单测）。

    - 前 FAST_ROUNDS 轮：BASE（密集跟踪成员确认）
    - 之后：min(MAX, BASE × 2^(n - FAST_ROUNDS + 1))（指数拉长：首轮翻倍起步）
    """
    n = max(int(poll_count), 0)
    if n < POLL_FAST_ROUNDS:
        return POLL_BASE_SECONDS
    backoff = POLL_BASE_SECONDS * (2 ** (n - POLL_FAST_ROUNDS + 1))
    return min(POLL_MAX_SECONDS, backoff)


def is_in_window(task: WeComMsgTask, now: Optional[datetime] = None) -> bool:
    """任务是否处于 24h 轮询窗口内（创建时间起算）。"""
    now = now or datetime.now()
    return (now - task.create_time) < timedelta(hours=POLL_WINDOW_HOURS)


def is_due(task: WeComMsgTask, now: Optional[datetime] = None) -> bool:
    """任务本轮是否 due：活跃 + 在窗口内 + 距上次轮询超过应间隔。"""
    if task.status not in ACTIVE_STATUSES or not task.msgid:
        return False
    if not is_in_window(task, now):
        return False
    now = now or datetime.now()
    last = task.last_poll_time
    if last is None:
        return True
    return (now - last).total_seconds() >= next_interval_seconds(task.poll_count or 0)


def _due_tasks() -> List[WeComMsgTask]:
    """拉取当前 due 的任务（独立 Session，调用方负责关闭）。"""
    db = SessionLocal()
    try:
        now = datetime.now()
        candidates = db.execute(
            select(WeComMsgTask).where(
                WeComMsgTask.status.in_(ACTIVE_STATUSES),
                WeComMsgTask.msgid.isnot(None),
                WeComMsgTask.deleted == 0,
            ).limit(200)
        ).scalars().all()
        return [t for t in candidates if is_due(t, now)]
    finally:
        db.close()


async def run_once() -> int:
    """执行一轮轮询（供后台循环与测试显式调用）。返回本轮处理的任务数。"""
    tasks = _due_tasks()
    if not tasks:
        return 0
    processed = 0
    for task in tasks:
        db = SessionLocal()
        try:
            fresh = db.get(WeComMsgTask, task.id)
            if fresh is None or not is_due(fresh):
                continue
            try:
                client = build_groupmsg_client(db)
            except ValueError as exc:
                logger.warning("回执轮询跳过（配置不可用）task_id=%s: %s", fresh.id, exc)
                # 配置缺失不消耗轮次：只更新 last_poll_time 防忙转
                fresh.last_poll_time = datetime.now()
                db.add(fresh)
                db.commit()
                continue
            await refresh_msg_task(db, client, fresh)
            processed += 1
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("回执轮询单任务异常 task_id=%s", task.id)
        finally:
            db.close()
    if processed:
        logger.info("回执轮询完成：本轮处理 %s 个任务", processed)
    return processed


async def poll_loop(stop_event: Optional[asyncio.Event] = None) -> None:
    """常驻轮询循环（FastAPI lifespan 挂载；stop_event 置位即退出）。"""
    logger.info(
        "群发回执轮询器已启动：base=%.1fs fast=%d轮 max=%.1fs window=%.1fh tick=%.1fs",
        POLL_BASE_SECONDS, POLL_FAST_ROUNDS, POLL_MAX_SECONDS, POLL_WINDOW_HOURS,
        POLL_TICK_SECONDS,
    )
    while True:
        if stop_event is not None and stop_event.is_set():
            logger.info("群发回执轮询器收到停止信号，退出")
            return
        try:
            await run_once()
        except Exception:  # noqa: BLE001
            logger.exception("回执轮询循环异常（继续下一轮）")
        # tick 节拍内可被打断（测试加速 tick 时快速响应 stop）
        if stop_event is not None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=POLL_TICK_SECONDS)
                logger.info("群发回执轮询器收到停止信号，退出")
                return
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(POLL_TICK_SECONDS)


class MsgReceiptPoller:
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
        logger.info("回执轮询器协程已挂载")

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
            logger.info("回执轮询器协程已停止")


# 进程级单例（main.py lifespan 挂载）
msg_poller = MsgReceiptPoller()
