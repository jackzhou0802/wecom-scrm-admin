# -*- coding: utf-8 -*-
"""事件 worker 独立进程入口（W10 T4，w10_design.md §1.5 长连接形态占位）。

形态说明：
- **回调 URL 形态（默认可用）**：企微公网 → POST /api/v1/wecom/callback/external-contact
  → 验签解密 → 落 wecom_event → 回 success；消费经事件重放/手动触发
  `event_consume` 任务完成，无需本进程。
- **长连接形态（联调确认项）**：官方 Python 长连接 SDK 的包名与 change_external_contact
  事件覆盖确认后（w10_design.md §七.1），将 wecom_client.longconn.LongConnEventReceiver
  接入 SDK 并实现 receive() 循环落表；消费侧零改动。

当前形态：本进程做「落表事件的兜底消费循环」——独立于 api 进程，经 DATABASE_URL /
SCRM_KEK 同环境接入：发现 pending 事件且无 event_consume 任务执行中时，触发一次
event_consume 任务（与 api 进程共用同一份消费器代码与串行纪律；两进程同时运行时
由 DB 行级 commit 串行性 + 消费幂等保证不重复处理）。

用法::

    python run_event_worker.py          # 前台运行
    SCRM_EVENT_POLL_SECONDS=10 python run_event_worker.py
"""
import asyncio
import logging
import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_DIR))

from app.crypto import CryptoConfigError, EnvelopeCipher  # noqa: E402  启动期 KEK 校验
from app.db import init_tables  # noqa: E402
from app.sync.runner import MutexError  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("wecom.event_worker")

# 轮询节奏（env 可调）：有 pending 时 POLL_SECONDS 后再查，空轮次退避到 IDLE 间隔
POLL_SECONDS = float(os.getenv("SCRM_EVENT_POLL_SECONDS", "10"))
POLL_IDLE_SECONDS = float(os.getenv("SCRM_EVENT_POLL_IDLE_SECONDS", "5"))


async def _run_loop() -> None:
    """兜底消费循环：发现 pending 事件 → 触发 event_consume 任务（复用共享消费器）。"""
    from sqlalchemy import func, select

    from app.db import SessionLocal
    from app.models import WeComEvent
    from app.sync.runner import SyncRunner

    runner = SyncRunner()
    while True:
        try:
            with SessionLocal() as db:
                pending = db.execute(
                    select(func.count()).select_from(WeComEvent)
                    .where(WeComEvent.status == "pending")
                ).scalar() or 0
            if pending == 0:
                await asyncio.sleep(POLL_IDLE_SECONDS)
                continue
            if SyncRunner.has_running_task("event_consume"):
                # api 进程/上一轮任务执行中：等其收敛（消费幂等，不重复触发）
                await asyncio.sleep(POLL_SECONDS)
                continue
            try:
                task_id = runner.trigger("event_consume", trigger_type="cron", operator="worker")
                logger.info("worker 轮次触发 event_consume task_id=%s pending=%s", task_id, pending)
            except MutexError as exc:
                # 跨类型互斥（性能审查 P0-2：客户对象整组）：客户类任务运行中不抢写，
                # 事件保持 pending 由下一轮拾取
                logger.warning("event_consume 触发被拒（互斥）：%s", exc)
            await asyncio.sleep(POLL_SECONDS)
        except KeyboardInterrupt:
            logger.info("事件 worker 收到中断，退出")
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("事件 worker 轮次异常（%ss 后重试）：%s", POLL_SECONDS, type(exc).__name__)
            await asyncio.sleep(POLL_SECONDS)


def main() -> None:
    try:
        EnvelopeCipher()  # 启动期 KEK 校验（与 api 进程同口径，缺失即失败）
    except CryptoConfigError as exc:
        logger.error("启动失败：%s", exc)
        sys.exit(1)
    init_tables()
    logger.info("事件 worker 启动（poll=%ss；长连接 SDK 联调确认前为落表事件兜底消费形态）",
                POLL_SECONDS)
    try:
        asyncio.run(_run_loop())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
