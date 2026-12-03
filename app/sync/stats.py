# -*- coding: utf-8 -*-
"""客户行为日统计同步（同步引擎设计 §3.5，W8）。

流程（run_stats_sync）：
① get_follow_user_list → 成员白名单（与客户/群同步同源，contact scope）
② 逐成员单查 get_user_behavior_data([单成员], start=统计日 0 点, end=次日 0 点,
   秒级时间戳)——**官方文档 92132：传入多个 userid 返回「总体」聚合数据，且
   behavior_data 行不含 userid 字段**（2026-11-26 线上实测证实：批量调用 +
   按行归属会全部丢失，曾造成 0 行落库假成功）；单成员调用返回即该成员数据
③ 解析六指标（new_contact_cnt/negative_feedback_cnt/chat_cnt/message_cnt/
   reply_percentage/avg_reply_time），成员级失败隔离：单成员失败只跳过该成员
   （离职/不在可见范围 60111 → 跳过且不计失败）；连续 ≥3 个成员非成员级失败
   → 熔断中止剩余成员（接口整体异常不放大无效调用）；当日 0 行是正常现象
④ 解析成员归属门店 store_dept_id：成员 → 归属部门 → 沿 parent_id 上溯首个
   is_store=1 的部门（本地部门 id；无 → NULL）
⑤ upsert wecom_stat_daily（(stat_date, member_userid) 唯一）——幂等可重入，
   重复拉取覆盖当日（企微 180 天保留限制由本地持久化解决）

统计日口径：企业微信 92132 只能查到前一天的数据。定时任务与未指定日期的手动
触发由 runner 经 stats_sync_dates 解析为「昨日 + 回看前一日」逐日调用本流程
（仅末日 finalize）；直接调用不传 stat_date 仍取今日（仅测试/诊断用，日内为全 0）。

评估钩子：统计落库后自动评估预警——由 runner._execute 的 finally 统一触发
（失败/部分数据也评估：部分数据按当日已有数据判定，宁缺勿漏）。
"""
import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    WeComDepartment,
    WeComMember,
    WeComMemberDept,
    WeComStatDaily,
    WeComSyncLog,
    WeComSyncTask,
)
from app.sync.contacts import _TaskTracker, _error_of
from app.sync.retry import (
    DEGRADE_MAX_CONSECUTIVE_SINGLE_FAIL,
    MEMBER_GONE_MSG,
    call_with_retry,
)
from app.sync.upsert import upsert_unique_row, upsert_unique_rows
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.sync.stats")

OBJECT_STAT = "stat_member"

OPERATOR = "admin"


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _task_failed(db: Session, task_id: int, error_code: Optional[str], error_msg: Optional[str]) -> None:
    """任务级失败（白名单拉取失败等）：落失败状态 + 一条整体失败日志。"""
    db.rollback()
    task = db.get(WeComSyncTask, task_id)
    if task is None:
        return
    task.status = "failed"
    task.end_time = datetime.now()
    task.total = (task.total or 0) + 1
    task.fail = (task.fail or 0) + 1
    remark = f"[{error_code or 'ERROR'}] {sanitize_errmsg(error_msg, limit=200) or ''}"
    task.remark = remark[:255]
    db.add(task)
    db.add(
        WeComSyncLog(
            sync_task_id=task_id,
            object_type=OBJECT_STAT,
            object_key="*",
            action="skip",
            status=0,
            error_code=str(error_code)[:32] if error_code is not None else None,
            error_msg=sanitize_errmsg(error_msg, limit=255),
            sync_time=datetime.now(),
        )
    )
    db.commit()
    logger.error("统计同步任务 #%s 失败：%s", task_id, task.remark)


def _int_field(item: Dict[str, Any], key: str) -> int:
    """指标整型解析（容错：非数字按 0）。"""
    try:
        return int(item.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _float_field(item: Dict[str, Any], key: str) -> Optional[float]:
    """指标浮点解析（容错：非数字按 None）。"""
    raw = item.get(key)
    if raw is None:
        return None
    try:
        return round(float(raw), 2)
    except (TypeError, ValueError):
        return None


def _int_opt_field(item: Dict[str, Any], key: str) -> Optional[int]:
    """可空整型解析（容错：缺失/非数字按 None）。

    用于 avg_reply_time：企微部分日期不返回该字段，「无值」应是 NULL 而非 0——
    否则 0 会污染窗口均值（avg(60, 0)=30 的假信号，W8 测试期发现）。
    """
    raw = item.get(key)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _load_dept_index(db: Session) -> Dict[int, Dict[str, Any]]:
    """部门表一次性加载（id → {parent_id, is_store}），供门店上溯解析。"""
    rows = db.execute(
        select(
            WeComDepartment.id, WeComDepartment.parent_id, WeComDepartment.is_store
        )
    ).all()
    return {
        rid: {"parent_id": parent, "is_store": int(is_store or 0)}
        for rid, parent, is_store in rows
    }


def _resolve_store_dept(
    db: Session,
    member_userid: str,
    dept_index: Dict[int, Dict[str, Any]],
    member_dept_cache: Dict[str, Optional[int]],
) -> Optional[int]:
    """解析成员归属门店：成员 → 归属部门 → 沿 parent_id 上溯首个 is_store=1 部门。

    - 返回本地门店部门 id；无归属/整链无门店 → None
    - member_dept_cache：同一次同步内按 userid 缓存（部门树在同步期间不变）
    - 多部门归属：取解析到的第一个门店（部门 id 升序稳定）
    """
    if member_userid in member_dept_cache:
        return member_dept_cache[member_userid]
    result: Optional[int] = None
    row = db.execute(
        select(WeComMember.id).where(WeComMember.wecom_userid == member_userid)
    ).scalar_one_or_none()
    if row is not None:
        dept_ids = sorted(
            db.execute(
                select(WeComMemberDept.department_id).where(
                    WeComMemberDept.member_id == row
                )
            ).scalars()
        )
        for dept_id in dept_ids:
            cur: Optional[int] = dept_id
            walked = set()
            while cur is not None and cur not in walked:
                walked.add(cur)
                info = dept_index.get(cur)
                if info is None:
                    break
                if info["is_store"] == 1:
                    result = cur
                    break
                cur = info["parent_id"]
            if result is not None:
                break
    member_dept_cache[member_userid] = result
    return result


# ---------------------------------------------------------------------------
# 统计日解析（定时 / 未指定日期的手动触发）
# ---------------------------------------------------------------------------
# 企业微信 92132 只能查到前一天的数据（2026-11-26 线上实测：日内拉「今日」窗口，
# 3779 成员返回行全为 0）。旧默认取「今日」，05:00 定时任务拉到的永远是全 0 行，
# 昨日数据从不自动入库（库内历史全靠手动回填）。故未指定统计日时默认拉昨日，
# 并回看前 STATS_SYNC_LOOKBACK_DAYS 天：昨日在拉取时若尚未在企微侧定稿，次日回看
# 会自动覆盖修正。
STATS_SYNC_LOOKBACK_DAYS = 2


def stats_sync_dates(stat_date: Optional[date] = None, today: Optional[date] = None) -> List[date]:
    """把触发时的 stat_date 解析为实际要拉的统计日序列（旧 → 新）。

    - 指定 stat_date → [stat_date]（补拉某一天，行为不变）
    - 未指定 → [T-LOOKBACK, ..., T-2, T-1]，末日为昨日
    """
    if stat_date is not None:
        return [stat_date]
    end = (today or date.today()) - timedelta(days=1)
    return [end - timedelta(days=offset) for offset in reversed(range(STATS_SYNC_LOOKBACK_DAYS))]


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
async def run_stats_sync(
    db: Session, client: Any, task_id: int, stat_date: Optional[date] = None,
    tracker: Optional[_TaskTracker] = None, finalize: bool = True,
) -> str:
    """执行客户行为日统计同步（阻塞至完成）。返回任务最终状态。

    - client：StatisticsClient 或任意实现 get_follow_user_list /
      get_user_behavior_data 的可 mock 对象
    - stat_date：统计日（None → 今日；定时/手动触发的「昨日 + 回看」口径由
      runner 经 stats_sync_dates 解析后逐日传入——覆盖式 upsert 幂等）
    - tracker：可选任务计数器注入（stats_backfill 总账回填传 count_task=False
      的行级 tracker，避免与日级计数双计数；默认自建，行为不变）
    - finalize：False 时不改写任务状态/备注/结束时间（多日回看时只有最后一日
      收尾，避免任务在回看途中被提前标成 success）；行级日志与计数照常累计
    - 白名单失败 → 任务 failed；单成员失败只跳过该成员（partial 兜底），
      连续多个成员失败 → 熔断中止剩余成员（接口整体异常不再放大调用）
    """
    tracker = tracker or _TaskTracker(db, task_id)
    stat_date = stat_date or date.today()
    logger.info("统计同步开始 task_id=%s stat_date=%s", task_id, stat_date)

    # ---------------- ① 成员白名单 ----------------
    try:
        follow_users: List[Dict[str, Any]] = await call_with_retry(client.get_follow_user_list)
    except WeComApiError as exc:
        _task_failed(db, task_id, *_error_of(exc))
        return "failed"
    except Exception as exc:  # noqa: BLE001
        logger.exception("统计同步白名单拉取异常 task_id=%s", task_id)
        _task_failed(db, task_id, *_error_of(exc))
        return "failed"

    whitelist: List[str] = [str(u.get("userid")) for u in follow_users if u.get("userid")]
    if not whitelist:
        task = tracker.task
        task.end_time = datetime.now()
        task.status = "success"
        task.remark = "客户联系成员白名单为空（未配置可见范围或无成员开通权限）"
        db.add(task)
        db.commit()
        logger.info("统计同步结束（白名单为空）task_id=%s", task_id)
        return "success"

    # ---------------- ②③ 逐成员单查当日窗口 ----------------
    # 官方文档 92132：传入多个 userid 返回「总体」聚合，behavior_data 行不含
    # userid 字段（2026-11-26 线上实测证实）——批量调用 + 按行归属会全部丢失。
    # 因此逐成员单查：单成员调用返回的即该成员数据，按调用归属，不依赖行内 userid。
    # 窗口：统计日 0 点 → 次日 0 点（跨度 1 天，满足 ≤30 天约束）
    start_dt = datetime.combine(stat_date, datetime.min.time())
    start_ts = int(start_dt.timestamp())
    end_ts = int((start_dt + timedelta(days=1)).timestamp())

    now = tracker.now
    dept_index = _load_dept_index(db)
    member_dept_cache: Dict[str, Optional[int]] = {}
    # 成员级成败计数（状态判定用）：单查成功但 0 行是正常现象（成员当日无行为
    # 数据），不能按落库行数判定成败
    member_ok = 0
    member_fail = 0
    skipped_gone = 0  # 离职/不在可见范围而跳过的成员数（良性，不计失败）
    consecutive_fail = 0
    abort_reason: Optional[str] = None  # 非 None 表示已熔断中止剩余成员

    for uid in whitelist:
        try:
            page = await call_with_retry(
                lambda b=uid: client.get_user_behavior_data([b], start_ts, end_ts)
            )
        except WeComApiError as exc:
            code, msg = _error_of(exc)
            if exc.member_gone:
                skipped_gone += 1
                tracker.log(OBJECT_STAT, uid, "skip", ok=True,
                            error_code=code, error_msg=MEMBER_GONE_MSG)
                logger.warning("统计同步成员 %s 已离职或不在应用可见范围（%s），跳过", uid, code)
                continue
            member_fail += 1
            consecutive_fail += 1
            tracker.log(OBJECT_STAT, uid, "skip", ok=False, error_code=code, error_msg=msg)
            logger.warning("统计同步成员 %s 行为数据拉取失败（%s），跳过该成员", uid, code)
            if exc.error_type == "auth_error":
                abort_reason = f"鉴权失败（{code}），中止剩余成员"
                break
            if consecutive_fail >= DEGRADE_MAX_CONSECUTIVE_SINGLE_FAIL:
                abort_reason = (
                    f"连续 {consecutive_fail} 个成员拉取失败（{code}），"
                    "判定接口整体异常，中止剩余成员"
                )
                break
            continue
        except Exception as exc:  # noqa: BLE001
            code, msg = _error_of(exc)
            member_fail += 1
            consecutive_fail += 1
            logger.exception("统计同步成员 %s 行为数据拉取异常 task_id=%s", uid, task_id)
            tracker.log(OBJECT_STAT, uid, "skip", ok=False, error_code=code, error_msg=msg)
            if consecutive_fail >= DEGRADE_MAX_CONSECUTIVE_SINGLE_FAIL:
                abort_reason = f"连续 {consecutive_fail} 个成员拉取异常，中止剩余成员"
                break
            continue
        consecutive_fail = 0
        member_ok += 1
        behavior_items = [x for x in (page.get("behavior_data") or []) if isinstance(x, dict)]
        # 2026-11-26 线上实测修正：窗口 [d0 0点, d0+1 0点] 返回 2 行——目标日
        # （stat_time=d0 0点）+ 边界次日（stat_time=d0+1 0点，内容是次日的数据）。
        # 旧行为把两行都归属 stat_date，末行把当日真实值覆盖成次日数据 = 整库
        # 错位一天（DB 中 06-12 存的实为 06-13 数据，已实锤）。只取目标日行。
        behavior_items = [x for x in behavior_items if x.get("stat_time") == start_ts]

        # ---------------- ④⑤ 解析 + 门店归属 + upsert ----------------
        for item in behavior_items:
            # 单成员单查：返回行即该成员数据（行内无 userid 字段），直接归属 uid
            fields = {
                "new_contact_cnt": _int_field(item, "new_contact_cnt"),
                "negative_feedback_cnt": _int_field(item, "negative_feedback_cnt"),
                "chat_cnt": _int_field(item, "chat_cnt"),
                "message_cnt": _int_field(item, "message_cnt"),
                "reply_percentage": _float_field(item, "reply_percentage"),
                "avg_reply_time": _int_opt_field(item, "avg_reply_time"),
                "store_dept_id": _resolve_store_dept(db, uid, dept_index, member_dept_cache),
            }
            # 单条 ON DUPLICATE KEY UPDATE（性能审查 P0-2.3/P2-8）：消灭并发双写
            # 撞 uk_stat_date_member 的 IntegrityError，且每行少一次 select 往返
            action = upsert_unique_row(
                db, WeComStatDaily,
                unique_fields={"stat_date": stat_date, "member_userid": uid},
                value_fields=fields,
                operator=OPERATOR,
            )
            tracker.add_total(1)
            tracker.log(OBJECT_STAT, f"{stat_date}:{uid}"[:64], action, ok=True)

    if abort_reason:
        tracker.log(OBJECT_STAT, "*", "skip", ok=False, error_msg=abort_reason)
        logger.warning("统计同步熔断中止 task_id=%s：%s", task_id, abort_reason)

    tracker.commit()

    # ---------------- 任务收尾（按成员成败判定） ----------------
    gone_note = f"，跳过离职/不可见成员 {skipped_gone}" if skipped_gone else ""
    abort_note = f"；{abort_reason}" if abort_reason else ""
    if member_fail == 0:
        status = "success"
        remark = f"统计日 {stat_date}：白名单 {len(whitelist)} 成员逐个单查完成{gone_note}"
    elif member_ok > 0:
        status = "partial"
        remark = (
            f"统计日 {stat_date}：部分成员拉取失败（partial，失败 {member_fail}/"
            f"{len(whitelist)}），可重跑覆盖补齐{gone_note}{abort_note}"
        )
    else:
        status = "failed"
        remark = f"统计日 {stat_date}：全部成员拉取失败{gone_note}{abort_note}"
    if not finalize:
        # 多日回看的非末日：不落任务状态，行级日志/计数已在上方 commit
        logger.info(
            "统计同步单日完成（未收尾）task_id=%s stat_date=%s status=%s",
            task_id, stat_date, status,
        )
        return status
    task = tracker.task
    task.end_time = datetime.now()
    task.status = status
    task.remark = remark[:255]
    db.add(task)
    db.commit()
    logger.info(
        "统计同步结束 task_id=%s stat_date=%s status=%s total=%s success=%s fail=%s",
        task_id, stat_date, task.status, task.total, task.success, task.fail,
    )
    return task.status


# ---------------------------------------------------------------------------
# 窗口化历史回填（92132 成员统计专用）
# ---------------------------------------------------------------------------
# 2026-11-26 线上实测：单成员多日窗口（如 5 天）返回逐日分行（行内 stat_time=
# 当日 0 点，窗口边界日也返回），而非此前设计假设的「截至 end 的快照聚合」。
# → 一次调用即可拿 30 天（闭区间上限，600018 实测），逐成员调用次数从「天数」
#   降为「⌈天数/30⌉」：167 天回填 ≈63 万次调用（18 小时级）→ ≈2.3 万次（半小时级）。
# 注意：92133 群统计（groupchat_statistic）多日窗口仍是快照口径，不适用本优化。
STAT_RANGE_CHUNK_DAYS = 30
# 成员间并发在途数（出站速率由 client 的共享 pacer 统一收敛 10 QPS，本值仅
# 放大在途以吃满配额；Runner 侧 member 回填 RateLimiter 并发同步为 10）
STAT_RANGE_CONCURRENCY = 10


async def run_stats_range_sync(
    db: Session, client: Any, task_id: int,
    start_date: date, end_date: date,
    tracker: Optional[_TaskTracker] = None,
) -> str:
    """窗口化成员统计历史回填（阻塞至完成）。返回任务最终状态。

    - 逐成员 × 30 天窗口分片调用 get_user_behavior_data；行按行内 stat_time
      归日落库，只接受 [chunk_start, 接受末日] 内的行（窗口边界日 =
      下一分片首日，丢弃防重复）；末片钳到 end_date
    - 成员间并发（STAT_RANGE_CONCURRENCY 在途）+ 成员级失败隔离：单个成员失败
      跳过该成员剩余分片（已写入分片保留，幂等重跑补齐）；失败成员 ≥3 或
      auth_error → 中止剩余成员；离职/不可见 60111 跳过不计失败——
      收口口径与 run_stats_sync 一致（「连续」在并发下收敛为失败成员数阈值）
    - 覆盖式 upsert 幂等，中断重跑即续；落库为分片内批量 upsert（单语句多值），
      任务计数单位 = 成员×分片（total=success=成功分片数），落库行数经
      wecom_stat_daily 可查
    """
    tracker = tracker or _TaskTracker(db, task_id)
    logger.info(
        "统计窗口回填开始 task_id=%s range=%s~%s chunk=%s天",
        task_id, start_date, end_date, STAT_RANGE_CHUNK_DAYS,
    )

    # ---------------- ① 成员白名单 ----------------
    try:
        follow_users: List[Dict[str, Any]] = await call_with_retry(client.get_follow_user_list)
    except WeComApiError as exc:
        _task_failed(db, task_id, *_error_of(exc))
        return "failed"
    except Exception as exc:  # noqa: BLE001
        logger.exception("统计窗口回填白名单拉取异常 task_id=%s", task_id)
        _task_failed(db, task_id, *_error_of(exc))
        return "failed"

    whitelist: List[str] = [str(u.get("userid")) for u in follow_users if u.get("userid")]
    if not whitelist:
        task = tracker.task
        task.end_time = datetime.now()
        task.status = "success"
        task.remark = "客户联系成员白名单为空（未配置可见范围或无成员开通权限）"
        db.add(task)
        db.commit()
        logger.info("统计窗口回填结束（白名单为空）task_id=%s", task_id)
        return "success"

    # ---------------- ② 窗口分片（旧 → 新；30 天一片） ----------------
    chunks: List[date] = []
    cursor = start_date
    while cursor <= end_date:
        chunks.append(cursor)
        cursor += timedelta(days=STAT_RANGE_CHUNK_DAYS)

    def _chunk_window(chunk_start: date):
        """分片调用窗口（企微 600018 约束：[start,end] 闭区间跨度 ≤30 天，实测
        31 天闭区间即拒；end 为当日 0 点仍含当日行，返回首末对齐逐日行）。
        返回 (start_ts, end_ts, 接受末日)。中间片 30 天闭区间，末片钳到 end_date。"""
        last = min(chunk_start + timedelta(days=STAT_RANGE_CHUNK_DAYS - 1), end_date)
        start_ts = int(datetime.combine(chunk_start, datetime.min.time()).timestamp())
        end_ts = int(datetime.combine(last, datetime.min.time()).timestamp())
        return start_ts, end_ts, last

    dept_index = _load_dept_index(db)
    member_dept_cache: Dict[str, Optional[int]] = {}
    range_semaphore = asyncio.Semaphore(STAT_RANGE_CONCURRENCY)
    abort_reason: Optional[str] = None
    # 成员间并发处理（STAT_RANGE_CONCURRENCY 在途；出站速率仍由 client 的共享
    # pacer 收敛 10 QPS）：原串行循环只能 ~1 调用/s，并发后吃满配额。
    # 计数器仅在协程同步段变更（无 await），事件循环内天然互斥。
    member_ok = 0
    member_fail = 0
    skipped_gone = 0  # 离职/不在可见范围而跳过的成员数（良性，不计失败）
    abort_event = asyncio.Event()  # 失败成员 ≥ 阈值/鉴权失败 → 中止剩余成员

    async def _process_member(uid: str) -> None:
        nonlocal member_ok, member_fail, skipped_gone
        if abort_event.is_set():
            return
        async with range_semaphore:
            if abort_event.is_set():
                return
            chunk_failed = False
            gone = False
            for chunk_start in chunks:
                start_ts, end_ts, last_day = _chunk_window(chunk_start)
                try:
                    page = await call_with_retry(
                        lambda b=uid, s=start_ts, e=end_ts: client.get_user_behavior_data([b], s, e)
                    )
                except WeComApiError as exc:
                    code, msg = _error_of(exc)
                    if exc.member_gone:
                        skipped_gone += 1
                        tracker.log(OBJECT_STAT, uid, "skip", ok=True,
                                    error_code=code, error_msg=MEMBER_GONE_MSG)
                        logger.warning("统计回填成员 %s 已离职或不在应用可见范围（%s），跳过", uid, code)
                        gone = True
                        break
                    chunk_failed = True
                    tracker.log(OBJECT_STAT, f"{chunk_start}~{uid}"[:64], "skip", ok=False,
                                error_code=code, error_msg=msg)
                    logger.warning("统计回填成员 %s 分片 %s 拉取失败（%s）", uid, chunk_start, code)
                    if exc.error_type == "auth_error":
                        abort_event.set()
                    break
                except Exception as exc:  # noqa: BLE001
                    code, msg = _error_of(exc)
                    chunk_failed = True
                    logger.exception("统计回填成员 %s 分片 %s 拉取异常 task_id=%s", uid, chunk_start, task_id)
                    tracker.log(OBJECT_STAT, f"{chunk_start}~{uid}"[:64], "skip", ok=False,
                                error_code=code, error_msg=msg)
                    break
                # 分片内行聚合 → 单条批量 upsert（1 次 DB 往返/分片）；日志按分片记
                # （任务计数单位=成员×分片，行数经 wecom_stat_daily 可查）
                chunk_rows: List[Dict[str, object]] = []
                behavior_items = [x for x in (page.get("behavior_data") or []) if isinstance(x, dict)]
                for item in behavior_items:
                    st = item.get("stat_time")
                    try:
                        row_date = datetime.fromtimestamp(int(st)).date() if st else None
                    except (TypeError, ValueError, OSError, OverflowError):
                        row_date = None
                    if row_date is None or row_date < chunk_start or row_date > last_day:
                        continue  # 窗口边界日（下一分片首日）/无归属行丢弃
                    chunk_rows.append({
                        "stat_date": row_date,
                        "member_userid": uid,
                        "new_contact_cnt": _int_field(item, "new_contact_cnt"),
                        "negative_feedback_cnt": _int_field(item, "negative_feedback_cnt"),
                        "chat_cnt": _int_field(item, "chat_cnt"),
                        "message_cnt": _int_field(item, "message_cnt"),
                        "reply_percentage": _float_field(item, "reply_percentage"),
                        "avg_reply_time": _int_opt_field(item, "avg_reply_time"),
                        "store_dept_id": _resolve_store_dept(db, uid, dept_index, member_dept_cache),
                    })
                if chunk_rows:
                    upsert_unique_rows(
                        db, WeComStatDaily, chunk_rows,
                        ("stat_date", "member_userid"),
                        ("new_contact_cnt", "negative_feedback_cnt", "chat_cnt", "message_cnt",
                         "reply_percentage", "avg_reply_time", "store_dept_id"),
                        operator=OPERATOR,
                    )
                # 计数单位=分片（与日志一致）：成功分片 +1（0 行分片也是成功调用）
                tracker.add_total(1)
                tracker.log(OBJECT_STAT, f"{chunk_start}:{uid}"[:64], "window", ok=True)
            if gone:
                return
            if chunk_failed:
                member_fail += 1
                if member_fail >= DEGRADE_MAX_CONSECUTIVE_SINGLE_FAIL:
                    abort_event.set()  # 并发口径：失败成员数达阈值即中止剩余成员
            else:
                member_ok += 1

    await asyncio.gather(*[_process_member(uid) for uid in whitelist])

    if abort_event.is_set():
        abort_reason = "接口整体异常/鉴权失败，中止剩余成员（失败成员达阈值）"
        tracker.log(OBJECT_STAT, "*", "skip", ok=False, error_msg=abort_reason)
        logger.warning("统计窗口回填熔断中止 task_id=%s：%s", task_id, abort_reason)

    tracker.commit()

    # ---------------- 任务收尾（按成员成败判定） ----------------
    task = tracker.task
    task.end_time = datetime.now()
    gone_note = f"，跳过离职/不可见成员 {skipped_gone}" if skipped_gone else ""
    abort_note = f"；{abort_reason}" if abort_reason else ""
    if member_fail == 0:
        task.status = "success"
        remark = (
            f"成员统计窗口回填 {start_date}~{end_date}：白名单 {len(whitelist)} 成员 × "
            f"{len(chunks)} 窗口分片完成{gone_note}"
        )
    elif member_ok > 0:
        task.status = "partial"
        remark = (
            f"成员统计窗口回填 {start_date}~{end_date}：部分成员拉取失败（失败 "
            f"{member_fail}/{len(whitelist)}），重跑幂等补齐{gone_note}{abort_note}"
        )
    else:
        task.status = "failed"
        remark = f"成员统计窗口回填 {start_date}~{end_date}：全部成员拉取失败{gone_note}{abort_note}"
    task.remark = remark[:255]
    db.add(task)
    db.commit()
    logger.info(
        "统计窗口回填结束 task_id=%s range=%s~%s status=%s total=%s success=%s fail=%s",
        task_id, start_date, end_date, task.status, task.total, task.success, task.fail,
    )
    return task.status
