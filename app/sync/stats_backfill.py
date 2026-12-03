# -*- coding: utf-8 -*-
"""历史数据初始化回填（92132 成员统计 / 92133 群统计，group_stat_design §7.1）。

背景：企微侧两个统计接口均仅保留 180 天数据；W8 上线以来库内只有日增量，
历史断层必须回填（本地持久化 = 长期趋势的解决方案）。

实施要点（设计 §7.1 + 2026-11-26 线上实测修正）：
- member（92132）：**窗口化回填**——实测单成员多日窗口返回逐日分行
  （行内 stat_time=当日 0 点），逐成员一次调用拉 30 天，调用量降 ~28 倍
  （run_stats_range_sync，失败隔离/熔断/幂等内聚）。
- group（92133）：逐日窗口 × 分批调用（多日窗口为「截至 end 当天」的快照
  口径，拆日才能拿到逐日序列——实测结论仅推翻 92132）。
- 不引入分片断点：中断后重跑幂等覆盖即可（(stat_date, member/owner_userid)
  唯一键覆盖式 upsert）。
- 逐日/逐成员串行执行；失败记对象日志继续，收尾按失败数判 success/partial/failed。
- 进度：任务行 total/success/fail 实时累加，前端同步任务页可见进度。
- 计数纪律：group 路径底层同步函数（run_group_stat_sync）经注入 count_task=False
  的行级 tracker 落对象日志，但不再累计任务计数——避免日级/行级双计数污染
  total/success/fail（member 窗口化路径由 range 函数统一计数，无此问题）。

⚠️ 92132 粒度待验证（T10，回填前必做）：官方文档注明多 userid 调用返回
「总体」数据与 W8 逐成员落库口径矛盾；未拍板前不得执行 member 回填
（92133 无此阻塞，官方示例明确按群主逐行返回）。本模块照设计实现两条
路径，执行顺序由运维侧拍板控制。
"""
import logging
from datetime import date, datetime, timedelta
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.sync.contacts import _TaskTracker, _error_of
from app.sync.group_stats import run_group_stat_sync
from app.sync.stats import run_stats_range_sync
from wecom_client.contacts import sanitize_errmsg

logger = logging.getLogger("wecom.sync.stats_backfill")

# 回填对象日志类型（对象级日志：object_key=该日 ISO 日期）
OBJECT_BACKFILL = "stats_backfill"

# 支持的回填对象（设计 §7.1：member=92132 / group=92133）
BACKFILL_OBJECTS = ("member", "group")

# 回填天数上限（企微侧仅保留 180 天，两接口同口径；超出按 180 钳制）
BACKFILL_MAX_DAYS = 180


async def run_stats_backfill(
    db: Session,
    client: Any,
    task_id: int,
    object_type: str = "group",
    days: int = BACKFILL_MAX_DAYS,
    end_date: Optional[date] = None,
) -> str:
    """执行历史数据初始化回填（阻塞至完成）。返回总账任务最终状态。

    - client：StatisticsClient（member）或 GroupChatClient（group）或任意
      实现 get_follow_user_list + 对应统计方法的可 mock 对象
    - object_type："member"（92132 成员统计，窗口化）/ "group"（92133 群统计，逐日）
    - days：回填天数（默认 180；>180 按 180 钳制）
    - end_date：截止日（默认昨日——T-1 口径，当日数据拉不到）
    - member：run_stats_range_sync 内聚执行与收尾；group：逐日调用
      run_group_stat_sync，覆盖式 upsert 天然幂等，中断重跑即续
    """
    if object_type not in BACKFILL_OBJECTS:
        raise ValueError(f"不支持的回填对象类型: {object_type}（可选 {BACKFILL_OBJECTS}）")
    days = max(1, min(int(days), BACKFILL_MAX_DAYS))
    end = end_date or (date.today() - timedelta(days=1))

    if object_type == "member":
        # 2026-11-26 窗口化改造：92132 多日窗口实测**逐日分行**（行内 stat_time=
        # 当日 0 点），推翻本模块原先「多日窗口=快照口径、拆日才能拿逐日序列」的
        # 设计假设（该假设对 92133 仍成立）。逐成员一次调用拉 30 天，回填调用量
        # 从「成员数×天数」（167 天≈63 万次、18 小时级）降为「成员数×⌈天数/30⌉」
        # （≈2.3 万次、半小时级）。成员级失败隔离/熔断/幂等由 run_stats_range_sync
        # 内聚，收尾状态/备注也由其写入总账行。
        start = end - timedelta(days=days - 1)
        tracker = _TaskTracker(db, task_id)
        status = await run_stats_range_sync(db, client, task_id, start, end, tracker)
        logger.info("统计回填结束 task_id=%s object=member status=%s", task_id, status)
        return status

    # ---------------- group（92133）：逐日窗口 × 分批调用（快照口径，拆日拿逐日） ----
    # 日期序列：旧 → 新串行（与企微口径一致，逐日窗口 begin=end=该日 0 点）
    dates = [end - timedelta(days=offset) for offset in range(days)]
    dates.reverse()

    sync_fn = run_group_stat_sync

    # 日级计数（总账行）：total=天数，逐日 success/fail → 前端进度条按日推进；
    # 行级明细：注入 count_task=False 的行级 tracker，只落对象日志不计数
    day_tracker = _TaskTracker(db, task_id)
    day_tracker.add_total(len(dates))
    row_tracker = _TaskTracker(db, task_id, count_task=False)

    logger.info(
        "统计回填开始 task_id=%s object=%s days=%s range=%s~%s",
        task_id, object_type, days, dates[0], dates[-1],
    )
    fail_days = 0
    for d in dates:
        try:
            status = await sync_fn(db, client, task_id, stat_date=d, tracker=row_tracker)
            # 日成功判定：仅 "success" 算成功日；底层返回 partial（部分群主/成员
            # 批次失败）或 failed 均计为失败日——收尾按失败日数判总账状态，
            # 重跑幂等覆盖可补齐（设计 §7.1）
            ok = status == "success"
            code, msg = None, None
        except Exception as exc:  # noqa: BLE001
            ok = False
            code, msg = _error_of(exc)
            logger.exception(
                "统计回填单日异常 task_id=%s object=%s date=%s", task_id, object_type, d
            )
        if ok:
            day_tracker.log(OBJECT_BACKFILL, d.isoformat(), "insert", ok=True)
        else:
            fail_days += 1
            day_tracker.log(
                OBJECT_BACKFILL, d.isoformat(), "skip", ok=False,
                error_code=code, error_msg=msg,
            )
        day_tracker.commit()

    # ---------------- 收尾（按失败日数判定） ----------------
    task = day_tracker.task
    task.end_time = datetime.now()
    if fail_days == 0:
        task.status = "success"
        remark = (
            f"回填完成：{object_type} × {len(dates)} 天（{dates[0]} ~ {dates[-1]}），"
            "覆盖式幂等，中断重跑即续"
        )
    elif fail_days < len(dates):
        task.status = "partial"
        remark = (
            f"回填部分完成：{object_type} × {len(dates)} 天中 {fail_days} 天失败"
            "（对象日志可见失败日，重跑幂等覆盖补齐）"
        )
    else:
        task.status = "failed"
        remark = f"回填全部失败：{object_type} × {len(dates)} 天均失败"
    task.remark = sanitize_errmsg(remark, limit=255)
    db.add(task)
    db.commit()
    logger.info(
        "统计回填结束 task_id=%s object=%s status=%s fail_days=%s/%s",
        task_id, object_type, task.status, fail_days, len(dates),
    )
    return task.status
