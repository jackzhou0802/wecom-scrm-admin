# -*- coding: utf-8 -*-
"""APScheduler 定时任务注册点（同步引擎设计 §8.1）。

T3 起正式挂载（app/main.py lifespan，AsyncIOScheduler 运行在事件循环上）::

    from app.sync.scheduler import register_sync_jobs, register_delta_job
    scheduler = AsyncIOScheduler()
    register_sync_jobs(scheduler)     # cron：通讯录 02:00 / 行为统计 05:00（W8）/ 群统计 05:30（W11）
    register_delta_job(scheduler)     # cron：客户增量，10:00 起每 4 小时
    register_weekly_tag_job(scheduler)  # cron：每周日 19:00 标签全量
    scheduler.start()

scheduler 为鸭子类型（实现 add_job/remove_job 即可，便于单测桩注入）；
手动触发 API（POST /api/v1/wecom/sync/*）始终保留。
"""
import logging
import os

logger = logging.getLogger("wecom.sync.scheduler")

# 调度器实例引用（main.py lifespan 挂载时赋值，shutdown 时置 None）；
# 供 GET /sync/scheduled-jobs 读取 next_run_time（进程未挂调度器时为 None）
SCHEDULER = None

# 定时任务清单（同步引擎设计 §8.1；后续 W 包按对象类型逐个接入）
SYNC_JOBS = [
    {
        "id": "sync_contact_full",
        "task_type": "contact",
        "hour": 2,
        "minute": 0,
        "desc": "通讯录全量同步（每日 02:00）",
    },
    # 预留：sync_customer_full 03:30 / sync_group_full 04:00 / sync_tag_full 每小时
    {
        "id": "sync_stat_daily",
        "task_type": "stats",
        "hour": 5,
        "minute": 0,
        "desc": "客户行为日统计拉取（每日 05:00，W8；落库后自动评估预警）",
    },
    {
        "id": "sync_group_stat_daily",
        "task_type": "group_stats",
        "hour": 5,
        "minute": 30,
        "desc": "客户群数据日统计拉取（每日 05:30，W11/92133；T-1 口径取昨日，"
                "错开 05:00 成员统计）",
    },
    {
        "id": "sync_member_oper_log",
        "task_type": "oper_log",
        "hour": 4,
        "minute": 0,
        "desc": "成员操作日志拉取（每日 04:00，N1/100178；T-1 全天，"
                "排在 02:00 通讯录同步之后）",
    },
]

# 客户增量：上海时间 10:00 起每 4 小时。小时序列对 24 取模后是
# 02:00、06:00、10:00、14:00、18:00、22:00。
# 仅当环境变量 SCRM_DELTA_INTERVAL_MINUTES 显式设置时才退回按分钟的 interval
# （压测用来关掉定时增量）；线上不设该变量。
DELTA_JOB_ID = "sync_customer_delta"
TAG_WEEKLY_JOB_ID = "sync_tag_weekly"
TAG_WEEKLY_SCHEDULE_TEXT = "每周日 19:00（下午 6 点之后：企业标签库、客户身上的标签、规则组标签名称）"
DELTA_CRON_HOURS = "2,6,10,14,18,22"
DELTA_CRON_MINUTE = 0
DELTA_SCHEDULE_TEXT = "每 4 小时，10:00 起（02:00、06:00、10:00、14:00、18:00、22:00）"

# 会话存档同步 interval（分钟；chatarchive_backend_tasks.md §2.9，env 可调，默认 5 分钟）
CHATARCHIVE_JOB_ID = "sync_chatarchive"
CHATARCHIVE_INTERVAL_MINUTES = int(os.getenv("SCRM_CHATARCHIVE_INTERVAL_MINUTES", "5"))


def register_sync_jobs(scheduler) -> list:
    """向 APScheduler 注册 cron 同步任务，返回已注册的 job id 列表。

    scheduler 需实现 add_job(func, trigger="cron", hour=, minute=, id=, name=) 接口。
    已存在同 id 的 job 会先移除再注册（幂等，支持热重载）。
    """
    registered = []
    for job in SYNC_JOBS:
        task_type = job["task_type"]

        def _make_job(tt: str):
            def _run_sync() -> None:
                from app.sync.runner import MutexError, sync_runner

                if sync_runner.has_running_task(tt):
                    logger.warning("定时同步跳过：%s 存在运行中任务", tt)
                    return
                try:
                    sync_runner.trigger(tt, trigger_type="cron")
                except MutexError as exc:
                    # 跨类型互斥（性能审查 P0-2：stats↔member 回填、group_stats↔group
                    # 回填同接口同表）：收敛为调度日志 warning，不反噬调度器
                    logger.warning("定时同步跳过：%s 触发被拒（互斥）：%s", tt, exc)
            return _run_sync

        job_id = job["id"]
        try:
            scheduler.remove_job(job_id)
        except Exception:  # noqa: BLE001  首次注册时不存在
            pass
        scheduler.add_job(
            _make_job(task_type),
            trigger="cron",
            hour=job["hour"],
            minute=job["minute"],
            id=job_id,
            name=job["desc"],
            replace_existing=True,
        )
        registered.append(job_id)
        logger.info("已注册定时同步任务 %s（%s）", job_id, job["desc"])
    return registered


def register_moment_alert_job(scheduler, hour: int = None, minute: int = None) -> list:
    """注册朋友圈门店日报+预警每日任务（feat/moment-store-daily）。

    - 默认每日 08:50（env SCRM_MOMENT_ALERT_HOUR/MINUTE 可调；对齐 WorkBuddy
      「朋友圈日报每日刷新」参考任务节奏，避开展讯/群统计的清晨窗口）
    - 执行顺序：①门店日报五阶段拉取（T-1，完整口径）→ ②预警评估 [T-2, T-1]
      （回执 24h 窗口内迟到数据可补评；去重幂等，首评固化）
    - 拉取失败 → 当日跳过评估（无新数据评估无意义，次日回看补评 [T-2, T-1]）
    - 独立 SessionLocal（非 sync_runner 任务，不占用互斥组）
    """
    from app.moment_alerts import (
        MOMENT_ALERT_HOUR,
        MOMENT_ALERT_JOB_ID,
        MOMENT_ALERT_MINUTE,
        evaluate_moment_alerts,
    )
    from app.sync.moment_display import run_moment_display_sync

    h = int(hour) if hour is not None else MOMENT_ALERT_HOUR
    m = int(minute) if minute is not None else MOMENT_ALERT_MINUTE

    async def _run_moment_alert() -> None:
        from app.db import SessionLocal
        from datetime import date, timedelta

        db = SessionLocal()
        try:
            stat_date = date.today() - timedelta(days=1)
            try:
                from app.sync.moment_receipt import build_moment_client
                client = build_moment_client(db)
            except Exception as exc:  # noqa: BLE001  未配置/解密失败 → 只评估不拉取
                logger.warning("朋友圈门店日报拉取跳过（client 构建失败：%s）", exc)
            else:
                result = await run_moment_display_sync(db, client, stat_date=stat_date)
                if result["status"] == "failed":
                    logger.warning(
                        "朋友圈门店日报拉取失败（task_id=%s），跳过当日评估，次日回看补评",
                        result["task_id"],
                    )
                    return
            result = evaluate_moment_alerts(db)
            logger.info(
                "朋友圈预警定时评估完成 dates=%s created=%s",
                result["dates"], result["created"],
            )
            # 日报补拉会写 send_detail/visible_detail → 顺带全量重算任务级送达计数（0014）
            from app.sync.moment_receipt import recalc_all_delivered_counts
            refreshed = recalc_all_delivered_counts(db)
            logger.info("朋友圈送达计数重算完成（日报后）：updated=%s tasks", refreshed)
        finally:
            db.close()

    try:
        scheduler.remove_job(MOMENT_ALERT_JOB_ID)
    except Exception:  # noqa: BLE001  首次注册时不存在
        pass
    scheduler.add_job(
        _run_moment_alert,
        trigger="cron",
        hour=h,
        minute=m,
        id=MOMENT_ALERT_JOB_ID,
        name=f"朋友圈门店日报+预警每日任务（每日 {h:02d}:{m:02d}，拉 T-1 日报→评估 [T-2, T-1]）",
        replace_existing=True,
    )
    logger.info("已注册朋友圈门店日报+预警每日任务 %s（每日 %02d:%02d）", MOMENT_ALERT_JOB_ID, h, m)
    return [MOMENT_ALERT_JOB_ID]


def register_delta_job(scheduler, interval_minutes: int = None) -> list:
    """注册客户增量同步。默认 10:00 起每 4 小时（cron）。

    - 不传 interval_minutes 且未设置 SCRM_DELTA_INTERVAL_MINUTES：cron，
      小时为 02/06/10/14/18/22，分钟为 0。时区用调度器的 Asia/Shanghai。
    - 传入 interval_minutes，或设置了 SCRM_DELTA_INTERVAL_MINUTES：按分钟 interval。
      压测用它把间隔拉到极长，从而关掉定时增量。
    - 互斥：客户对象整组（全量/初始化/增量/事件消费）任一 running
      时跳过本轮（409 语义收敛为调度日志 warning，不反噬调度器）
    """
    raw_env = os.getenv("SCRM_DELTA_INTERVAL_MINUTES")
    if interval_minutes is not None:
        minutes = int(interval_minutes)
    elif raw_env:
        minutes = int(raw_env)
    else:
        minutes = None

    def _run_delta() -> None:
        from app.sync.runner import MUTEX_GROUP_CUSTOMER, MutexError, sync_runner

        if sync_runner.has_running_any("customer_delta", *MUTEX_GROUP_CUSTOMER):
            logger.warning("定时增量跳过：存在运行中的客户类同步任务（全量/初始化/增量/事件消费）")
            return
        try:
            task_id = sync_runner.trigger_customer_delta(
                trigger_type="cron", operator="system"
            )
            logger.info("定时增量同步已触发 task_id=%s", task_id)
        except MutexError as exc:
            logger.warning("定时增量触发被拒（互斥）：%s", exc)

    try:
        scheduler.remove_job(DELTA_JOB_ID)
    except Exception:  # noqa: BLE001  首次注册时不存在
        pass
    if minutes is None:
        scheduler.add_job(
            _run_delta,
            trigger="cron",
            hour=DELTA_CRON_HOURS,
            minute=DELTA_CRON_MINUTE,
            id=DELTA_JOB_ID,
            name="客户增量同步（每 4 小时，10:00 起）",
            replace_existing=True,
            misfire_grace_time=60,
        )
        logger.info("已注册定时增量同步任务 %s（%s）", DELTA_JOB_ID, DELTA_SCHEDULE_TEXT)
    else:
        scheduler.add_job(
            _run_delta,
            trigger="interval",
            minutes=minutes,
            id=DELTA_JOB_ID,
            name=f"客户增量同步（每 {minutes} 分钟）",
            replace_existing=True,
        )
        logger.info("已注册定时增量同步任务 %s（每 %s 分钟，间隔覆盖）", DELTA_JOB_ID, minutes)
    return [DELTA_JOB_ID]


def weekly_tag_refresh_busy() -> bool:
    """周日标签全量是否已在本进程执行。"""
    return _weekly_lock.locked()


async def run_weekly_tag_refresh(trigger_type: str = "cron", operator: str = "system") -> None:
    """每周日标签全量：企业标签库 → 等客户类任务结束 → 客户全量 → 规则组标签名称。

    客户全量会把跟进关系上的 tag_ids 从企业微信拉回来，并重算 wecom_customer_tag。
    规则组标签名称仍只从客户详情来，不调用规则组标签库接口。
    排在周日 19:00，是为了让 18:00 的客户增量先跑完。
    """
    import asyncio

    from app.sync.runner import MUTEX_GROUP_CUSTOMER, MutexError, sync_runner

    if _weekly_lock.locked():
        logger.warning("标签全量跳过：上一轮还在执行")
        return
    async with _weekly_lock:
        if sync_runner.has_running_task("tags"):
            logger.warning("周日企业标签库同步跳过：已有标签库同步在执行")
        else:
            try:
                tags_id = await sync_runner.run_and_wait(
                    "tags", trigger_type=trigger_type, operator=operator,
                )
                logger.info("周日企业标签库同步结束 task_id=%s", tags_id)
            except MutexError as exc:
                logger.warning("周日企业标签库同步被拒：%s", exc)
            except Exception:  # noqa: BLE001
                logger.exception("周日企业标签库同步失败")

        for _ in range(120):
            if not sync_runner.has_running_any(*MUTEX_GROUP_CUSTOMER):
                break
            logger.info("周日客户全量等待：客户类同步还在执行")
            await asyncio.sleep(60)
        else:
            logger.warning("周日客户全量放弃：等待 2 小时后客户类同步仍未结束")
            return

        try:
            cust_id = await sync_runner.run_and_wait(
                "customer", trigger_type=trigger_type, operator=operator,
            )
            logger.info("周日客户全量同步结束 task_id=%s", cust_id)
        except MutexError as exc:
            logger.warning("周日客户全量被拒：%s", exc)
            return
        except Exception:  # noqa: BLE001
            logger.exception("周日客户全量失败")
            return

        await _fill_rule_tag_names()


async def _fill_rule_tag_names() -> None:
    """客户全量已经把 tag_ids 落下。这里把还没有名称的规则组标签补齐。"""
    from app.db import SessionLocal
    from app.sync.rule_tags import refresh_rule_tags_remaining
    from app.sync.runner import CONTACTS_MAX_CONCURRENCY, sync_runner
    from wecom_client.externalcontact import ExternalContactClient
    from wecom_client.rate_limit import RateLimiter, get_shared_api_pacer

    db = SessionLocal()
    try:
        cfg, secret = sync_runner._resolve_credentials(db, "customer")
        if cfg is None or secret is None:
            logger.warning("周日规则组标签补齐跳过：没有客户联系凭证")
            return
        client = ExternalContactClient(
            cfg.id, cfg.corp_id, secret,
            rate_limiter=RateLimiter(
                max_concurrency=CONTACTS_MAX_CONCURRENCY,
                pacer=get_shared_api_pacer(),
            ),
        )
        done = await refresh_rule_tags_remaining(db, client)
        logger.info("周日规则组标签名称补齐完成，详情 %s 次", done)
    except Exception:  # noqa: BLE001
        logger.exception("周日规则组标签补齐失败")
    finally:
        db.close()


def register_weekly_tag_job(scheduler) -> list:
    """注册每周日 19:00 的标签全量。19:00 在当天 18:00 客户增量之后。"""
    try:
        scheduler.remove_job(TAG_WEEKLY_JOB_ID)
    except Exception:  # noqa: BLE001
        pass
    scheduler.add_job(
        run_weekly_tag_refresh,
        trigger="cron",
        day_of_week="sun",
        hour=19,
        minute=0,
        id=TAG_WEEKLY_JOB_ID,
        name="标签全量更新（每周日 19:00）",
        replace_existing=True,
        misfire_grace_time=3 * 3600,
    )
    logger.info("已注册周日标签全量 %s（%s）", TAG_WEEKLY_JOB_ID, TAG_WEEKLY_SCHEDULE_TEXT)
    return [TAG_WEEKLY_JOB_ID]


_weekly_lock = __import__("asyncio").Lock()


def register_chatarchive_job(scheduler, interval_minutes: int = None) -> list:
    """注册会话存档同步 interval 任务（chatarchive_backend_tasks.md §2.9）。

    - interval_minutes：默认注册时读取 SCRM_CHATARCHIVE_INTERVAL_MINUTES（默认 5 分钟，
      env 运行时可调，便于测试注入）
    - 互斥：chatarchive 已有 running 任务时跳过本轮（has_running 以 DB 为准），
      只记 warning 不反噬调度器
    """
    minutes = int(interval_minutes) if interval_minutes is not None \
        else int(os.getenv("SCRM_CHATARCHIVE_INTERVAL_MINUTES", str(CHATARCHIVE_INTERVAL_MINUTES)))

    def _run_chatarchive() -> None:
        from app.sync.chatarchive import chatarchive_runner

        if chatarchive_runner.has_running():
            logger.warning("定时会话存档同步跳过：存在运行中任务")
            return
        task_id = chatarchive_runner.trigger(operator="system", trigger_type="cron")
        logger.info("定时会话存档同步已触发 task_id=%s", task_id)

    try:
        scheduler.remove_job(CHATARCHIVE_JOB_ID)
    except Exception:  # noqa: BLE001  首次注册时不存在
        pass
    scheduler.add_job(
        _run_chatarchive,
        trigger="interval",
        minutes=minutes,
        id=CHATARCHIVE_JOB_ID,
        name=f"会话存档同步（每 {minutes} 分钟）",
        replace_existing=True,
    )
    logger.info("已注册定时会话存档同步任务 %s（每 %s 分钟）", CHATARCHIVE_JOB_ID, minutes)
    return [CHATARCHIVE_JOB_ID]


def register_report_subscription_job(scheduler,
                                     interval_minutes: int = None) -> list:
    """注册报表订阅到期扫描 interval 任务（V1.2-3 FR-REPORT-001）。

    - 每 15 分钟扫描（env SCRM_REPORT_SCAN_MINUTES 可调），命中当日 schedule
      时刻且当日未发的启用订阅 → 发送并回写 last_run_*（幂等不重发）
    - SMTP 未配置时发送结果回写 failed「SMTP 未配置」（不抛异常、不反噬调度器）
    - 独立 SessionLocal（非 sync_runner 任务，不占互斥组）
    """
    from app.report_subscription import (
        REPORT_JOB_ID,
        REPORT_SCAN_INTERVAL_MINUTES,
        run_due_subscriptions,
    )

    minutes = int(interval_minutes) if interval_minutes is not None \
        else REPORT_SCAN_INTERVAL_MINUTES

    def _run_report_scan() -> None:
        from app.db import SessionLocal

        db = SessionLocal()
        try:
            result = run_due_subscriptions(db)
            if result["sent"] or result["failed"]:
                logger.info(
                    "报表订阅扫描完成 sent=%s failed=%s skipped=%s",
                    result["sent"], result["failed"], result["skipped"],
                )
        finally:
            db.close()

    try:
        scheduler.remove_job(REPORT_JOB_ID)
    except Exception:  # noqa: BLE001  首次注册时不存在
        pass
    scheduler.add_job(
        _run_report_scan,
        trigger="interval",
        minutes=minutes,
        id=REPORT_JOB_ID,
        name=f"报表订阅到期扫描（每 {minutes} 分钟，命中当日时刻幂等发送）",
        replace_existing=True,
    )
    logger.info("已注册报表订阅扫描任务 %s（每 %s 分钟）", REPORT_JOB_ID, minutes)
    return [REPORT_JOB_ID]


def register_kpi_snapshot_job(scheduler, hour: int = 6, minute: int = 0) -> list:
    """注册跨表 KPI 时序快照每日固化任务（feat/v1-dashboard-audit）。

    - 默认每日 06:00（排在 05:00 成员统计 / 05:30 群统计之后，确保 T-1 统计已落库）
    - 固化全司 5 项存量 KPI（口径复用 stats.py，见 app/sync/kpi_snapshot.py），
      upsert 幂等；独立 SessionLocal（非 sync_runner 任务，本地聚合不占互斥组）
    """
    from app.sync.kpi_snapshot import SNAPSHOT_JOB_ID, build_kpi_snapshot

    async def _run_kpi_snapshot() -> None:
        from app.db import SessionLocal
        from datetime import date, timedelta

        db = SessionLocal()
        try:
            snapshot_date = date.today() - timedelta(days=1)
            build_kpi_snapshot(db, snapshot_date)
        finally:
            db.close()

    try:
        scheduler.remove_job(SNAPSHOT_JOB_ID)
    except Exception:  # noqa: BLE001  首次注册时不存在
        pass
    scheduler.add_job(
        _run_kpi_snapshot,
        trigger="cron",
        hour=hour,
        minute=minute,
        id=SNAPSHOT_JOB_ID,
        name=f"跨表 KPI 时序快照固化（每日 {hour:02d}:{minute:02d}，固化 T-1 全司 5 项存量 KPI）",
        replace_existing=True,
    )
    logger.info("已注册 KPI 快照固化任务 %s（每日 %02d:%02d）", SNAPSHOT_JOB_ID, hour, minute)
    return [SNAPSHOT_JOB_ID]


# ---------------------------------------------------------------------------
# 定时任务管理页（page-sync「定时任务」区块）元数据：
# id 必须与上方注册的 job id 一致；run_method/run_path = 手动启动对应的既有 POST 接口；
# last_task_source: "sync"=按 task_type 查 wecom_sync_task，"moment"=查朋友圈门店日报台账
# ---------------------------------------------------------------------------
SCHEDULED_JOBS_META = [
    {
        "id": "sync_contact_full",
        "name": "通讯录全量同步",
        "trigger": "cron",
        "schedule": "每日 02:00",
        "task_type": "contact",
        "last_task_source": "sync",
        "run_path": "/contacts",
    },
    {
        "id": "sync_member_oper_log",
        "name": "成员操作日志拉取",
        "trigger": "cron",
        "schedule": "每日 04:00",
        "task_type": "oper_log",
        "last_task_source": "sync",
        "run_path": "/oper-log",
    },
    {
        "id": "sync_stat_daily",
        "name": "客户行为日统计",
        "trigger": "cron",
        "schedule": "每日 05:00",
        "task_type": "stats",
        "last_task_source": "sync",
        "run_path": "/stats",
    },
    {
        "id": "sync_group_stat_daily",
        "name": "客户群数据日统计",
        "trigger": "cron",
        "schedule": "每日 05:30",
        "task_type": "group_stats",
        "last_task_source": "sync",
        "run_path": "/stats-group",
    },
    {
        "id": "moment_alert_daily",
        "name": "朋友圈门店日报+预警",
        "trigger": "cron",
        "schedule": "每日 08:50（拉 T-1 日报→评估 [T-2, T-1]）",
        "task_type": None,
        "last_task_source": "moment",
        "run_path": "moment:/sync-store-daily",
    },
    {
        "id": "sync_customer_delta",
        "name": "客户增量同步",
        "trigger": "cron",
        "schedule": DELTA_SCHEDULE_TEXT,
        "task_type": "customer_delta",
        "last_task_source": "sync",
        "run_path": "/customer-delta",
    },
    {
        "id": TAG_WEEKLY_JOB_ID,
        "name": "标签全量更新",
        "trigger": "cron",
        "schedule": TAG_WEEKLY_SCHEDULE_TEXT,
        "task_type": "customer",
        "last_task_source": "sync",
        "run_path": "/tag-weekly",
    },
    {
        "id": "kpi_snapshot_daily",
        "name": "KPI 时序快照固化",
        "trigger": "cron",
        "schedule": "每日 06:00（固化 T-1 全司 5 项存量 KPI）",
        "task_type": None,
        "last_task_source": "snapshot",
        "run_path": "/kpi-snapshot",
    },
    # 报表订阅停用（用户裁决 2026-12-02「不加定时发送邮件」）：META 行一并隐藏，恢复时连同 main.py 注册行一起取消注释
    # {
    #     "id": "report_subscription",
    #     "name": "报表订阅发送",
    #     "trigger": "interval",
    #     "schedule": "每 15 分钟扫描（命中订阅时刻当日幂等发送）",
    #     "task_type": None,
    #     "last_task_source": None,
    #     "run_path": None,
    # },
]
