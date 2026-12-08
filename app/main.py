# -*- coding: utf-8 -*-
"""FastAPI 应用入口：app 进程形态（阶段一垂直切片）。

- 启动期强制校验 SCRM_KEK（缺失/非法即失败，绝不静默降级为明文）
- 建表（原型期 create_all，后续 Alembic 接管）
- 挂载静态配置页 + 注册配置路由
- W7：lifespan 挂载群发回执后台轮询协程（30s→指数拉长→1h，24h 窗口）
- moment（T04 接线）：朋友圈七端点路由 + 权限点幂等回填 +
  lifespan 挂载朋友圈回执两阶段轮询协程（阶段 A jobid→moment_id / 阶段 B 回执，+ 定时对账）
"""
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app import role_service
from app.crypto import CryptoConfigError, EnvelopeCipher  # noqa: F401  启动期 KEK 校验
from app.db import init_tables
from app.moment_perm_bootstrap import ensure_moment_perms
from app.routers import (
    alert_board,
    alerts,
    audit,
    auth,
    # chatarchive,  # 会话存档功能停用（暂无需求）：路由不挂载；恢复时取消本文件全部注释点
    contactway,
    customers,
    dashboard,
    data_quality,  # V1.05 FR-DQ-001：数据质量监控页（/api/v1/wecom/data-quality/*）
    exports,  # feat/async-export-center：异步导出任务中心（/api/v1/wecom/exports/*）
    groups,
    moments,
    msg_tasks,
    oper_log,  # N1 M2：成员操作日志看板查询接口（/api/v1/wecom/oper-log/*）
    reports,  # V1.2-3 FR-REPORT-001：报表订阅（/api/v1/wecom/reports/*）
    roles,
    stats,
    system_db,
    tags,
    transfers,
    users,
    wecom_callback,
    wecom_config,
    wecom_sync,
)
from app.sync.moment_poller import moment_poller
from app.sync.msg_poller import msg_poller

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
# 安全：httpx/httpcore 以 INFO 级打印完整出站 URL，而 gettoken 的 corpsecret 在查询参数中。
# 降为 WARNING，保证任何出站请求 URL（含 secret）绝不落入服务日志（评估报告 §2.1.4 日志边界）。
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("wecom.main")

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """后台协程/定时调度挂载与停止。

    - W7：群发回执后台轮询协程（独立 SessionLocal，不阻塞事件循环）
    - T3：APScheduler AsyncIOScheduler——cron（通讯录 02:00 / 行为统计 05:00 W8）
      + 客户增量同步（10:00 起每 4 小时）；
      调度任务运行在事件循环上，runner 走 create_task 路径不阻塞调度线程
    """
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from app.db import SessionLocal
    from app.sync import scheduler as _scheduler_mod
    # from app.sync.chatarchive import recover_chatarchive_crashed  # 会话存档停用
    from app.sync.customer_init import recover_crashed_tasks
    from app.sync.scheduler import (
        # register_chatarchive_job,  # 会话存档停用
        register_delta_job,
        register_kpi_snapshot_job,
        register_weekly_tag_job,
        register_moment_alert_job,
        # register_report_subscription_job,  # 报表订阅停用（用户裁决 2026-12-02「不加定时发送邮件」，代码留档可随时恢复）
        register_sync_jobs,
    )

    # T5：启动期崩溃恢复——单进程重启后残留 running 的 init/delta 任务置 failed
    # （否则 resume 路由不可达 + 互斥组永久 409 死锁，kill -9 压测实证缺口）；
    # W11 会话存档 runner 独立，崩溃恢复独立调用（方案 §8.5 用户裁决「独立恢复」）；
    # 会话存档停用（暂无需求），recover_chatarchive_crashed 暂不调用
    try:
        with SessionLocal() as db:
            recover_crashed_tasks(db)
            # recover_chatarchive_crashed(db)  # 会话存档停用
    except Exception:  # noqa: BLE001
        logger.exception("启动期崩溃恢复失败（不阻塞服务启动）")

    # 异步导出中心（feat/async-export-center）：进程重启后残留 running/pending 的
    # 导出任务置 failed（否则前端永远显示「执行中」）；清理任务在调度器就绪后注册
    try:
        from app.exports import engine as _export_engine

        with SessionLocal() as db:
            _export_engine.recover_crashed(db)
    except Exception:  # noqa: BLE001
        logger.exception("导出任务启动期恢复失败（不阻塞服务启动）")

    msg_poller.start()
    moment_poller.start()  # moment（T04 接线）：朋友圈回执两阶段轮询 + 定时对账
    scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
    register_sync_jobs(scheduler)
    register_delta_job(scheduler)
    register_weekly_tag_job(scheduler)  # 每周日 19:00：企业标签库、客户标签、规则组标签名称
    register_moment_alert_job(scheduler)  # feat/moment-alert-dashboard：朋友圈预警每日评估
    register_kpi_snapshot_job(scheduler)  # feat/v1-dashboard-audit：每日固化全司 KPI 时序快照
    # register_report_subscription_job(scheduler)  # 报表订阅停用（用户裁决 2026-12-02「不加定时发送邮件」）
    # register_chatarchive_job(scheduler)  # 会话存档停用：不再注册每 5 分钟拉取任务
    try:
        _export_engine.register_cleanup_job(scheduler)  # 导出文件过期清理（每日 03:30）
        _export_engine.register_stale_reap_job(scheduler)  # 导出任务僵死回收（每 10 分钟）
    except Exception:  # noqa: BLE001
        logger.exception("导出清理任务注册失败（不阻塞服务启动）")
    scheduler.start()
    _scheduler_mod.SCHEDULER = scheduler  # 定时任务管理页读 next_run_time
    logger.info(
        "定时调度已挂载：cron 同步任务 + %s；%s",
        _scheduler_mod.DELTA_SCHEDULE_TEXT,
        _scheduler_mod.TAG_WEEKLY_SCHEDULE_TEXT,
    )
    yield
    scheduler.shutdown(wait=False)
    _scheduler_mod.SCHEDULER = None
    await msg_poller.stop()
    await moment_poller.stop()


def create_app() -> FastAPI:
    # 1) 启动期 KEK 校验（在 app 构建前执行，失败直接终止进程）
    try:
        EnvelopeCipher()
    except CryptoConfigError as exc:
        logger.error("启动失败：%s", exc)
        raise

    app = FastAPI(
        title="企微 SCRM · wecom-admin",
        description="企微接入配置 + 通讯录同步/门店映射（W1）+ 登录鉴权/RBAC（W2）"
                    "+ 行级数据权限/用户管理（W3）+ 客户同步/客户列表详情（W4）"
                    "+ 标签库/打标签/备注（W5）+ 客户群同步/群列表详情（W6）"
                    "+ 批量群发/发送回执（W7）+ 数据统计/预警（W8）"
                    "+ 客户分配转移/获客活码（W9）+ MySQL 迁移/初始化增量（W10）"
                    "+ 会话内容存档（W11）+ 成员操作日志/操作预警"
                    "+ 朋友圈任务/回执/预警 + 工作台/KPI 快照/操作审计"
                    "+ 报表订阅/数据质量监控 + 事件回调接收",
        version="1.4.0",
        lifespan=_lifespan,
    )

    # 2) 建表（幂等）+ 内置角色落库 + W2 初始账号引导（首次启动创建 admin，
    #    密码取 SCRM_ADMIN_PASSWORD，未设置则随机生成打印一次）
    # 角色权限配置（role_perm_design T02）：seeding 必须在 init_tables() 之后、
    # ensure_default_admin() 之前；表不存在只告警不阻断（鉴权回退代码常量）
    init_tables()
    role_service.seed_builtin_roles()
    auth.ensure_default_admin()
    # moment（T04 接线）：朋友圈权限点一次性幂等回填（存量库补 wecom:moment:*；
    # 失败只告警不阻断启动，鉴权回退代码常量兜底）
    ensure_moment_perms()
    # feat/moment-alert-dashboard：存量朋友圈任务门店关联幂等回填（只补无门店行的
    # 任务；行级门店权限/门店列/预警门店归集依赖本表；失败只告警不阻断启动）
    from app.moment_alerts import bootstrap_moment_store_backfill

    bootstrap_moment_store_backfill()

    # 2b) 安全：FastAPI 默认的 RequestValidationError 处理器会把请求体原文回显在
    # errors[].input / ctx 中——含 secret 的非法请求（缺字段/超长/类型错）会把明文
    # 原样返回客户端。此处全局剔除 input/ctx 两键，仅保留 type/loc/msg（供前端提示）。
    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {k: v for k, v in err.items() if k not in ("input", "ctx")}
            for err in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": errors})

    # 3) 路由与静态资源（W2：auth 路由 + 既有业务路由全部经 RBAC 鉴权；
    #    W3：用户管理路由 + 业务读接口 SQL 层注入行级可见域；
    #    W4：客户查询路由（行级过滤 + 敏感字段脱敏）+ 客户同步触发）
    app.include_router(auth.router)
    app.include_router(users.router)
    app.include_router(roles.router)  # 角色权限配置（PRD §3.10；system:role:read/write 仅 admin）
    app.include_router(audit.router)  # V1.0 操作审计（/audit/logs|export，system:audit:read 仅 admin/ops_manager）
    app.include_router(reports.router)  # V1.2-3 FR-REPORT-001：报表订阅 CRUD+测试发送（wecom:report:manage）
    app.include_router(wecom_config.router)
    app.include_router(wecom_sync.router)
    app.include_router(wecom_callback.router)      # W10 T4：回调接收（无登录鉴权，验签+解密）
    app.include_router(wecom_callback.events_router)  # W10 T4：事件查询/重放（admin）
    app.include_router(customers.router)
    app.include_router(exports.router)  # feat/async-export-center：异步导出任务中心
    app.include_router(tags.router)
    app.include_router(groups.router)
    app.include_router(msg_tasks.router)
    app.include_router(moments.router)  # moment（T04 接线）：朋友圈任务七端点（触达运营）
    app.include_router(dashboard.router)  # V1.0 工作台首页（/dashboard/summary，wecom:stat:read）
    app.include_router(data_quality.router)  # V1.05 FR-DQ-001：数据质量监控页（/data-quality/summary，wecom:stat:read）
    app.include_router(stats.router)
    app.include_router(oper_log.router)  # N1 M2：成员操作日志（oper_log_tech §6）
    app.include_router(alerts.rules_router)
    app.include_router(alerts.records_router)
    app.include_router(alert_board.router)  # feat/alert-board-v2：统一预警看板（/api/v1/wecom/alert-board/*）
    app.include_router(transfers.router)
    app.include_router(contactway.router)
    app.include_router(system_db.router)  # W10：数据库连接配置（仅 admin）
    # app.include_router(chatarchive.router)  # W11 会话存档停用（暂无需求）：API 不再暴露
    # 前端 static 已从后端仓库移除（2026-12-02，独立维护于 wecom-admin-ui 仓库；线上 release 目录由 cp -aL 底版继承）：
    # 目录存在才挂载——后端单独 checkout 无 static 时 /static/* 干净 404（StaticFiles 即使 check_dir=False，
    # 请求期目录缺失也会抛 RuntimeError → 500，实测确认）
    if _STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    # W1 轻量管理壳：根路径进入首页（组织权限/系统管理多页）；
    # 旧配置页 /static/config.html 保留可直达（向后兼容）
    @app.get("/", include_in_schema=False)
    def index() -> RedirectResponse:
        """根路径重定向到管理壳首页。"""
        return RedirectResponse(url="/static/index.html")

    # HTML 入口强制 no-store（2026-11-30 线上实证：浏览器缓存旧版 admin.js 后
    # 新增筛选控件发出无参请求，meta http-equiv 对文档缓存不可靠，必须响应头兜底；
    # js/css 仍走版本号 ?v= 缓存，不受影响）
    # 安全响应头（安全加固 2026-12-02）：全站统一附加——
    #   X-Frame-Options: DENY          防点击劫持（admin 后台无 iframe 嵌套场景）
    #   X-Content-Type-Options: nosniff 防 MIME 嗅探
    #   Referrer-Policy: same-origin   内网后台不向外部泄露来源 URL
    #   CSP 过渡版：页面已审计零外链资源（无 CDN），先收外源防第三方脚本注入；
    #   script-src 暂放行 'unsafe-inline'（login/config 内联脚本 + index 58 处
    #   onclick 属性），严格 CSP（nonce/hash + 去内联）列为后续独立改造。
    _SECURITY_HEADERS = {
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
        "Content-Security-Policy": (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'"
        ),
    }

    @app.middleware("http")
    async def _no_store_html(request: Request, call_next):
        response = await call_next(request)
        for _k, _v in _SECURITY_HEADERS.items():
            response.headers.setdefault(_k, _v)
        if request.url.path in ("/static/index.html", "/static/login.html"):
            response.headers["Cache-Control"] = "no-store, must-revalidate"
        return response

    @app.get("/healthz", tags=["健康检查"], summary="存活探针")
    def healthz() -> dict:
        return {"status": "ok"}

    # 4) 同步定时任务挂载点：APScheduler 就绪后调用
    #    app.sync.scheduler.register_sync_jobs(scheduler)（定时同步后续 W 包接入，
    #    本包同步仅支持手动触发 POST /api/v1/wecom/sync/contacts）

    logger.info(
        "wecom-admin 启动完成：配置 API /api/v1/wecom/config，同步 API /api/v1/wecom/sync，管理壳 /static/index.html"
    )
    return app


app = create_app()
