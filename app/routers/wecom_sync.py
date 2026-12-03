# -*- coding: utf-8 -*-
"""通讯录同步 + 门店映射 API 路由（前缀 /api/v1/wecom/sync）。

| 接口 | 方法 | 说明 |
|---|---|---|
| /contacts | POST | 触发通讯录全量同步（后台执行，立即返回 task_id） |
| /stats | POST | 触发客户行为日统计同步（W8，支持 stat_date 补拉） |
| /stats-group | POST | 触发客户群数据日统计同步（W11/92133，T-1 口径，支持 stat_date 补拉） |
| /stats-backfill | POST | 触发统计历史数据初始化回填（W11 §7.1，member/group 逐日串行） |
| /tasks | GET | 同步任务分页列表（按 task_type/status/trigger_type 筛选） |
| /tasks/{id} | GET | 任务详情（含进度与统计） |
| /logs | GET | 对象级日志分页（按 task_id/object_type/status 筛选） |
| /departments | GET | 部门树（含门店映射字段） |
| /departments/store-mapping | GET | 门店映射平铺列表 |
| /departments/store-mapping | PUT | 门店映射维护（is_store/store_name 本地维护） |
| /members | GET | 成员分页（关键字/部门/状态筛选，mobile 脱敏） |

安全要求：
- 同步任务 remark / 日志 error_msg 均已在写入前脱敏（无 token/secret 明文）
- 响应不返回任何 secret；422 全局处理器已剔除 input/ctx 回显
- W2：全路由经 require_perm 鉴权（按 PRD §2.2 权限矩阵，见 app/rbac.py）
- W3：行级数据权限——列表/详情在 SQL 查询构造层统一注入可见域条件
  （app/data_scope.py 的 apply_* 构造器，评估报告 §2.2.1：禁止业务路由自行
  拼可见域条件）；前端传入的部门等筛选参数与可见域取交集，越权参数自然空集
"""
import logging
from datetime import datetime
import datetime as _dt
from types import SimpleNamespace
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import schemas
from app.audit import log_access
from app.crypto import EnvelopeCipher
from app.wecom_creds import has_api_secret
from app.data_scope import (
    apply_dept_scope,
    apply_member_scope,
    get_visible_scope,
    visible_task_creators,
)
from app.db import get_db
from app.models import (
    WeComAccessConfig,
    WeComDepartment,
    WeComKpiSnapshot,
    WeComMember,
    WeComMemberDept,
    WeComMomentStoreDailyTask,
    WeComSyncLog,
    WeComSyncTask,
)
from app.rbac import (
    PERM_DEPT_READ,
    PERM_DEPT_WRITE,
    PERM_MEMBER_READ,
    PERM_SYNC_READ,
    PERM_SYNC_TRIGGER,
    LoginUser,
    require_perm,
)
from app.sync.runner import MUTEX_GROUP_CUSTOMER, TASK_TYPE_LABEL, sync_runner

logger = logging.getLogger("wecom.sync")

router = APIRouter(prefix="/api/v1/wecom/sync", tags=["通讯录同步与门店映射"])


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _elapsed_seconds(task: WeComSyncTask) -> Optional[int]:
    """任务耗时：结束时间-开始时间；运行中为当前时间-开始时间。"""
    start = task.start_time
    if start is None:
        return None
    end = task.end_time or datetime.now()
    return max(0, int((end - start).total_seconds()))


def _progress(task: WeComSyncTask) -> Optional[int]:
    """进度百分比：已处理（success+fail）/ total；未开始返回 None。"""
    done = (task.success or 0) + (task.fail or 0)
    total = task.total or 0
    if total <= 0:
        return None
    return min(100, int(done * 100 / total))


def _task_item(task: WeComSyncTask) -> schemas.SyncTaskItem:
    return schemas.SyncTaskItem(
        id=task.id,
        task_type=task.task_type,
        trigger_type=task.trigger_type,
        status=task.status,
        total=task.total or 0,
        success=task.success or 0,
        fail=task.fail or 0,
        start_time=task.start_time,
        end_time=task.end_time,
        elapsed_seconds=_elapsed_seconds(task),
        progress=_progress(task) if task.status == "running" else None,
        remark=task.remark,
        create_time=task.create_time,
    )


def _dept_item(row: WeComDepartment, member_count: int = 0) -> schemas.DepartmentNode:
    return schemas.DepartmentNode(
        id=row.id,
        wecom_dept_id=row.wecom_dept_id,
        name=row.name,
        parent_id=row.parent_id,
        wecom_parent_id=row.wecom_parent_id,
        order_no=row.order_no or 0,
        is_store=row.is_store or 0,
        store_name=row.store_name,
        status=row.status or 0,
        sync_time=row.sync_time,
        member_count=member_count,
    )


# ---------------------------------------------------------------------------
# POST /contacts 触发通讯录全量同步
# ---------------------------------------------------------------------------
@router.post("/contacts", response_model=schemas.SyncTriggerResponse, summary="触发通讯录全量同步（后台执行）")
async def trigger_contacts_sync(
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.SyncTriggerResponse:
    """async 路由：后台执行经 asyncio.create_task 挂到事件循环（同步路由在
    线程池执行，无事件循环可用）。"""
    # 前置校验：需已配置自建应用 secret（通讯录走自建应用 token）
    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if cfg is None:
        raise HTTPException(status_code=400, detail="尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    if not has_api_secret(cfg):
        raise HTTPException(status_code=400, detail="未配置自建应用 Secret，通讯录同步需使用自建应用凭证")
    # KEK 可加载性前置校验（加载失败提前给出明确错误，而非任务在后台失败）
    try:
        EnvelopeCipher()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="加密配置异常（SCRM_KEK），无法执行同步") from exc

    if sync_runner.has_running_task("contact"):
        raise HTTPException(status_code=409, detail="通讯录同步任务正在执行中，请稍后再试")

    task_id = sync_runner.trigger("contact", trigger_type="manual", operator=login.username)
    return schemas.SyncTriggerResponse(
        task_id=task_id,
        task_type="contact",
        status="running",
        message=f"通讯录同步任务 #{task_id} 已开始后台执行，可刷新任务列表查看进度",
    )


# ---------------------------------------------------------------------------
# POST /customers 触发客户全量同步（W4：客户联系 secret，scope=contact）
# ---------------------------------------------------------------------------
@router.post("/customers", response_model=schemas.SyncTriggerResponse, summary="触发客户全量同步（后台执行）")
async def trigger_customers_sync(
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.SyncTriggerResponse:
    """async 路由：后台执行经 asyncio.create_task 挂到事件循环。

    前置校验：需已配置自建应用 Secret（客户 API 走可调用应用授权）。
    """
    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if cfg is None:
        raise HTTPException(status_code=400, detail="尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    if not has_api_secret(cfg):
        raise HTTPException(status_code=400, detail="未配置自建应用 Secret（请将应用加入「客户联系 → 可调用接口的应用」）")
    try:
        EnvelopeCipher()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="加密配置异常（SCRM_KEK），无法执行同步") from exc

    # 性能审查 P0-2：客户对象整组互斥（全量/初始化/增量/事件消费同写客户表）
    if sync_runner.has_running_any(*MUTEX_GROUP_CUSTOMER):
        raise HTTPException(
            status_code=409,
            detail="存在执行中的客户类同步任务（全量/初始化/增量/事件消费），请稍后再试",
        )

    task_id = sync_runner.trigger("customer", trigger_type="manual", operator=login.username)
    return schemas.SyncTriggerResponse(
        task_id=task_id,
        task_type="customer",
        status="running",
        message=f"客户同步任务 #{task_id} 已开始后台执行，可刷新任务列表查看进度",
    )


# ---------------------------------------------------------------------------
# POST /tags 触发企业标签库全量同步（W5：客户联系 secret，scope=contact）
# ---------------------------------------------------------------------------
@router.post("/tags", response_model=schemas.SyncTriggerResponse, summary="触发企业标签库全量同步（后台执行）")
async def trigger_tags_sync(
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.SyncTriggerResponse:
    """async 路由：后台执行经 asyncio.create_task 挂到事件循环。

    前置校验：需已配置客户联系 secret（标签接口走 contact scope token）。
    标签无行级数据语义（全公司共享），同步后无需失效可见域缓存。
    """
    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if cfg is None:
        raise HTTPException(status_code=400, detail="尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    if not has_api_secret(cfg):
        raise HTTPException(status_code=400, detail="未配置自建应用 Secret（请将应用加入「客户联系 → 可调用接口的应用」）")
    try:
        EnvelopeCipher()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="加密配置异常（SCRM_KEK），无法执行同步") from exc

    if sync_runner.has_running_task("tags"):
        raise HTTPException(status_code=409, detail="标签库同步任务正在执行中，请稍后再试")

    task_id = sync_runner.trigger("tags", trigger_type="manual", operator=login.username)
    return schemas.SyncTriggerResponse(
        task_id=task_id,
        task_type="tags",
        status="running",
        message=f"标签库同步任务 #{task_id} 已开始后台执行，可刷新任务列表查看进度",
    )


# ---------------------------------------------------------------------------
# POST /tag-weekly 每周标签全量（企业标签库 + 客户身上的标签 + 规则组标签名称）
# ---------------------------------------------------------------------------
@router.post("/tag-weekly", response_model=schemas.SyncTriggerResponse, summary="触发每周标签全量（后台执行）")
async def trigger_tag_weekly(
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
) -> schemas.SyncTriggerResponse:
    """先同步企业标签库，再等客户类任务结束，然后做客户全量，最后补规则组标签名称。"""
    import asyncio

    from app.sync.scheduler import run_weekly_tag_refresh, weekly_tag_refresh_busy

    if weekly_tag_refresh_busy():
        raise HTTPException(status_code=409, detail="标签全量更新正在执行，请稍后再试")
    asyncio.get_running_loop().create_task(
        run_weekly_tag_refresh(trigger_type="manual", operator=login.username)
    )
    return schemas.SyncTriggerResponse(
        task_id=0,
        task_type="tags",
        status="running",
        message="标签全量已开始：先更新企业标签库，再全量更新客户身上的标签，最后补齐规则组标签名称。进度见下方同步任务列表",
    )


# ---------------------------------------------------------------------------
# POST /groups 触发客户群全量同步（W6：客户联系 secret，scope=contact）
# ---------------------------------------------------------------------------
@router.post("/groups", response_model=schemas.SyncTriggerResponse, summary="触发客户群全量同步（后台执行）")
async def trigger_groups_sync(
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.SyncTriggerResponse:
    """async 路由：后台执行经 asyncio.create_task 挂到事件循环。

    前置校验：需已配置客户联系 secret（客户群接口走 contact scope token）。
    同步引擎按 ≤100 群主分批调 groupchat/list（81017 规避），
    群数据按群主归属行级可见（同步完成后失效可见域缓存）。
    """
    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if cfg is None:
        raise HTTPException(status_code=400, detail="尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    if not has_api_secret(cfg):
        raise HTTPException(status_code=400, detail="未配置自建应用 Secret（请将应用加入「客户联系 → 可调用接口的应用」）")
    try:
        EnvelopeCipher()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="加密配置异常（SCRM_KEK），无法执行同步") from exc

    if sync_runner.has_running_task("groups"):
        raise HTTPException(status_code=409, detail="客户群同步任务正在执行中，请稍后再试")

    task_id = sync_runner.trigger("groups", trigger_type="manual", operator=login.username)
    return schemas.SyncTriggerResponse(
        task_id=task_id,
        task_type="groups",
        status="running",
        message=f"客户群同步任务 #{task_id} 已开始后台执行，可刷新任务列表查看进度",
    )


# ---------------------------------------------------------------------------
# POST /stats 触发客户行为日统计同步（W8：客户联系 secret，scope=contact）
# ---------------------------------------------------------------------------
@router.post("/stats", response_model=schemas.SyncTriggerResponse, summary="触发客户行为日统计同步（后台执行）")
async def trigger_stats_sync(
    stat_date: Optional[_dt.date] = Query(
        default=None, description="统计日（不传=昨日并回看前一日——企业微信当日数据次日才出；传历史日期=只补拉该日，幂等覆盖）"
    ),
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.SyncTriggerResponse:
    """async 路由：后台执行经 asyncio.create_task 挂到事件循环。

    前置校验：需已配置客户联系 secret（get_user_behavior_data 走 contact scope token）。
    落库完成后 finally 钩子自动执行一轮预警评估（失败/部分数据也评估）；
    stat_date 不传 = 昨日 + 回看前一日（企业微信 92132 只能查到前一天的数据，
    当日数据次日才出）；传历史日期只补拉该日（覆盖式 upsert 幂等）。
    """
    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if cfg is None:
        raise HTTPException(status_code=400, detail="尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    if not has_api_secret(cfg):
        raise HTTPException(status_code=400, detail="未配置自建应用 Secret（请将应用加入「客户联系 → 可调用接口的应用」）")
    try:
        EnvelopeCipher()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="加密配置异常（SCRM_KEK），无法执行同步") from exc

    if sync_runner.has_running_task("stats") or sync_runner.has_running_backfill("member"):
        # 性能审查 P0-2：stats 与 member 回填同打 92132 + 同 upsert wecom_stat_daily
        raise HTTPException(status_code=409, detail="统计同步任务正在执行中（含成员统计回填），请稍后再试")

    task_id = sync_runner.trigger(
        "stats", trigger_type="manual", operator=login.username, stat_date=stat_date
    )
    scope_label = stat_date.strftime("%Y-%m-%d") if stat_date else "昨日（并回看前一日）"
    return schemas.SyncTriggerResponse(
        task_id=task_id,
        task_type="stats",
        status="running",
        message=f"统计同步任务 #{task_id} 已开始后台执行（统计日：{scope_label}），完成后将自动执行预警评估",
    )


# ---------------------------------------------------------------------------
# POST /stats-group 触发客户群数据日统计同步（W11：92133，客户联系 secret）
# ---------------------------------------------------------------------------
@router.post("/stats-group", response_model=schemas.SyncTriggerResponse, summary="触发客户群数据日统计同步（后台执行，92133）")
async def trigger_group_stats_sync(
    stat_date: Optional[_dt.date] = Query(
        default=None,
        description="统计日（默认昨日——T-1 口径，92133 拉不到当日数据；传更早历史日期=补拉，幂等覆盖）",
    ),
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.SyncTriggerResponse:
    """async 路由：后台执行经 asyncio.create_task 挂到事件循环。

    前置校验：需已配置自建应用 Secret（groupchat/statistic 走 contact scope token）。
    群主白名单按 ≤100 分批（81017 规避）；成功批次 0 行属正常现象
    （企微仅返回有数据的群主）；收尾按批次成败判定（partial 可重跑补齐）。
    """
    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if cfg is None:
        raise HTTPException(status_code=400, detail="尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    if not has_api_secret(cfg):
        raise HTTPException(status_code=400, detail="未配置自建应用 Secret（请将应用加入「客户联系 → 可调用接口的应用」）")
    try:
        EnvelopeCipher()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="加密配置异常（SCRM_KEK），无法执行同步") from exc

    if sync_runner.has_running_task("group_stats") or sync_runner.has_running_backfill("group"):
        # 性能审查 P0-2：group_stats 与 group 回填同打 92133 + 同 upsert wecom_group_stat_daily
        raise HTTPException(status_code=409, detail="客户群统计同步任务正在执行中（含群统计回填），请稍后再试")

    task_id = sync_runner.trigger(
        "group_stats", trigger_type="manual", operator=login.username, stat_date=stat_date
    )
    scope_label = stat_date.strftime("%Y-%m-%d") if stat_date else "昨日（T-1）"
    return schemas.SyncTriggerResponse(
        task_id=task_id,
        task_type="group_stats",
        status="running",
        message=f"客户群统计同步任务 #{task_id} 已开始后台执行（统计日：{scope_label}；成功批次 0 行属正常现象）",
    )


# ---------------------------------------------------------------------------
# POST /oper-log 触发成员操作日志同步（N1/100178：自建应用 secret，scope=app）
# ---------------------------------------------------------------------------
@router.post("/oper-log", response_model=schemas.SyncTriggerResponse, summary="触发成员操作日志同步（后台执行，100178）")
async def trigger_member_oper_log_sync(
    stat_date: Optional[_dt.date] = Query(
        default=None,
        description="补拉日期（默认昨日——T-1 口径，04:00 cron 在 02:00 通讯录同步之后；"
                    "传历史日期=手动补拉该日，detail_hash 幂等覆盖，回溯 ≤180 天）",
    ),
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.SyncTriggerResponse:
    """async 路由：后台执行经 asyncio.create_task 挂到事件循环。

    前置校验：需已配置自建应用 Secret（member_oper_log 走 scope=app token）。
    企微管理后台须已把应用加入「获取成员操作记录」可调用列表 + 可见范围全员，
    未配置时任务 fail 落台账（错误码可见，不算静默失败）。
    """
    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if cfg is None:
        raise HTTPException(status_code=400, detail="尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    if not has_api_secret(cfg):
        raise HTTPException(status_code=400, detail="未配置自建应用 Secret（请将应用加入「获取成员操作记录」可调用列表）")
    try:
        EnvelopeCipher()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="加密配置异常（SCRM_KEK），无法执行同步") from exc

    if sync_runner.has_running_task("oper_log"):
        raise HTTPException(status_code=409, detail="成员操作日志同步任务正在执行中，请稍后再试")

    task_id = sync_runner.trigger(
        "oper_log", trigger_type="manual", operator=login.username, stat_date=stat_date
    )
    scope_label = stat_date.strftime("%Y-%m-%d") if stat_date else "昨日"
    return schemas.SyncTriggerResponse(
        task_id=task_id,
        task_type="oper_log",
        status="running",
        message=f"成员操作日志同步任务 #{task_id} 已开始后台执行（补拉日期：{scope_label}）",
    )


# ---------------------------------------------------------------------------
# POST /stats-backfill 统计历史数据初始化回填（W11 §7.1：member/group 总账）
# ---------------------------------------------------------------------------
@router.post(
    "/stats-backfill",
    response_model=schemas.SyncTriggerResponse,
    summary="触发统计历史数据初始化回填（逐日串行，覆盖式幂等，后台执行）",
)
async def trigger_stats_backfill(
    body: schemas.StatsBackfillRequest,
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.SyncTriggerResponse:
    """async 路由：后台执行经 asyncio.create_task 挂到事件循环。

    - 建一条 task_type=stats_backfill 总账任务（remark 记录 object/days/end_date），
      内部逐日串行调用现有同步函数（run_stats_sync / run_group_stat_sync，传
      stat_date）；不引入分片断点——中断重跑幂等覆盖即续
    - 单日失败记对象日志（object_key=该日）继续；收尾按失败日数判
      success/partial/failed；进度按日累计（前端任务页可见）
    - 重复触发防护：同 task_type running 时 409（复用 has_running_task）
    - ⚠️ member（92132）回填受 T10 粒度验证拍板约束（group 无阻塞可先行）
    """
    from app.sync.runner import MutexError

    # 互斥前置（先于配置校验给出准确语义，同 customer-delta 口径）
    if sync_runner.has_running_task("stats_backfill"):
        raise HTTPException(status_code=409, detail="统计回填任务正在执行中，请等待完成后再触发")
    # 性能审查 P0-2 跨类型互斥：member 回填与 stats 同接口同表、group 回填与 group_stats
    if body.object == "member" and sync_runner.has_running_task("stats"):
        raise HTTPException(status_code=409, detail="存在执行中的成员统计同步任务（92132），请等待完成后再触发")
    if body.object == "group" and sync_runner.has_running_task("group_stats"):
        raise HTTPException(status_code=409, detail="存在执行中的客户群统计同步任务（92133），请等待完成后再触发")
    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if cfg is None:
        raise HTTPException(status_code=400, detail="尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    if not has_api_secret(cfg):
        raise HTTPException(status_code=400, detail="未配置自建应用 Secret（请将应用加入「客户联系 → 可调用接口的应用」）")
    try:
        EnvelopeCipher()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="加密配置异常（SCRM_KEK），无法执行同步") from exc

    try:
        task_id = sync_runner.trigger_stats_backfill(
            object_type=body.object,
            days=body.days,
            end_date=body.end_date,
            operator=login.username,
        )
    except MutexError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    end_label = body.end_date.isoformat() if body.end_date else "昨日"
    return schemas.SyncTriggerResponse(
        task_id=task_id,
        task_type="stats_backfill",
        status="running",
        message=(
            f"统计回填任务 #{task_id} 已开始后台执行（对象：{body.object}，"
            f"{body.days} 天，截止 {end_label}；逐日串行幂等覆盖，中断重跑即续）"
        ),
    )


# ---------------------------------------------------------------------------
# GET /scheduled-jobs 定时任务列表（page-sync「定时任务」区块）
# 静态注册清单（scheduler.SCHEDULED_JOBS_META）+ DB 最近一次运行状态；
# 手动启动复用既有 POST 触发接口（前端按 run_path 调用，需 wecom:sync:trigger）
# ---------------------------------------------------------------------------
@router.get("/scheduled-jobs", response_model=schemas.SyncJobListResponse, summary="定时任务列表（含下次运行/最近运行状态）")
def list_scheduled_jobs(
    login: LoginUser = Depends(require_perm(PERM_SYNC_READ)),
    db: Session = Depends(get_db),
) -> schemas.SyncJobListResponse:
    from app.sync.scheduler import SCHEDULER, SCHEDULED_JOBS_META

    items: List[schemas.SyncJobItem] = []
    for meta in SCHEDULED_JOBS_META:
        # 下次运行时间（调度器未挂载（重启窗口期）或 job 不存在时为 None）
        next_run = None
        if SCHEDULER is not None:
            try:
                job = SCHEDULER.get_job(meta["id"])
                if job is not None and job.next_run_time is not None:
                    next_run = job.next_run_time
            except Exception:  # noqa: BLE001  调度器已 shutdown 等异常收敛为 None
                next_run = None

        # 最近一次运行（sync 任务按 task_type 查 wecom_sync_task；
        # 朋友圈日报查独立台账 wecom_moment_store_daily_task）
        last = None
        if meta["last_task_source"] == "moment":
            last = db.execute(
                select(WeComMomentStoreDailyTask)
                .order_by(WeComMomentStoreDailyTask.id.desc())
                .limit(1)
            ).scalar_one_or_none()
        elif meta["last_task_source"] == "snapshot":
            # 快照无独立台账，以 wecom_kpi_snapshot 最新 stat_date 的固化记录推断最近状态
            # （status 归一 success；total/success=最新统计日全司固化行数；时间取 create_time）
            latest = db.execute(
                select(WeComKpiSnapshot.stat_date, WeComKpiSnapshot.create_time)
                .where(WeComKpiSnapshot.store_dept_id == 0)
                .order_by(WeComKpiSnapshot.stat_date.desc(), WeComKpiSnapshot.create_time.desc())
                .limit(1)
            ).first()
            if latest is not None:
                stat_date, create_time = latest
                rows = db.execute(
                    select(func.count()).select_from(WeComKpiSnapshot).where(
                        WeComKpiSnapshot.stat_date == stat_date,
                        WeComKpiSnapshot.store_dept_id == 0,
                    )
                ).scalar() or 0
                last = SimpleNamespace(
                    id=None, status="success",
                    start_time=create_time, end_time=create_time,
                    total=rows, success=rows, fail=0,
                )
        else:
            last = db.execute(
                select(WeComSyncTask)
                .where(WeComSyncTask.task_type == meta["task_type"])
                .order_by(WeComSyncTask.id.desc())
                .limit(1)
            ).scalar_one_or_none()

        items.append(
            schemas.SyncJobItem(
                id=meta["id"],
                name=meta["name"],
                trigger=meta["trigger"],
                schedule=meta["schedule"],
                run_path=meta["run_path"],
                next_run_time=next_run,
                last_task_id=last.id if last else None,
                last_status=last.status if last else None,
                last_start_time=last.start_time if last else None,
                last_end_time=getattr(last, "end_time", None) if last else None,
                last_total=last.total if last else 0,
                last_success=last.success if last else 0,
                last_fail=last.fail if last else 0,
                running=bool(last and last.status == "running"),
            )
        )
    return schemas.SyncJobListResponse(items=items, scheduler_alive=SCHEDULER is not None)


# ---------------------------------------------------------------------------
# POST /kpi-snapshot 手动固化 KPI 时序快照（feat/v1-dashboard-audit）
# ---------------------------------------------------------------------------
@router.post("/kpi-snapshot", response_model=schemas.KpiSnapshotResponse, summary="手动固化 KPI 时序快照（全司 5 项存量 KPI）")
def trigger_kpi_snapshot(
    stat_date: Optional[_dt.date] = Query(
        default=None, description="统计日（不传=昨日 T-1；传历史日=补固化该日，幂等覆盖）"
    ),
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.KpiSnapshotResponse:
    """同步路由（纯本库聚合、几秒内完成，无需后台）：复用 stats.py 口径固化全司 KPI。

    - 幂等：同日重复固化 upsert 覆盖不新增
    - 不校验企微接入配置（不调企微接口，仅本地聚合）
    """
    from app.sync.kpi_snapshot import build_kpi_snapshot

    target = stat_date if stat_date else (_dt.date.today() - _dt.timedelta(days=1))
    result = build_kpi_snapshot(db, target, operator=login.username)
    covered = len(result["metrics"]) - result["inserted"]
    return schemas.KpiSnapshotResponse(
        stat_date=result["stat_date"],
        inserted=result["inserted"],
        metrics=result["metrics"],
        message=f"KPI 快照已固化（统计日 {result['stat_date']}，新建 {result['inserted']} 行，覆盖 {covered} 行）",
    )


# ---------------------------------------------------------------------------
# GET /tasks 同步任务分页列表
# ---------------------------------------------------------------------------
@router.get("/tasks", response_model=schemas.SyncTaskListResponse, summary="同步任务分页列表")
def list_tasks(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    task_type: Optional[str] = Query(
        default=None,
        description="任务类型: contact/customer/group(s)/tag(s)/stat(s)/group_stats/stats_backfill"
                    "/customer_init/customer_delta/event_consume",
    ),
    status: Optional[str] = Query(default=None, description="状态: running/success/partial/failed"),
    trigger_type: Optional[str] = Query(default=None, description="触发方式: manual/cron/event"),
    login: LoginUser = Depends(require_perm(PERM_SYNC_READ)),
    db: Session = Depends(get_db),
) -> schemas.SyncTaskListResponse:
    stmt = select(WeComSyncTask)
    if task_type:
        stmt = stmt.where(WeComSyncTask.task_type == task_type)
    if status:
        stmt = stmt.where(WeComSyncTask.status == status)
    if trigger_type:
        stmt = stmt.where(WeComSyncTask.trigger_type == trigger_type)
    # W3 行级数据权限：creator ∈ 可见成员（本人 + 可见域内绑定账号）；admin 全量
    scope = get_visible_scope(login, db)
    creators = visible_task_creators(db, scope, login.username)
    if creators is not None:
        stmt = stmt.where(WeComSyncTask.creator.in_(creators))
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(
            stmt.order_by(WeComSyncTask.id.desc()).offset((page - 1) * page_size).limit(page_size)
        )
        .scalars()
        .all()
    )
    return schemas.SyncTaskListResponse(
        total=total, page=page, page_size=page_size, items=[_task_item(r) for r in rows]
    )


# ---------------------------------------------------------------------------
# GET /tasks/{task_id} 任务详情（进度与统计）
# ---------------------------------------------------------------------------
@router.get("/tasks/{task_id}", response_model=schemas.SyncTaskDetail, summary="同步任务详情（含进度）")
def get_task(
    task_id: int,
    request: Request,
    login: LoginUser = Depends(require_perm(PERM_SYNC_READ)),
    db: Session = Depends(get_db),
) -> schemas.SyncTaskDetail:
    task = db.get(WeComSyncTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"同步任务 #{task_id} 不存在")
    # W3 行级数据权限：不可见任务按不存在处理（404，不泄露他人资源存在性）
    scope = get_visible_scope(login, db)
    creators = visible_task_creators(db, scope, login.username)
    if creators is not None and task.creator not in creators:
        raise HTTPException(status_code=404, detail=f"同步任务 #{task_id} 不存在")
    logs_total = (
        db.execute(
            select(func.count()).select_from(WeComSyncLog).where(WeComSyncLog.sync_task_id == task_id)
        ).scalar()
        or 0
    )
    item = _task_item(task)
    # V1.0 M3：同步任务详情加载审计（含触发参数与进度，属敏感运行数据）
    log_access(request, login, "view", "sync_task_detail", scope=f"task_id={task_id}")
    return schemas.SyncTaskDetail(**item.model_dump(), logs_total=logs_total)


# ---------------------------------------------------------------------------
# GET /logs 对象级日志分页
# ---------------------------------------------------------------------------
@router.get("/logs", response_model=schemas.SyncLogListResponse, summary="对象级同步日志分页")
def list_logs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    task_id: Optional[int] = Query(default=None, description="按同步任务 id 筛选"),
    object_type: Optional[str] = Query(default=None, description="对象类型: department/member/..."),
    status: Optional[int] = Query(default=None, ge=0, le=1, description="1 成功 / 0 失败"),
    login: LoginUser = Depends(require_perm(PERM_SYNC_READ)),
    db: Session = Depends(get_db),
) -> schemas.SyncLogListResponse:
    stmt = select(WeComSyncLog)
    if task_id is not None:
        stmt = stmt.where(WeComSyncLog.sync_task_id == task_id)
    if object_type:
        stmt = stmt.where(WeComSyncLog.object_type == object_type)
    if status is not None:
        stmt = stmt.where(WeComSyncLog.status == status)
    # W3 行级数据权限：仅可见任务（creator ∈ 可见成员）的日志；admin 全量
    scope = get_visible_scope(login, db)
    creators = visible_task_creators(db, scope, login.username)
    if creators is not None:
        visible_task_ids = set(
            db.execute(
                select(WeComSyncTask.id).where(WeComSyncTask.creator.in_(creators))
            ).scalars()
        )
        stmt = stmt.where(WeComSyncLog.sync_task_id.in_(visible_task_ids))
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(
            stmt.order_by(WeComSyncLog.id.desc()).offset((page - 1) * page_size).limit(page_size)
        )
        .scalars()
        .all()
    )
    items = [schemas.SyncLogItem.model_validate(r) for r in rows]
    return schemas.SyncLogListResponse(total=total, page=page, page_size=page_size, items=items)


# ---------------------------------------------------------------------------
# GET /departments 部门树
# ---------------------------------------------------------------------------
@router.get("/departments", response_model=schemas.DepartmentTreeResponse, summary="部门树（含门店映射字段）")
def get_department_tree(
    login: LoginUser = Depends(require_perm(PERM_DEPT_READ)),
    db: Session = Depends(get_db),
) -> schemas.DepartmentTreeResponse:
    # W3 行级数据权限：按可见部门集裁剪（SELF/DEPT=本人(本部门)节点，
    # SUB=子树闭包；ALL 全量）。父节点不可见时可见子节点提升为根（子树裁剪语义）
    scope = get_visible_scope(login, db)
    stmt = apply_dept_scope(
        select(WeComDepartment).order_by(WeComDepartment.order_no, WeComDepartment.wecom_dept_id),
        scope,
    )
    rows = db.execute(stmt).scalars().all()
    # 各部门在职成员数（多部门计入各归属部门）
    counts = dict(
        db.execute(
            select(WeComMemberDept.department_id, func.count(WeComMemberDept.id))
            .join(WeComMember, WeComMember.id == WeComMemberDept.member_id)
            .where(WeComMember.status == 1)
            .group_by(WeComMemberDept.department_id)
        ).all()
    )
    nodes = {row.id: _dept_item(row, counts.get(row.id, 0)) for row in rows}
    roots: List[schemas.DepartmentNode] = []
    for row in rows:
        node = nodes[row.id]
        parent = nodes.get(row.parent_id) if row.parent_id is not None else None
        if parent is not None and parent.id != node.id:
            parent.children.append(node)
        else:
            roots.append(node)
    return schemas.DepartmentTreeResponse(items=roots)


# ---------------------------------------------------------------------------
# GET /departments/store-mapping 门店映射列表
# ---------------------------------------------------------------------------
@router.get(
    "/departments/store-mapping",
    response_model=schemas.DepartmentListResponse,
    summary="门店映射平铺列表",
)
def get_store_mapping(
    login: LoginUser = Depends(require_perm(PERM_DEPT_READ)),
    db: Session = Depends(get_db),
) -> schemas.DepartmentListResponse:
    """门店映射平铺列表（前端表格维护用）；W3：按可见部门集裁剪。"""
    scope = get_visible_scope(login, db)
    stmt = apply_dept_scope(
        select(WeComDepartment).order_by(WeComDepartment.order_no, WeComDepartment.wecom_dept_id),
        scope,
    )
    rows = db.execute(stmt).scalars().all()
    counts = dict(
        db.execute(
            select(WeComMemberDept.department_id, func.count(WeComMemberDept.id))
            .join(WeComMember, WeComMember.id == WeComMemberDept.member_id)
            .where(WeComMember.status == 1)
            .group_by(WeComMemberDept.department_id)
        ).all()
    )
    items = [_dept_item(row, counts.get(row.id, 0)) for row in rows]
    return schemas.DepartmentListResponse(items=items)


# ---------------------------------------------------------------------------
# PUT /departments/store-mapping 门店映射维护
# ---------------------------------------------------------------------------
@router.put(
    "/departments/store-mapping",
    response_model=schemas.StoreMappingUpdateResponse,
    summary="维护门店映射（is_store/store_name 本地维护，同步不覆盖）",
)
def update_store_mapping(
    body: schemas.StoreMappingUpdateRequest,
    login: LoginUser = Depends(require_perm(PERM_DEPT_WRITE)),
    db: Session = Depends(get_db),
) -> schemas.StoreMappingUpdateResponse:
    row = db.get(WeComDepartment, body.department_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"部门 #{body.department_id} 不存在（请先执行通讯录同步）")
    if body.is_store:
        # 开启门店标记：门店名留空时默认取部门名
        row.is_store = 1
        row.store_name = body.store_name or row.name
    else:
        row.is_store = 0
        row.store_name = None
    row.updater = login.username
    row.update_time = datetime.now()
    db.add(row)
    db.commit()
    db.refresh(row)
    logger.info(
        "门店映射已更新 dept=%s wecom_dept_id=%s is_store=%s store_name=%s operator=%s",
        row.id, row.wecom_dept_id, row.is_store, row.store_name, login.username,
    )
    return schemas.StoreMappingUpdateResponse(
        id=row.id,
        wecom_dept_id=row.wecom_dept_id,
        name=row.name,
        is_store=row.is_store or 0,
        store_name=row.store_name,
        update_time=row.update_time,
    )


# ---------------------------------------------------------------------------
# GET /members 成员分页
# ---------------------------------------------------------------------------
@router.get("/members", response_model=schemas.MemberListResponse, summary="成员分页（mobile 脱敏）")
def list_members(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    keyword: Optional[str] = Query(default=None, max_length=64, description="姓名/账号(userid) 关键字"),
    department_id: Optional[int] = Query(default=None, description="本地部门 id（含多部门归属）"),
    status: Optional[int] = Query(default=None, ge=0, le=1, description="1 在职 / 0 离职"),
    login: LoginUser = Depends(require_perm(PERM_MEMBER_READ)),
    db: Session = Depends(get_db),
) -> schemas.MemberListResponse:
    stmt = select(WeComMember)
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(or_(WeComMember.name.like(like), WeComMember.wecom_userid.like(like)))
    if status is not None:
        stmt = stmt.where(WeComMember.status == status)
    if department_id is not None:
        stmt = stmt.where(
            WeComMember.id.in_(
                select(WeComMemberDept.member_id).where(WeComMemberDept.department_id == department_id)
            )
        )
    # W3 行级数据权限：SQL 层强制注入可见成员集合（SELF 仅本人；DEPT 本部门成员；
    # SUB 含递归子部门；ALL 全量）。前端传入的 department_id 等参数与可见域取
    # 交集——越权构造的筛选参数自然得到空集（评估报告 §2.2.2 参数篡改测试点）
    scope = get_visible_scope(login, db)
    stmt = apply_member_scope(stmt, scope)
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(
            stmt.order_by(WeComMember.id.desc()).offset((page - 1) * page_size).limit(page_size)
        )
        .scalars()
        .all()
    )

    # 部门名集合（关系表 join 部门表）
    dept_names: dict = {}
    if rows:
        member_ids = [r.id for r in rows]
        pairs = db.execute(
            select(WeComMemberDept.member_id, WeComDepartment.name)
            .join(WeComDepartment, WeComDepartment.id == WeComMemberDept.department_id)
            .where(WeComMemberDept.member_id.in_(member_ids))
            .order_by(WeComDepartment.order_no)
        ).all()
        for member_id, name in pairs:
            dept_names.setdefault(member_id, []).append(name)

    items = [
        schemas.MemberItem(
            id=r.id,
            wecom_userid=r.wecom_userid,
            name=r.name,
            mobile_masked=schemas.mask_mobile(r.mobile),
            position=r.position,
            is_leader=r.is_leader or 0,
            department_id=r.department_id,
            department_names=dept_names.get(r.id, []),
            status=r.status or 0,
            sync_time=r.sync_time,
        )
        for r in rows
    ]
    return schemas.MemberListResponse(total=total, page=page, page_size=page_size, items=items)


# ---------------------------------------------------------------------------
# W10 客户初始化（w10_design.md §四：触发/进度/分片/resume）
# ---------------------------------------------------------------------------
def _get_init_task(db: Session, init_task_id: int) -> "WeComCustomerInitTask":
    """按 id 取初始化主任务；不存在 → 404 防探测。"""
    from app.models import WeComCustomerInitTask

    row = db.get(WeComCustomerInitTask, init_task_id)
    if row is None or row.deleted == 1:
        raise HTTPException(status_code=404, detail=f"初始化任务 #{init_task_id} 不存在")
    return row


@router.post("/customer-init", response_model=schemas.CustomerInitTriggerResponse,
             summary="触发客户初始化（分片断点续跑，后台执行）")
async def trigger_customer_init(
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.CustomerInitTriggerResponse:
    """async 路由：后台执行经事件循环挂载。互斥口径：客户对象整组（全量/初始化/
    增量/事件消费，性能审查 P0-2）任一 running 时 409（DB 为准；互斥优先于配置校验）。"""
    from app.sync.runner import MutexError

    if sync_runner.has_running_any(*MUTEX_GROUP_CUSTOMER):
        raise HTTPException(
            status_code=409,
            detail="存在执行中的客户类同步任务（全量/初始化/增量/事件消费），请稍后再试",
        )
    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if cfg is None:
        raise HTTPException(status_code=400, detail="尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    if not has_api_secret(cfg):
        raise HTTPException(status_code=400, detail="未配置自建应用 Secret（请将应用加入「客户联系 → 可调用接口的应用」）")
    try:
        EnvelopeCipher()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="加密配置异常（SCRM_KEK），无法执行同步") from exc

    try:
        task_id = sync_runner.trigger_customer_init(operator=login.username)
    except MutexError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    init_task_id = sync_runner.init_task_id_of(task_id)
    return schemas.CustomerInitTriggerResponse(
        task_id=task_id,
        init_task_id=init_task_id,
        status="running",
        message=f"客户初始化任务 #{task_id} 已开始后台执行（存量库建议走初始化，全量同步入口保留）",
    )


@router.get("/customer-init", response_model=schemas.SyncTaskListResponse,
            summary="初始化任务列表（总账视图，task_type=customer_init）")
def list_customer_init_tasks(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    login: LoginUser = Depends(require_perm(PERM_SYNC_READ)),
    db: Session = Depends(get_db),
) -> schemas.SyncTaskListResponse:
    """初始化任务总账列表（复用 wecom_sync_task 行级口径）。"""
    stmt = select(WeComSyncTask).where(WeComSyncTask.task_type == "customer_init")
    scope = get_visible_scope(login, db)
    creators = visible_task_creators(db, scope, login.username)
    if creators is not None:
        stmt = stmt.where(WeComSyncTask.creator.in_(creators))
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(
            stmt.order_by(WeComSyncTask.id.desc()).offset((page - 1) * page_size).limit(page_size)
        )
        .scalars()
        .all()
    )
    return schemas.SyncTaskListResponse(
        total=total, page=page, page_size=page_size, items=[_task_item(r) for r in rows]
    )


@router.get("/customer-init/latest", response_model=schemas.CustomerInitResumeResponse,
            include_in_schema=False, summary="最近一条初始化主任务定位（前端卡片用）")
def latest_customer_init(
    login: LoginUser = Depends(require_perm(PERM_SYNC_READ)),
    db: Session = Depends(get_db),
) -> schemas.CustomerInitResumeResponse:
    """返回最近一条初始化主任务 id + 关联总账 id（无记录 404，前端据此隐藏卡片）。"""
    from app.models import WeComCustomerInitTask

    row = db.execute(
        select(WeComCustomerInitTask).where(WeComCustomerInitTask.deleted == 0)
        .order_by(WeComCustomerInitTask.id.desc()).limit(1)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="尚无初始化任务")
    return schemas.CustomerInitResumeResponse(
        init_task_id=row.id, task_id=row.sync_task_id, status=row.status, message="ok",
    )


@router.get("/customer-init/{init_task_id}", response_model=schemas.CustomerInitProgressResponse,
            summary="初始化进度（分片汇总/百分比/ETA 估算）")
def get_customer_init_progress(
    init_task_id: int,
    include_shards: int = Query(default=1, ge=0, le=1, description="1=内联 shards 第一页；0=仅主任务进度"),
    login: LoginUser = Depends(require_perm(PERM_SYNC_READ)),
    db: Session = Depends(get_db),
) -> schemas.CustomerInitProgressResponse:
    """进度 = finished_shards / total_shards（分片粒度冗余列，查询免聚合）；
    ETA = 剩余分片 × 平均单片耗时（分片粒度，w10_design.md §六.5）。

    性能优化（P0）：原实现用 GROUP BY status 全扫分片表，3s 轮询下是热路径。
    改为：done/pending 用 finished_shards/failed_shards 算术派生（终态=done+failed），
    仅 running 一次 COUNT（走 idx_shard_status 索引，cost 远低于 GROUP BY 全扫）。

    性能优化（P1）：默认内联 shards 第一页（page=1&page_size=20），前端
    loadInitProgress 不再发第二次请求。失败排障场景仍可走独立 /shards 接口
    按 status=failed 筛选。传 ?include_shards=0 可关闭（轻量轮询）。
    """
    from app.models import WeComCustomerInitShard, WeComCustomerInitTask

    init_task = _get_init_task(db, init_task_id)
    # done = 已终态 - 失败（派生）；running 单独 count（有索引覆盖）
    running: int = db.execute(
        select(func.count(WeComCustomerInitShard.id))
        .where(WeComCustomerInitShard.init_task_id == init_task_id)
        .where(WeComCustomerInitShard.status == "running")
    ).scalar() or 0
    failed = init_task.failed_shards or 0
    finished = init_task.finished_shards or 0
    total = init_task.total_shards or 0
    done = max(0, finished - failed)
    pending = max(0, total - finished - running)
    eta: Optional[int] = None
    if running or pending:
        finished = init_task.finished_shards or 0
        if finished > 0 and init_task.start_time is not None:
            elapsed = (datetime.now() - init_task.start_time).total_seconds()
            avg = elapsed / finished
            eta = int(avg * (running + pending))

    # P1：内联 shards 第一页（按 shard_index 升序，与独立接口口径一致）
    shards_payload: Optional[schemas.CustomerInitShardListResponse] = None
    if include_shards:
        # 失败优先：有失败分片时按 failed 优先排序，便于排障
        shard_rows = db.execute(
            select(WeComCustomerInitShard)
            .where(WeComCustomerInitShard.init_task_id == init_task_id)
            .order_by(WeComCustomerInitShard.shard_index)
            .limit(20)
        ).scalars().all()
        shards_payload = schemas.CustomerInitShardListResponse(
            total=total, page=1, page_size=20,
            items=[schemas.CustomerInitShardItem.model_validate(r) for r in shard_rows],
        )

    return schemas.CustomerInitProgressResponse(
        init_task_id=init_task.id,
        sync_task_id=init_task.sync_task_id,
        status=init_task.status,
        total_shards=init_task.total_shards,
        finished_shards=init_task.finished_shards,
        failed_shards=init_task.failed_shards,
        done_shards=done,
        running_shards=running,
        pending_shards=pending,
        progress=init_task.progress,
        total_members=init_task.total_members,
        customer_inserted=init_task.customer_inserted,
        customer_updated=init_task.customer_updated,
        customer_skipped=init_task.customer_skipped,
        follow_inserted=init_task.follow_inserted,
        follow_updated=init_task.follow_updated,
        follow_released=init_task.follow_released,
        eta_seconds=eta,
        start_time=init_task.start_time,
        end_time=init_task.end_time,
        remark=init_task.remark,
        shards=shards_payload,
    )


@router.get("/customer-init/{init_task_id}/shards", response_model=schemas.CustomerInitShardListResponse,
            summary="初始化分片明细分页（status 筛选，失败排障）")
def list_customer_init_shards(
    init_task_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: Optional[str] = Query(default=None, description="pending/running/done/failed"),
    login: LoginUser = Depends(require_perm(PERM_SYNC_READ)),
    db: Session = Depends(get_db),
) -> schemas.CustomerInitShardListResponse:
    from app.models import WeComCustomerInitShard

    _get_init_task(db, init_task_id)  # 404 防探测
    stmt = select(WeComCustomerInitShard).where(
        WeComCustomerInitShard.init_task_id == init_task_id)
    if status:
        stmt = stmt.where(WeComCustomerInitShard.status == status)
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(
            stmt.order_by(WeComCustomerInitShard.shard_index)
            .offset((page - 1) * page_size).limit(page_size)
        )
        .scalars()
        .all()
    )
    return schemas.CustomerInitShardListResponse(
        total=total, page=page, page_size=page_size,
        items=[schemas.CustomerInitShardItem.model_validate(r) for r in rows],
    )


@router.post("/customer-init/{init_task_id}/resume", response_model=schemas.CustomerInitResumeResponse,
             summary="断点续跑（failed/paused → 只重跑非 done 分片）")
async def resume_customer_init(
    init_task_id: int,
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.CustomerInitResumeResponse:
    """断点续跑：崩溃恢复（running 分片 → pending）+ 失败分片重跑；互斥/状态校验优先。"""
    from app.sync.runner import MutexError

    try:
        # 状态校验前置（404 不存在 / 409 状态不对，先于配置校验给出准确语义）
        sync_runner.assert_resumeable(init_task_id)
        cfg = db.execute(
            select(WeComAccessConfig)
            .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
            .order_by(WeComAccessConfig.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if cfg is None or not has_api_secret(cfg):
            raise HTTPException(status_code=400, detail="未配置自建应用 Secret，无法续跑初始化任务")
        task_id = sync_runner.resume_customer_init(init_task_id, operator=login.username)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except MutexError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return schemas.CustomerInitResumeResponse(
        init_task_id=init_task_id,
        task_id=task_id,
        status="running",
        message=f"初始化任务 #{init_task_id} 已续跑（只重跑非 done 分片），总账任务 #{task_id}",
    )


# ---------------------------------------------------------------------------
# W10 T3 客户增量同步（w10_design.md §1.5：list diff 三态 + 定时调度）
# ---------------------------------------------------------------------------
@router.post("/customer-delta", response_model=schemas.CustomerDeltaTriggerResponse,
             summary="触发客户增量同步（list 轻量 diff，后台执行）")
async def trigger_customer_delta(
    login: LoginUser = Depends(require_perm(PERM_SYNC_TRIGGER)),
    db: Session = Depends(get_db),
) -> schemas.CustomerDeltaTriggerResponse:
    """async 路由：后台执行经事件循环挂载。互斥口径与初始化对称：
    customer_delta / customer_init 任一 running 时 409（状态检查前置，
    先于配置校验给出准确语义）；需已配置自建应用 Secret。"""
    from app.sync.runner import MUTEX_GROUP_CUSTOMER, MutexError

    if sync_runner.has_running_any(*MUTEX_GROUP_CUSTOMER):
        # 性能审查 P0-2：客户对象整组互斥（全量/初始化/增量/事件消费同写客户表）
        raise HTTPException(status_code=409, detail="存在执行中的客户类同步任务（全量/初始化/增量/事件消费），请稍后再试")
    cfg = db.execute(
        select(WeComAccessConfig)
        .where(WeComAccessConfig.status == 1, WeComAccessConfig.deleted == 0)
        .order_by(WeComAccessConfig.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if cfg is None:
        raise HTTPException(status_code=400, detail="尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    if not has_api_secret(cfg):
        raise HTTPException(status_code=400, detail="未配置自建应用 Secret（请将应用加入「客户联系 → 可调用接口的应用」）")
    try:
        EnvelopeCipher()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="加密配置异常（SCRM_KEK），无法执行同步") from exc

    try:
        task_id = sync_runner.trigger_customer_delta(operator=login.username)
    except MutexError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return schemas.CustomerDeltaTriggerResponse(
        task_id=task_id,
        task_type="customer_delta",
        status="running",
        message=f"客户增量同步任务 #{task_id} 已开始后台执行（list 轻量对比，只处理差异）",
    )


@router.get("/customer-delta/latest", response_model=schemas.CustomerDeltaLatestResponse,
            summary="最近一条增量任务概览（前端上轮结果展示用）")
def latest_customer_delta(
    login: LoginUser = Depends(require_perm(PERM_SYNC_READ)),
    db: Session = Depends(get_db),
) -> schemas.CustomerDeltaLatestResponse:
    """返回最近一条 customer_delta 总账任务（无记录 404，前端据此显示「尚未执行」）。"""
    row = db.execute(
        select(WeComSyncTask)
        .where(WeComSyncTask.task_type == "customer_delta")
        .order_by(WeComSyncTask.id.desc()).limit(1)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="尚未执行过客户增量同步")
    return schemas.CustomerDeltaLatestResponse(
        task_id=row.id,
        status=row.status,
        trigger_type=row.trigger_type,
        total=row.total or 0,
        success=row.success or 0,
        fail=row.fail or 0,
        start_time=row.start_time,
        end_time=row.end_time,
        remark=row.remark,
    )


# ---------------------------------------------------------------------------
# GET /stream SSE 推送（P2：替代轮询）
# ---------------------------------------------------------------------------
def _running_signature(rows: list) -> str:
    """running 任务签名：id:progress:success:fail 拼接，用于变更检测。"""
    return "|".join(
        f"{r.id}:{r.success or 0}:{r.fail or 0}:{r.total or 0}" for r in rows
    )


def _snapshot_running(login: LoginUser) -> list:
    """拉一次 running 任务快照（独立 Session，避免长连接占用请求 session）。"""
    from app.db import SessionLocal
    with SessionLocal() as db:
        stmt = select(WeComSyncTask).where(WeComSyncTask.status == "running")
        scope = get_visible_scope(login, db)
        creators = visible_task_creators(db, scope, login.username)
        if creators is not None:
            stmt = stmt.where(WeComSyncTask.creator.in_(creators))
        rows = db.execute(stmt.order_by(WeComSyncTask.id.desc())).scalars().all()
        return [_task_item(r).model_dump(mode="json") for r in rows]


@router.get("/stream", summary="同步任务 SSE 推送（running 任务进度变更）")
async def sync_stream(
    login: LoginUser = Depends(require_perm(PERM_SYNC_READ)),
):
    """SSE 推送 running 任务进度变更，替代 2s 轮询。

    - 鉴权沿用 Authorization: Bearer（前端用 fetch+ReadableStream 读取，不用 EventSource）
    - 只推 running 任务；终态变化也会推（running 任务消失也是一种变更）
    - 签名未变时发 `: ping` 注释行作心跳（防代理 idle timeout）
    - 客户端断开 → asyncio.CancelledError → 生成器退出
    """
    import asyncio
    import json as _json
    from fastapi.responses import StreamingResponse

    async def gen():
        last_sig = None
        last_push = 0.0
        loop = asyncio.get_running_loop()
        try:
            while True:
                # 在 executor 里跑同步 DB 调用，避免阻塞事件循环
                items = await loop.run_in_executor(None, _snapshot_running, login)
                sig = "|".join(
                    f"{r['id']}:{r['success']}:{r['fail']}:{r['total']}:{r['status']}"
                    for r in items
                )
                now = loop.time()
                if sig != last_sig:
                    payload = _json.dumps({"items": items}, ensure_ascii=False)
                    yield f"event: progress\ndata: {payload}\n\n"
                    last_sig = sig
                    last_push = now
                elif now - last_push >= 15:
                    # 15s 心跳（无变更也保活）
                    yield ": ping\n\n"
                    last_push = now
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # 关闭 nginx 缓冲，实时下发
            "Connection": "keep-alive",
        },
    )
