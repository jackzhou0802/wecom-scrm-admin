# -*- coding: utf-8 -*-
"""同步任务触发器与后台执行壳。

形态说明（评估报告 R1）：当前与 api 同进程，手动触发经 asyncio.create_task 在
事件循环内后台执行（立即返回 task_id，前端轮询进度）；模块边界按可拆分到
独立 worker 进程设计——runner 只依赖「拿到任务 id 后调 run_contacts_sync」，
未来改为投递队列/独立进程入口时调用方（路由）不变。

凭证链路：从启用中的 wecom_access_config 解密自建应用 secret（仅内存使用），
走 TokenStore 的自建应用 token（scope=app）。
"""
import asyncio
import logging
from datetime import date, datetime
from typing import Optional, Set

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.crypto import DecryptError, EnvelopeCipher, safe_decrypt
from app.data_scope import invalidate_scope_cache
from app.db import SessionLocal
from app.models import WeComAccessConfig, WeComCustomerInitTask, WeComSyncTask
from app.sync.contacts import run_contacts_sync
from app.sync.customer_init import INIT_RATE_CONCURRENCY, run_customer_init
from app.sync.customers import run_customers_sync
from app.sync.groups import run_groups_sync
from app.sync.stats import run_stats_sync, stats_sync_dates
from app.sync.tags import run_tags_sync
from wecom_client.contacts import ContactsClient, WeComApiError, sanitize_errmsg
from wecom_client.corptag import CorpTagClient
from wecom_client.externalcontact import ExternalContactClient
from wecom_client.groupchat import GroupChatClient
from wecom_client.oper_log import OperLogClient
from wecom_client.rate_limit import RateLimiter, get_shared_api_pacer
from wecom_client.statistics import StatisticsClient

logger = logging.getLogger("wecom.sync.runner")


class MutexError(RuntimeError):
    """跨类型互斥/状态冲突（路由层转 409，remark 用 MUTEX 码）。"""

# 通讯录接口频控参数（任务级并发信号量；速率走进程级共享节奏器 get_shared_api_pacer）
CONTACTS_MAX_CONCURRENCY = 5
# member 统计窗口回填并发（单次 30 行，出站速率仍由共享 pacer 收敛 10 QPS）
STAT_BACKFILL_CONCURRENCY_MEMBER = 10

OPERATOR = "admin"

# 支持的任务类型（W1 contact；W4 customer；W5 tags；W6 groups；W8 stats；W10 customer_init；
# T3 customer_delta；T4 event_consume；W11 group_stats 客户群统计（92133）/
# stats_backfill 统计回填总账；N1 oper_log 成员操作日志（100178））
TASK_TYPES = ("contact", "customer", "tags", "groups", "stats",
              "customer_init", "customer_delta", "event_consume",
              "group_stats", "stats_backfill", "oper_log")

TASK_TYPE_LABEL = {
    "contact": "通讯录",
    "customer": "客户",
    "group": "客户群",
    "groups": "客户群",
    "tags": "标签",
    "stats": "行为统计",
    "stat": "统计",
    "customer_init": "客户初始化",
    "customer_delta": "客户增量",
    "event_consume": "事件消费",
    "group_stats": "客户群统计",
    "stats_backfill": "统计回填",
    "oper_log": "操作日志",
}

# 任务类型 → 提示用字段名（实际解密统一走 wecom_creds.decrypt_api_secret：
# 优先自建应用 Secret，回退旧版客户联系 Secret）
TASK_SECRET_FIELD = {
    "contact": "app_secret_enc",
    "customer": "app_secret_enc",
    "groups": "app_secret_enc",
    "tags": "app_secret_enc",
    "stats": "app_secret_enc",
    "customer_init": "app_secret_enc",
    "customer_delta": "app_secret_enc",
    "event_consume": "app_secret_enc",
    "group_stats": "app_secret_enc",
    "stats_backfill": "app_secret_enc",
    "oper_log": "app_secret_enc",
}

# 跨类型互斥组（w10_design.md §1.4：customer_delta 与 customer_init 任一 running 时
# 另一方触发一律 409，DB 为准；T3 delta 接入后同组生效）
MUTEX_GROUP_INIT_DELTA = ("customer_init", "customer_delta")

# 客户对象接口组互斥（性能审查 2026-11-26 P0-2：customer 全量/初始化/增量/事件消费
# 同写 wecom_customer / wecom_customer_follow，整组互斥防覆盖/误删窗口）
MUTEX_GROUP_CUSTOMER = ("customer", "customer_init", "customer_delta", "event_consume")


class SyncRunner:
    """同步任务触发器：创建任务记录 → 后台执行 → 维护运行中集合。"""

    def __init__(self) -> None:
        self._running: Set[int] = set()

    # ------------------------------------------------------------------
    # 触发
    # ------------------------------------------------------------------
    def trigger(
        self,
        task_type: str,
        trigger_type: str = "manual",
        operator: str = "admin",
        stat_date: Optional[date] = None,
    ) -> int:
        """创建任务记录（running）并启动后台执行，立即返回 task_id。

        - operator：触发人（W2 鉴权注入的登录用户；定时/系统触发默认 admin）
        - stat_date：统计任务专属——指定统计日（未指定时 stats 按昨日+回看、
          group_stats 按昨日；历史日期用于补拉窗口，
          覆盖式 upsert 幂等，W8）
        - 事件循环内（手动触发 API）：asyncio.create_task 后台执行
        - 无事件循环（APScheduler 工作线程等）：新起事件循环同步执行完
          （W 包接入定时调度时走此路径，阻塞的是调度线程，不影响 api 进程）
        """
        if task_type not in TASK_TYPES:
            raise ValueError(f"不支持的同步任务类型: {task_type}")
        # 跨类型互斥前置（性能审查 P0-2）：先校验后建任务行——校验失败不产生
        # 卡死的 running 任务行；路由层 409 检查是同口径的提前反馈（双保险）
        self.assert_no_conflict(task_type)
        with SessionLocal() as db:
            task = WeComSyncTask(
                task_type=task_type,
                trigger_type=trigger_type,
                status="running",
                total=0,
                success=0,
                fail=0,
                start_time=datetime.now(),
                creator=operator[:64],
                updater=operator[:64],
            )
            db.add(task)
            db.commit()
            db.refresh(task)
            task_id = task.id
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            bg = loop.create_task(self._execute(task_id, stat_date))
            self._running.add(task_id)
            bg.add_done_callback(lambda _: self._running.discard(task_id))
        else:
            self._running.add(task_id)
            try:
                asyncio.run(self._execute(task_id, stat_date))
            finally:
                self._running.discard(task_id)
        logger.info("同步任务已触发 task_id=%s type=%s trigger=%s", task_id, task_type, trigger_type)
        return task_id

    async def run_and_wait(
        self,
        task_type: str,
        trigger_type: str = "cron",
        operator: str = "system",
    ) -> int:
        """建任务行并在当前协程里跑完。周日标签全量用它把几段按顺序接上。"""
        if task_type not in TASK_TYPES:
            raise ValueError(f"不支持的同步任务类型: {task_type}")
        self.assert_no_conflict(task_type)
        with SessionLocal() as db:
            task = WeComSyncTask(
                task_type=task_type,
                trigger_type=trigger_type,
                status="running",
                total=0,
                success=0,
                fail=0,
                start_time=datetime.now(),
                creator=operator[:64],
                updater=operator[:64],
            )
            db.add(task)
            db.commit()
            db.refresh(task)
            task_id = task.id
        self._running.add(task_id)
        logger.info("同步任务开始执行 task_id=%s type=%s trigger=%s", task_id, task_type, trigger_type)
        await self._execute(task_id)
        return task_id

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------
    def is_running(self, task_id: int) -> bool:
        return task_id in self._running

    @staticmethod
    def has_running_task(task_type: str) -> bool:
        """按任务类型查询是否存在 running 中的任务（防重复触发，DB 为准）。"""
        with SessionLocal() as db:
            count = db.execute(
                select(func.count()).select_from(WeComSyncTask).where(
                    WeComSyncTask.task_type == task_type,
                    WeComSyncTask.status == "running",
                )
            ).scalar()
            return bool(count)

    @staticmethod
    def has_running_any(*task_types: str) -> bool:
        """跨类型互斥泛化：任一给定类型存在 running 任务即 True（w10_design.md §1.4）。"""
        with SessionLocal() as db:
            count = db.execute(
                select(func.count()).select_from(WeComSyncTask).where(
                    WeComSyncTask.task_type.in_(task_types),
                    WeComSyncTask.status == "running",
                )
            ).scalar()
            return bool(count)

    @staticmethod
    def has_running_backfill(object_type: str) -> bool:
        """是否存在指定对象的 stats_backfill running 任务（remark 记录 object=xxx）。

        stats_backfill 的 member/group 两个对象分别与 stats / group_stats 互斥，
        需按 remark 细分（性能审查 2026-11-26 P0-2）。
        """
        with SessionLocal() as db:
            remarks = db.execute(
                select(WeComSyncTask.remark).where(
                    WeComSyncTask.task_type == "stats_backfill",
                    WeComSyncTask.status == "running",
                )
            ).scalars().all()
        needle = f"object={object_type}"
        return any(remark and needle in remark for remark in remarks)

    def assert_no_conflict(self, task_type: str) -> None:
        """跨类型互斥前置校验（性能审查 2026-11-26 P0-2），冲突时抛 MutexError。

        互斥表（同一出站接口 / 同一落库表的任务互相排斥）：
        - stats ↔ stats_backfill(member)      ：同打 92132 + 同 upsert wecom_stat_daily
        - group_stats ↔ stats_backfill(group) ：同打 92133 + 同 upsert wecom_group_stat_daily
        - {customer, customer_init, customer_delta, event_consume} 整组互斥
        """
        if task_type == "stats":
            if self.has_running_backfill("member"):
                raise MutexError("存在执行中的成员统计回填任务（92132），请等待完成后再触发")
        elif task_type == "group_stats":
            if self.has_running_backfill("group"):
                raise MutexError("存在执行中的客户群统计回填任务（92133），请等待完成后再触发")
        elif task_type in MUTEX_GROUP_CUSTOMER:
            if self.has_running_any(*MUTEX_GROUP_CUSTOMER):
                raise MutexError(
                    "存在执行中的客户类同步任务（全量/初始化/增量/事件消费），请等待完成后再触发"
                )

    @staticmethod
    def init_task_id_of(task_id: int) -> int:
        """按总账 task_id 反查初始化主任务 id（触发响应回显用）。"""
        with SessionLocal() as db:
            row = db.execute(
                select(WeComCustomerInitTask.id).where(
                    WeComCustomerInitTask.sync_task_id == task_id)
                .order_by(WeComCustomerInitTask.id.desc()).limit(1)
            ).scalar_one_or_none()
            if row is None:
                raise LookupError(f"总账任务 #{task_id} 无关联初始化主任务")
            return int(row)

    def trigger_customer_init(self, operator: str = "admin") -> int:
        """触发客户初始化：建总账任务 + 主任务行（pending），启动引擎建分片并执行。

        互斥：customer_init / customer_delta / customer / event_consume 任一 running
        → 409（MUTEX，性能审查 P0-2 整组互斥）。
        返回总账 task_id（前端轮询 wecom_sync_task 统一入口）。
        """
        if self.has_running_any(*MUTEX_GROUP_CUSTOMER):
            raise MutexError("存在执行中的客户类同步任务（全量/初始化/增量/事件消费），请等待完成后再触发")
        with SessionLocal() as db:
            task = WeComSyncTask(
                task_type="customer_init",
                trigger_type="manual",
                status="running",
                total=0, success=0, fail=0,
                start_time=datetime.now(),
                creator=operator[:64],
                updater=operator[:64],
            )
            db.add(task)
            db.flush()
            init_task = WeComCustomerInitTask(
                sync_task_id=task.id,
                status="pending",
                creator=operator[:64],
                updater=operator[:64],
            )
            db.add(init_task)
            db.commit()
            task_id, init_task_id = task.id, init_task.id
        return self._launch_init(task_id, init_task_id, operator)

    @staticmethod
    def assert_resumeable(init_task_id: int) -> None:
        """续跑前置校验（路由层用）：任务存在且状态为 failed/paused，否则抛异常。"""
        with SessionLocal() as db:
            init_task = db.get(WeComCustomerInitTask, init_task_id)
            if init_task is None or init_task.deleted == 1:
                raise LookupError(f"初始化任务 #{init_task_id} 不存在")
            if init_task.status not in ("failed", "paused"):
                raise MutexError(
                    f"初始化任务 #{init_task_id} 当前状态 {init_task.status} 不可续跑（仅 failed/paused）"
                )

    def resume_customer_init(self, init_task_id: int, operator: str = "admin") -> int:
        """断点续跑：failed/paused 主任务重新拉起，只重跑非 done 分片（新建总账任务）。

        - 崩溃恢复由引擎内 _recover_stale_running_shards 处理（running 分片 → pending）
        - paused/failed 之外的状态拒绝（409 语义由路由层转）
        """
        with SessionLocal() as db:
            init_task = db.get(WeComCustomerInitTask, init_task_id)
            if init_task is None or init_task.deleted == 1:
                raise LookupError(f"初始化任务 #{init_task_id} 不存在")
            if init_task.status not in ("failed", "paused"):
                raise MutexError(
                    f"初始化任务 #{init_task_id} 当前状态 {init_task.status} 不可续跑（仅 failed/paused）"
                )
            if self.has_running_any(*MUTEX_GROUP_CUSTOMER):
                raise MutexError("存在执行中的客户类同步任务（全量/初始化/增量/事件消费），请等待完成后再触发")
            # 复用主任务行：换绑新总账任务
            task = WeComSyncTask(
                task_type="customer_init",
                trigger_type="manual",
                status="running",
                total=0, success=0, fail=0,
                start_time=datetime.now(),
                remark=f"resume init_task#{init_task_id}",
                creator=operator[:64],
                updater=operator[:64],
            )
            db.add(task)
            db.flush()
            init_task.sync_task_id = task.id
            init_task.updater = operator[:64]
            db.add(init_task)
            db.commit()
            task_id = task.id
        return self._launch_init(task_id, init_task_id, operator, resume=True)

    def _launch_init(self, task_id: int, init_task_id: int, operator: str,
                     resume: bool = False) -> int:
        """启动初始化引擎后台执行（事件循环内 create_task / 无循环时同步执行）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        async def _run() -> None:
            await self._execute_init(task_id, init_task_id, resume)

        if loop is not None:
            bg = loop.create_task(_run())
            self._running.add(task_id)
            bg.add_done_callback(lambda _: self._running.discard(task_id))
        else:
            self._running.add(task_id)
            try:
                asyncio.run(_run())
            finally:
                self._running.discard(task_id)
        logger.info("客户初始化已触发 task_id=%s init_task_id=%s resume=%s operator=%s",
                    task_id, init_task_id, resume, operator)
        return task_id

    # ------------------------------------------------------------------
    # 客户增量同步触发（W10 T3：与初始化双向互斥，进度沿用 wecom_sync_task）
    # ------------------------------------------------------------------
    def trigger_customer_delta(self, operator: str = "admin",
                               trigger_type: str = "manual") -> int:
        """触发客户增量同步：建总账任务（task_type=customer_delta），后台执行。

        互斥（w10_design.md §1.4 + 性能审查 P0-2，DB 为准，任一命中 409）：
        - customer_delta 自身 running（防重复触发）
        - 客户对象整组（customer/customer_init/customer_delta/event_consume）任一 running
        返回总账 task_id（前端轮询 wecom_sync_task 统一入口）。
        """
        if self.has_running_task("customer_delta"):
            raise MutexError("客户增量同步任务正在执行中，请稍后再试")
        if self.has_running_any(*MUTEX_GROUP_CUSTOMER):
            raise MutexError("存在执行中的客户类同步任务（全量/初始化/增量/事件消费），请等待完成后再触发")
        with SessionLocal() as db:
            task = WeComSyncTask(
                task_type="customer_delta",
                trigger_type=trigger_type,
                status="running",
                total=0, success=0, fail=0,
                start_time=datetime.now(),
                creator=operator[:64],
                updater=operator[:64],
            )
            db.add(task)
            db.commit()
            task_id = task.id
        return self._launch_delta(task_id)

    def _launch_delta(self, task_id: int) -> int:
        """启动增量引擎后台执行（事件循环内 create_task / 无循环时同步执行）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            bg = loop.create_task(self._execute(task_id))
            self._running.add(task_id)
            bg.add_done_callback(lambda _: self._running.discard(task_id))
        else:
            self._running.add(task_id)
            try:
                asyncio.run(self._execute(task_id))
            finally:
                self._running.discard(task_id)
        logger.info("客户增量同步已触发 task_id=%s", task_id)
        return task_id

    # ------------------------------------------------------------------
    # W11 统计历史回填触发（group_stat_design §7.1：stats_backfill 总账任务）
    # ------------------------------------------------------------------
    def trigger_stats_backfill(
        self,
        object_type: str = "group",
        days: int = 180,
        end_date: Optional[date] = None,
        operator: str = "admin",
    ) -> int:
        """触发统计历史数据回填：建总账任务（task_type=stats_backfill，remark
        记录 object/days/end_date），后台逐日串行执行现有同步函数。

        - 互斥：同 task_type running 时拒绝（MutexError，路由层转 409）；
          性能审查 P0-2 跨类型互斥——member 回填与 stats 同打 92132/同表、
          group 回填与 group_stats 同打 92133/同表，运行中即拒
        - 幂等：逐日覆盖式 upsert，中断重跑即续（不引入分片断点）
        - ⚠️ member（92132）回填受 T10 粒度验证拍板约束（调用方控制）
        返回总账 task_id（前端轮询 wecom_sync_task 统一入口）。
        """
        if self.has_running_task("stats_backfill"):
            raise MutexError("统计回填任务正在执行中，请等待完成后再触发")
        if object_type == "member":
            if self.has_running_task("stats"):
                raise MutexError("存在执行中的成员统计同步任务（92132），请等待完成后再触发")
        elif object_type == "group":
            if self.has_running_task("group_stats"):
                raise MutexError("存在执行中的客户群统计同步任务（92133），请等待完成后再触发")
        end_label = end_date.isoformat() if end_date else "昨日"
        remark = f"object={object_type} days={days} end_date={end_label}"
        with SessionLocal() as db:
            task = WeComSyncTask(
                task_type="stats_backfill",
                trigger_type="manual",
                status="running",
                total=0, success=0, fail=0,
                start_time=datetime.now(),
                remark=remark[:255],
                creator=operator[:64],
                updater=operator[:64],
            )
            db.add(task)
            db.commit()
            task_id = task.id

        async def _run() -> None:
            await self._execute_backfill(task_id, object_type, int(days), end_date)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            bg = loop.create_task(_run())
            self._running.add(task_id)
            bg.add_done_callback(lambda _: self._running.discard(task_id))
        else:
            self._running.add(task_id)
            try:
                asyncio.run(_run())
            finally:
                self._running.discard(task_id)
        logger.info(
            "统计回填已触发 task_id=%s object=%s days=%s end_date=%s operator=%s",
            task_id, object_type, days, end_label, operator,
        )
        return task_id

    async def _execute_backfill(
        self, task_id: int, object_type: str, days: int, end_date: Optional[date]
    ) -> None:
        """回填后台执行：解析凭证 → 按对象构建客户端 → 逐日循环；异常收敛为任务失败。

        - group（92133）：GroupChatClient（contact scope，同群列表口径）
        - member（92132）：StatisticsClient（W8 口径）
        """
        db = SessionLocal()
        try:
            cfg, secret = self._resolve_credentials(db, "stats_backfill")
            if cfg is None or secret is None:
                self._fail(db, task_id, "CONFIG",
                           "未找到启用中的企微接入配置或未配置自建应用 Secret")
                return
            # 出站速率由共享 pacer 统一收敛（10 QPS）；并发信号量按对象区分：
            # member 窗口化回填单次返回 30 行，并发 ≥10 才能吃满 pacer 配额；
            # group（92133 快照口径）保持低并发
            rate_limiter = RateLimiter(
                max_concurrency=STAT_BACKFILL_CONCURRENCY_MEMBER if object_type == "member"
                else CONTACTS_MAX_CONCURRENCY,
                pacer=get_shared_api_pacer(),
            )
            from app.sync.stats_backfill import run_stats_backfill

            if object_type == "group":
                client = GroupChatClient(
                    cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
                )
            else:
                client = StatisticsClient(
                    cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
                )
            status = await run_stats_backfill(
                db, client, task_id, object_type=object_type, days=days, end_date=end_date
            )
            logger.info("统计回填后台执行完成 task_id=%s object=%s status=%s",
                        task_id, object_type, status)
        except WeComApiError as exc:
            self._fail(db, task_id, str(exc.errcode) if exc.errcode is not None else "WECOM", exc.errmsg)
        except DecryptError as exc:
            self._fail(db, task_id, "DECRYPT", str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("统计回填任务执行异常 task_id=%s", task_id)
            self._fail(db, task_id, "INTERNAL", f"{type(exc).__name__}")
        finally:
            invalidate_scope_cache()
            db.close()
            self._running.discard(task_id)

    # ------------------------------------------------------------------
    # 后台执行
    # ------------------------------------------------------------------
    async def _execute(self, task_id: int, stat_date: Optional[date] = None) -> None:
        """解析凭证 → 构建客户端 → 执行同步；任何异常都收敛为任务失败记录。

        任务类型分发：contact 走自建应用 secret（scope=app）+ ContactsClient；
        customer/groups/tags/stats 走客户联系 secret（scope=contact）。
        stats 分支带 stat_date：未指定时按「昨日 + 回看」口径逐日拉（stats_sync_dates），
        指定历史日期则只补拉该日；预警评估跟随最终统计日（W8）。
        """
        db = SessionLocal()
        task_type: str = "contact"  # try 前初始化（finally 钩子需引用）
        try:
            task = db.get(WeComSyncTask, task_id)
            task_type = task.task_type if task is not None else "contact"
            cfg, secret = self._resolve_credentials(db, task_type)
            if cfg is None or secret is None:
                self._fail(db, task_id, "CONFIG",
                           "未找到启用中的企微接入配置或未配置自建应用 Secret")
                return
            # 任务级并发信号量 + 进程级共享节奏（性能审查 P0-1）：速率全进程收敛
            # 在 1/min_interval（10 QPS），多任务并发合计不再翻倍撞 45009
            rate_limiter = RateLimiter(
                max_concurrency=CONTACTS_MAX_CONCURRENCY,
                pacer=get_shared_api_pacer(),
            )
            if task_type == "customer":
                client = ExternalContactClient(
                    cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
                )
                status = await run_customers_sync(db, client, task_id)
            elif task_type == "tags":
                client = CorpTagClient(
                    cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
                )
                status = await run_tags_sync(db, client, task_id)
            elif task_type == "groups":
                client = GroupChatClient(
                    cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
                )
                status = await run_groups_sync(db, client, task_id)
            elif task_type == "stats":
                client = StatisticsClient(
                    cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
                )
                # 未指定统计日 → 昨日 + 回看前 N 天（stats_sync_dates）。企业微信 92132
                # 只能查到前一天：旧口径默认「今日」，05:00 定时拉到的永远是全 0 行，
                # 昨日数据从不自动入库。逐日串行，仅末日收尾任务状态。
                stat_dates = stats_sync_dates(stat_date)
                lookback_notes = []
                status = "success"
                for idx, day in enumerate(stat_dates):
                    is_last = idx == len(stat_dates) - 1
                    status = await run_stats_sync(
                        db, client, task_id, stat_date=day, finalize=is_last
                    )
                    if not is_last and status != "success":
                        lookback_notes.append(f"{day} {status}")
                stat_date = stat_dates[-1]
                if lookback_notes:
                    row = db.get(WeComSyncTask, task_id)
                    if row is not None:
                        row.remark = sanitize_errmsg(
                            (row.remark or "") + "；回看未完整：" + "，".join(lookback_notes),
                            limit=255,
                        )
                        db.commit()
            elif task_type == "group_stats":
                # W11（92133）：群统计与群列表同属 contact scope，复用 GroupChatClient；
                # stat_date 默认 None → 同步引擎内按 T-1 口径取昨日
                from app.sync.group_stats import run_group_stat_sync

                client = GroupChatClient(
                    cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
                )
                status = await run_group_stat_sync(db, client, task_id, stat_date=stat_date)
            elif task_type == "customer_delta":
                # T3 增量：externalcontact/list 轻量 diff，按既有频控即可
                # （60 万规模 ≈ 数百次 list 调用）
                from app.sync.customer_delta import run_customer_delta

                client = ExternalContactClient(
                    cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
                )
                status = await run_customer_delta(db, client, task_id)
            elif task_type == "event_consume":
                # T4 事件消费：串行消费 wecom_event pending，按既有频控拉详情
                from app.sync.events import run_event_consume

                client = ExternalContactClient(
                    cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
                )
                status = await run_event_consume(db, client, task_id)
            elif task_type == "oper_log":
                # N1 成员操作日志（100178，scope=app 自建应用 token）：
                # stat_date 默认 None → 引擎内按 T-1 口径取昨日；片级并发由引擎
                # Semaphore 收敛（SCRM_OPERLOG_CONCURRENCY），出站速率仍走共享 pacer
                from app.sync.member_oper_log import run_member_oper_log_sync

                client = OperLogClient(
                    cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
                )
                status = await run_member_oper_log_sync(
                    db, client, task_id, target_date=stat_date
                )
            else:
                client = ContactsClient(
                    cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
                )
                status = await run_contacts_sync(db, client, task_id)
            logger.info("后台同步完成 task_id=%s type=%s status=%s", task_id, task_type, status)
        except WeComApiError as exc:
            self._fail(db, task_id, str(exc.errcode) if exc.errcode is not None else "WECOM", exc.errmsg)
        except DecryptError as exc:
            self._fail(db, task_id, "DECRYPT", str(exc))
        except Exception as exc:  # noqa: BLE001
            # 兜底：未知异常也收敛为任务失败（消息只含异常类型，不含敏感内容）
            logger.exception("同步任务执行异常 task_id=%s", task_id)
            self._fail(db, task_id, "INTERNAL", f"{type(exc).__name__}")
        finally:
            # 统计任务落库后自动评估预警（W8：失败/部分数据也评估——
            # 部分数据按当日已有数据判定，宁缺勿漏；评估异常只记日志不反噬任务）
            if task_type == "stats":
                self._evaluate_alerts_safe(stat_date)
            # 组织数据已变更（或尝试变更）→ 失效行级可见域缓存（W3）
            invalidate_scope_cache()
            db.close()
            self._running.discard(task_id)

    # ------------------------------------------------------------------
    # 初始化任务执行（W10 T2：独立低频控 client + customer_init 分发）
    # ------------------------------------------------------------------
    async def _execute_init(self, task_id: int, init_task_id: int, resume: bool = False) -> None:
        """解析凭证 → 初始化专用低频控 client → 执行初始化引擎；异常收敛为任务失败。"""
        db = SessionLocal()
        try:
            cfg, secret = self._resolve_credentials(db, "customer_init")
            if cfg is None or secret is None:
                self._fail(db, task_id, "CONFIG",
                           "未找到启用中的企微接入配置或未配置自建应用 Secret")
                return
            # 初始化单独低并发（w10_design.md §1.3：并发 2~3，env 可调）；
            # 速率走进程级共享节奏（性能审查 P0-1）
            rate_limiter = RateLimiter(
                max_concurrency=INIT_RATE_CONCURRENCY,
                pacer=get_shared_api_pacer(),
            )
            client = ExternalContactClient(
                cfg.id, cfg.corp_id, secret, rate_limiter=rate_limiter
            )
            status = await run_customer_init(db, client, task_id, init_task_id, resume=resume)
            logger.info("初始化后台执行完成 task_id=%s init_task_id=%s status=%s",
                        task_id, init_task_id, status)
        except WeComApiError as exc:
            self._fail(db, task_id, str(exc.errcode) if exc.errcode is not None else "WECOM", exc.errmsg)
            with SessionLocal() as fix_db:
                init_task = fix_db.get(WeComCustomerInitTask, init_task_id)
                if init_task is not None and init_task.status == "running":
                    init_task.status = "failed"
                    init_task.end_time = datetime.now()
                    init_task.remark = f"[WECOM] {sanitize_errmsg(exc.errmsg, limit=180)}"
                    fix_db.add(init_task)
                    fix_db.commit()
        except DecryptError as exc:
            self._fail(db, task_id, "DECRYPT", str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("初始化任务执行异常 task_id=%s", task_id)
            self._fail(db, task_id, "INTERNAL", f"{type(exc).__name__}")
            with SessionLocal() as fix_db:
                init_task = fix_db.get(WeComCustomerInitTask, init_task_id)
                if init_task is not None and init_task.status == "running":
                    init_task.status = "failed"
                    init_task.end_time = datetime.now()
                    init_task.remark = f"[INTERNAL] {type(exc).__name__}"
                    fix_db.add(init_task)
                    fix_db.commit()
        finally:
            invalidate_scope_cache()
            db.close()
            self._running.discard(task_id)

    # ------------------------------------------------------------------
    # 统计落库后的预警评估钩子（独立 Session：外层 db 可能已回滚/关闭）
    # ------------------------------------------------------------------
    @staticmethod
    def _evaluate_alerts_safe(stat_date: Optional[date]) -> None:
        try:
            from app.alerts import evaluate_alerts

            with SessionLocal() as alert_db:
                created = evaluate_alerts(alert_db, stat_date=stat_date)
                if created:
                    logger.info(
                        "统计落库后自动评估预警完成 stat_date=%s 新增记录=%s",
                        stat_date or date.today(), created,
                    )
        except Exception:  # noqa: BLE001
            logger.exception("统计落库后的预警评估异常（不影响同步任务结果）")

    # ------------------------------------------------------------------
    # 凭证解析（解密仅内存使用）
    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_credentials(db: Session, task_type: str = "contact") -> tuple:
        """取启用中的配置并按任务类型解密 Secret（两个独立调用机制）。

        - 读取类任务（contact 通讯录读取 + customer/groups/tags/stats 客户类）：
          统一走自建应用 Secret。依据企微官方《通讯录同步接口调整》（文档 96079，
          2022-08-22 全量生效）：通讯录同步助手不再允许从新增 IP 读取通讯录详情，
          读取必须用自建应用 Secret。
        - contact_write（通讯录写入，预留：增删改部门/成员）：走通讯录同步 Secret。

        返回 (config, secret)；未配置/解密失败返回 (cfg, None) 或 (None, None)。
        """
        from app.wecom_creds import (
            decrypt_api_secret,
            decrypt_directory_secret,
            has_api_secret,
        )

        cfg: Optional[WeComAccessConfig] = db.execute(
            select(WeComAccessConfig)
            .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
            .order_by(WeComAccessConfig.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if cfg is None or not has_api_secret(cfg):
            return cfg, None
        try:
            if task_type == "contact_write":
                return cfg, decrypt_directory_secret(cfg)
            return cfg, decrypt_api_secret(cfg)
        except (DecryptError, ValueError):
            logger.error("API secret 解密失败 config_id=%s task_type=%s（KEK 不匹配？）",
                         getattr(cfg, "id", None), task_type)
            return cfg, None

    # ------------------------------------------------------------------
    # 失败落库
    # ------------------------------------------------------------------
    @staticmethod
    def _fail(db: Session, task_id: int, code: str, msg: Optional[str]) -> None:
        db.rollback()
        task = db.get(WeComSyncTask, task_id)
        if task is None:
            return
        task.status = "failed"
        task.end_time = datetime.now()
        remark = f"[{code}] {sanitize_errmsg(msg, limit=200) or ''}"
        task.remark = remark[:255]
        db.add(task)
        db.commit()
        logger.error("同步任务 #%s 失败：%s", task_id, task.remark)


# 进程级单例（路由与调度挂载点共用；worker 进程拆分后各自持有实例）
sync_runner = SyncRunner()
