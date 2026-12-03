# -*- coding: utf-8 -*-
"""客户群数据日统计同步（92133，group_stat_design §5）。

流程（run_group_stat_sync，完全镜像 W8 run_stats_sync 成熟模式）：
① get_follow_user_list → 群主白名单（与 92132 成员统计同源；群主 ⊆ 白名单）。
   失败 → 任务 failed。
② 白名单按 ≤100 群主分批（GROUP_OWNER_LIMIT；81017 规避同群列表口径）。
③ 逐批调 groupchat_statistic(batch, 统计日 0 点)；批内带 offset 分页循环直到
   next_offset 为 None（归一后 None == 取完）。stat_date 可指定历史日期补拉
   （覆盖式 upsert 幂等）；默认统计日 = 今天 - 1 天（**T-1 坑位**：92133 按
   群主聚合拉不到当日数据）。
④ 群主级失败隔离：整批失败 → call_members_with_degrade 二分降级到单群主，
   只跳过真正失败的群主；群主已离职/不在可见范围（60111 类）→ 跳过且不计失败。
⑤ 门店解析：群主 → 归属部门 → 沿 parent_id 上溯首个 is_store=1 部门（复用
   stats.py 的 _load_dept_index/_resolve_store_dept，import 不复制）。
⑥ upsert wecom_group_stat_daily（(stat_date, owner_userid) 唯一）——存在则
   diff 更新、无变化记 skip（逐行日志同 W8）。
⑦ 收尾状态判定按**批次**成败（batch_ok/batch_fail），不能按落库行数——
   成功批次可能 0 行（某群主当日无群数据时企微不返回该群主行，空行是正常
   现象，不落 0 行；W8 踩过的坑）：0 失败 = success、部分 = partial（可重跑
   覆盖补齐）、全失败 = failed。
⑧ 对象日志 object_type = "stat_group"，object_key = f"{stat_date}:{owner}"[:64]。

statistic_group_by_day 不接（设计 §2.2）：每群唯一群主，按群主求和即全局
日汇总，省一半调用。

回填（T5 stats-backfill）复用本函数逐日调用；tracker 可注入（count_task=False
的行级 tracker 由总账回填传入，避免双计数，见 app/sync/stats_backfill.py）。
"""
import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models import WeComGroupStatDaily
from app.sync.contacts import _TaskTracker, _error_of
from app.sync.retry import MEMBER_GONE_MSG, call_members_with_degrade, call_with_retry
from app.sync.task_status import final_task_status
# 门店上溯解析器复用 W8 实现（设计 §5 明确：import 不复制，口径全系统一致）
from app.sync.stats import _int_field, _load_dept_index, _resolve_store_dept, _task_failed
from app.sync.upsert import upsert_unique_row
from wecom_client.contacts import WeComApiError, sanitize_errmsg
from wecom_client.groupchat import GROUP_OWNER_LIMIT

logger = logging.getLogger("wecom.sync.group_stats")

OBJECT_STAT_GROUP = "stat_group"

OPERATOR = "admin"

# 分页保险丝：单批最大分页拉取次数（total 上万时防止 next_offset 异常导致死循环）
GROUP_STAT_MAX_PAGES = 1000


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
async def run_group_stat_sync(
    db: Session,
    client: Any,
    task_id: int,
    stat_date: Optional[date] = None,
    tracker: Optional[_TaskTracker] = None,
) -> str:
    """执行客户群数据日统计同步（阻塞至完成）。返回任务最终状态。

    - client：GroupChatClient 或任意实现 get_follow_user_list /
      groupchat_statistic 的可 mock 对象
    - stat_date：统计日（默认今日 - 1 天，**T-1 口径**；指定历史日期用于
      补拉——覆盖式 upsert 幂等）
    - tracker：可选任务计数器注入（回填总账传 count_task=False 的行级
      tracker，避免与日级计数双计数；默认自建）
    - 白名单失败 → 任务 failed；单批失败 → 记日志继续（partial 兜底）
    """
    tracker = tracker or _TaskTracker(db, task_id)
    stat_date = stat_date or (date.today() - timedelta(days=1))
    logger.info("客户群统计同步开始 task_id=%s stat_date=%s", task_id, stat_date)

    # ---------------- ① 群主白名单（与成员统计同源） ----------------
    try:
        follow_users: List[Dict[str, Any]] = await call_with_retry(client.get_follow_user_list)
    except WeComApiError as exc:
        _task_failed(db, task_id, *_error_of(exc))
        return "failed"
    except Exception as exc:  # noqa: BLE001
        logger.exception("客户群统计同步白名单拉取异常 task_id=%s", task_id)
        _task_failed(db, task_id, *_error_of(exc))
        return "failed"

    whitelist: List[str] = [str(u.get("userid")) for u in follow_users if u.get("userid")]
    if not whitelist:
        task = tracker.task
        task.end_time = datetime.now()
        task.status = "success"
        task.remark = "客户联系成员白名单为空（群主白名单同源，未配置可见范围或无成员开通权限）"
        db.add(task)
        db.commit()
        logger.info("客户群统计同步结束（白名单为空）task_id=%s", task_id)
        return "success"

    # ---------------- ②③ 分批拉取统计日窗口 ----------------
    # 逐日窗口（begin=end=统计日 0 点，跨度 1 天满足 ≤30 天约束）；
    # day_end 不传 → 官方默认同 begin 取一天（回填/例行同口径，设计 §7.1）
    begin_ts = int(datetime.combine(stat_date, datetime.min.time()).timestamp())

    dept_index = _load_dept_index(db)
    owner_dept_cache: Dict[str, Optional[int]] = {}
    # 批次级成败计数（状态判定用：部分「批次」失败 → partial；不能按落库行数
    # 判定——成功批次也可能 0 行（群主当日无群数据，企微不返回该群主行），
    # 否则会把「单批失败 + 其余批 0 行」误判为 failed，W8 踩过的坑）
    batch_ok = 0
    batch_fail = 0
    batch_count = 0
    upserted = 0

    async def _fetch_stat(sub: List[str]) -> List[Dict[str, Any]]:
        """群主子集 → 统计日全量统计行（offset 分页循环由本闭包完成）。"""
        collected: List[Dict[str, Any]] = []
        offset = 0
        for _page in range(GROUP_STAT_MAX_PAGES):
            page = await call_with_retry(
                lambda o=offset: client.groupchat_statistic(sub, begin_ts, offset=o)
            )
            collected.extend(page.get("items") or [])
            next_offset = page.get("next_offset")
            if next_offset is None:
                return collected
            offset = int(next_offset)
        logger.warning(
            "客户群统计分页超过保险丝上限 task_id=%s batch_size=%s，按已取数据继续",
            task_id, len(sub),
        )
        return collected

    skipped_gone = 0  # 离职/不在可见范围而跳过的群主数（良性，不计失败）
    for i in range(0, len(whitelist), GROUP_OWNER_LIMIT):
        batch = whitelist[i:i + GROUP_OWNER_LIMIT]
        batch_count += 1
        batch_key = f"batch{batch_count}:{batch[0]}"
        try:
            # 整批失败 → 二分降级：只跳过真正失败的群主，同批其余群主照常落库
            stat_items, failed = await call_members_with_degrade(batch, _fetch_stat)
        except WeComApiError as exc:
            # 鉴权类错误 / 熔断（接口整体异常）：整批跳过（partial 兜底）
            code, msg = _error_of(exc)
            batch_fail += 1
            tracker.log(OBJECT_STAT_GROUP, batch_key, "skip", ok=False,
                        error_code=code, error_msg=msg)
            logger.warning("客户群统计批次 %s 拉取失败，跳过该批（partial 兜底）", batch_key)
            continue
        except Exception as exc:  # noqa: BLE001
            code, msg = _error_of(exc)
            batch_fail += 1
            logger.exception("客户群统计批次拉取异常 task_id=%s batch=%s", task_id, len(batch))
            tracker.log(OBJECT_STAT_GROUP, batch_key, "skip", ok=False, error_code=code, error_msg=msg)
            continue
        for uid, exc in failed.items():
            code, msg = _error_of(exc)
            if exc.member_gone:
                skipped_gone += 1
                tracker.log(OBJECT_STAT_GROUP, uid, "skip", ok=True,
                            error_code=code, error_msg=MEMBER_GONE_MSG)
                logger.warning("客户群统计群主 %s 已离职或不在应用可见范围（%s），跳过", uid, code)
            else:
                tracker.log(OBJECT_STAT_GROUP, uid, "skip", ok=False, error_code=code, error_msg=msg)
                logger.warning("客户群统计群主 %s 数据拉取失败（%s），跳过该群主", uid, code)
        if failed and not all(exc.member_gone for exc in failed.values()):
            batch_fail += 1
        batch_ok += 1

        # ---------------- ④⑤⑥ 逐群主解析 + 门店归属 + upsert ----------------
        for item in stat_items:
            owner = str(item.get("owner") or "").strip()
            if not owner:
                continue
            data = item.get("data")
            if not isinstance(data, dict):
                data = {}
            fields = {
                "new_chat_cnt": _int_field(data, "new_chat_cnt"),
                "chat_total": _int_field(data, "chat_total"),
                "chat_has_msg": _int_field(data, "chat_has_msg"),
                "new_member_cnt": _int_field(data, "new_member_cnt"),
                "member_total": _int_field(data, "member_total"),
                "member_has_msg": _int_field(data, "member_has_msg"),
                "msg_total": _int_field(data, "msg_total"),
                # 仅教培行业返回；缺失/非数字容错 → 0（设计 §2.1）
                "migrate_trainee_chat_cnt": _int_field(data, "migrate_trainee_chat_cnt"),
                "store_dept_id": _resolve_store_dept(db, owner, dept_index, owner_dept_cache),
            }
            # 单条 ON DUPLICATE KEY UPDATE（性能审查 P0-2.3/P2-8）：消灭并发双写
            # 撞 uk_gsd_date_owner 的 IntegrityError，且每行少一次 select 往返
            action = upsert_unique_row(
                db, WeComGroupStatDaily,
                unique_fields={"stat_date": stat_date, "owner_userid": owner},
                value_fields=fields,
                operator=OPERATOR,
            )
            upserted += 1
            tracker.add_total(1)
            tracker.log(OBJECT_STAT_GROUP, f"{stat_date}:{owner}"[:64], action, ok=True)

    tracker.commit()

    # ---------------- 任务收尾（按批次成败判定，不按落库行数） ----------------
    task = tracker.task
    task.end_time = datetime.now()
    gone_note = f"，跳过离职/不可见群主 {skipped_gone}" if skipped_gone else ""
    # V1.05 FR-OPS-002：按批次成败统一阈值分档（total=批次数）
    task.status = final_task_status(batch_count, batch_ok, batch_fail)
    if batch_fail == 0:
        remark = (
            f"统计日 {stat_date}：白名单 {len(whitelist)} 群主分 {batch_count} 批，"
            f"落库 {upserted} 行（企微仅返回有数据的群主，空行为正常现象）{gone_note}"
        )
    elif task.status == "partial":
        remark = f"统计日 {stat_date}：部分批次拉取失败（partial），可重跑覆盖补齐{gone_note}"
    else:
        remark = f"统计日 {stat_date}：批次拉取失败超阈值判失败{gone_note}"
    task.remark = sanitize_errmsg(remark, limit=255)
    db.add(task)
    db.commit()
    logger.info(
        "客户群统计同步结束 task_id=%s stat_date=%s status=%s batches=%s/%s rows=%s",
        task_id, stat_date, task.status, batch_ok, batch_fail, upserted,
    )
    return task.status
