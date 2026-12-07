# -*- coding: utf-8 -*-
"""成员操作日志同步（企微 100178，OPER_LOG_tech_2026-11-27.md §4）。

流程（run_member_oper_log_sync）：
① 成员快照刷新（独立表 wecom_member_oper_log_member，失败仅 warning 不阻断）
② T-1 切 12 片（2h）× Semaphore(SCRM_OPERLOG_CONCURRENCY, 默认 4) 并发拉取 +
   cursor 翻页至 has_more=0（出站速率由 client 共享 pacer 收敛，限频 600 次/分钟
   余量充足；限频/网络类错误经 call_with_retry 指数退避重试）
③ 行归一化（time→oper_time/oper_date、userid、oper_type、payload 键排序 JSON）
   + detail_hash 幂等键 → 批量 upsert 明细表（重复拉取/补拉/重跑安全可重入）
④ 日汇总重算：DELETE 目标日 + INSERT GROUP BY (userid, oper_type)（看板聚合
   唯一数据源，明细表仅补拉追溯用）
⑤ 预警评估（独立 try/except，异常只记日志不反噬任务）：契约 4 条操作域规则
   R_DEL_MEMBER / R_DEL_COMPANY / R_NEW_DEVICE / R_DEVICE_LOCK

口径：
- target_date 默认昨日（cron 04:00 在 02:00 通讯录同步之后）；指定历史日期 =
  手动补拉，任意次均安全（幂等 upsert + 日汇总整日重算）
- 接口约束（100178）：跨度 ≤7 天、回溯 ≤180 天、limit ≤400/页、限频 600 次/分钟
- 任务计数（D2 §4.1）：total=拉取行数、success=upsert 行数、fail=失败片数，
  失败片记入 remark；状态 = fail>0 ? failed : success（重跑即可补齐）
- op_type 枚举映射见 app/oper_types.py（企微 100178 官方 18 种枚举），detail
  的每个 item 均带 oper_type_name 中文名，不再出现「类型 N」
"""
import asyncio
import hashlib
import json
import logging
import os
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.calibers import ADD_WAY_TRANSFER
from app.models import (
    WeComCustomerFollow,
    WeComFollowLossEvent,
    WeComMemberOperLog,
    WeComMemberOperLogDaily,
    WeComMemberOperLogMember,
    WeComOperLogAlert,
    WeComSyncLog,
    WeComSyncTask,
)
from app.oper_types import (
    ALERTED_OPER_TYPES,
    OPER_TYPE_DEL_CUSTOMER,
    OPER_TYPE_DEVICE_LOCK,
    OPER_TYPE_NEW_DEVICE,
    oper_type_name,
)
from app.sync.retry import call_with_retry
from app.sync.task_status import final_task_status
from app.sync.upsert import upsert_unique_row, upsert_unique_rows
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.sync.member_oper_log")

OBJECT_OPER_LOG = "member_oper_log"

# 片级并发（env 可调；出站速率仍由共享 pacer 收敛，600 次/分钟限频下
# 12 片 × 每片几页远低于阈值）
OPERLOG_CONCURRENCY = int(os.getenv("SCRM_OPERLOG_CONCURRENCY", "4"))
OPERLOG_PAGE_LIMIT = 400          # 接口上限（wecom_client.oper_log 再钳制一次）
OPERLOG_SLICE_HOURS = 2           # T-1 切 12 片
OPERLOG_LOOKBACK_MAX = 180        # 回溯上限（天，100178 接口约束）

# 快照部门成员拉取并发（env 可调；出站速率由共享 pacer 收敛）
SNAPSHOT_CONCURRENCY = int(os.getenv("SCRM_OPERLOG_SNAPSHOT_CONCURRENCY", "5"))

# 快照「每日一次」缓存（进程级，单实例部署）：快照口径是「当前成员状态」，
# 同一天内多次任务（手动补拉/回填）重复刷新 800+ 部门纯属无效调用——
# 实证单日任务 ~200s 中快照占 ~80%。每天首个任务刷新一次，其余跳过；
# 刷新失败不写缓存（下次任务自动重试）。服务重启清零，无副作用。
_snapshot_done_on: Optional[date] = None

# ---------------------------------------------------------------------------
# 预警规则（ALERT_BOARD_CONTRACT.md 第一节，2026-12-04 起为唯一权威定义）
# 旧 R2（单成员单日同类型）/ R3（单类型全司单日总量）已按契约**整体取消**，
# 评估引擎只产出下面 4 条操作域规则；oper_type=1（添加客户）与一切低频类型
# （改昵称/封禁登录/换手机号/换绑微信/邀请/应用变更/解锁设备…）一律不预警。
# ---------------------------------------------------------------------------
ALERT_RULE_SENTINEL_USER = "__company__"   # 全公司口径（规则 2/5）的 userid 哨兵值

RULE_DEL_MEMBER = "R_DEL_MEMBER"       # 规则 1：员工主动删除客户 · 单员工（high）
RULE_DEL_COMPANY = "R_DEL_COMPANY"     # 规则 2：员工主动删除客户 · 全司（high）
RULE_NEW_DEVICE = "R_NEW_DEVICE"       # 规则 4：新设备登录 · 单员工（low）
RULE_DEVICE_LOCK = "R_DEVICE_LOCK"     # 规则 5：锁定设备 · 全司（low）

# rule_code → rule_key（跨三张表统一标识，前端卡片墙按它分组）
RULE_KEYS = {
    RULE_DEL_MEMBER: "staff_del_customer_member",
    RULE_DEL_COMPANY: "staff_del_customer_company",
    RULE_NEW_DEVICE: "new_device_login",
    RULE_DEVICE_LOCK: "device_lock_company",
}

# 阈值（env 可调；语义一律是「> 阈值」即 >= 阈值+1）
ALERT_DEL_MEMBER_DAILY_DEFAULT = 10     # 规则 1：单员工单日真实删除 >10
ALERT_DEL_COMPANY_DAILY_DEFAULT = 50    # 规则 2：全司单日真实删除 >50
ALERT_NEW_DEVICE_DAILY_DEFAULT = 3      # 规则 4：单员工单日新设备登录 >3
ALERT_DEVICE_LOCK_USERS_DEFAULT = 10    # 规则 5：单日锁定设备涉及员工 >10 人

# 兜底路径（loss_event 无数据的历史日期）：全司当日 201/202 接手量 >= 删除量 × 0.8
# → suspect_transfer=true，命中值按 0 计（不产生预警记录，仅日志）
SUSPECT_TRANSFER_RATIO_DEFAULT = 0.8

# detail.items 明细条数上限（规则 2 全司口径可能涉及上百成员，防止 Text 膨胀）
DETAIL_ITEMS_LIMIT = 100
# wecom_customer_follow（62 万行）in_() 分批大小，避免超长 SQL / 索引失效
_FOLLOW_IN_CHUNK = 500

# ⚠️ 以下两个常量已随 R2/R3 取消而废弃：评估引擎不再使用，
# app/routers/oper_log.py 的只读展示也已改用上面 4 条新规则常量（无引用）。
# 仅为兼容 docs/ALERT_BOARD_RULES_2026-12-04.md 的废弃说明与外部脚本而保留，
# 不得再用于任何阈值判定。
ALERT_MEMBER_DAILY_DEFAULT = 3
ALERT_TYPE_DAILY_DEFAULT = 50


def _threshold(env_key: str, default: int) -> int:
    try:
        return int(os.getenv(env_key, str(default)))
    except (TypeError, ValueError):
        return default


def _ratio(env_key: str, default: float) -> float:
    try:
        return float(os.getenv(env_key, str(default)))
    except (TypeError, ValueError):
        return default


def _detail_hash(userid: str, time_key: str, oper_type: int, payload_json: str) -> str:
    """幂等键：md5(userid|time|oper_type|payload 排序 JSON)。"""
    raw = f"{userid}|{time_key}|{oper_type}|{payload_json}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _normalize_row(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """行归一化：time→oper_time/oper_date、userid、oper_type、payload 键排序 JSON。

    缺 userid 或 time 的行丢弃并计数（真实返回结构联调后按需放宽键名兼容）。
    """
    userid = str(item.get("userid") or item.get("op_userid") or "").strip()
    raw_time = item.get("time") if item.get("time") is not None else item.get("oper_time")
    if not userid or raw_time is None:
        return None
    try:
        oper_time = datetime.fromtimestamp(int(raw_time))
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    try:
        oper_type = int(item.get("oper_type") if item.get("oper_type") is not None
                        else item.get("op_type") or 0)
    except (TypeError, ValueError):
        oper_type = 0
    payload_json = json.dumps(item, sort_keys=True, ensure_ascii=False)
    return {
        "oper_time": oper_time,
        "oper_date": oper_time.date(),
        "userid": userid,
        "oper_type": oper_type,
        "payload": payload_json,
        "detail_hash": _detail_hash(userid, str(int(raw_time)), oper_type, payload_json),
    }


async def _pull_slice(client, start_ts: int, end_ts: int) -> List[Dict[str, Any]]:
    """拉取一个时间片：cursor 翻页至 has_more=0，返回原始行列表。"""
    rows: List[Dict[str, Any]] = []
    cursor = ""
    while True:
        data = await call_with_retry(
            lambda c=cursor: client.get_member_oper_log(
                start_ts, end_ts, cursor=c, limit=OPERLOG_PAGE_LIMIT
            )
        )
        rows.extend(data.get("op_list") or [])
        if not data.get("has_more"):
            return rows
        cursor = data.get("next_cursor") or ""
        if not cursor:
            return rows


async def _refresh_member_snapshot(db: Session, client, today: date) -> str:
    """独立成员快照全量刷新（department/list + user/simplelist 去重 upsert）。

    部门成员拉取并发化（Semaphore SNAPSHOT_CONCURRENCY，默认 5）：全库 800+
    部门串行调用是同步耗时主项（实测单日任务 ~200s 中占 ~80%）；API 出站
    速率仍由共享 pacer（10 QPS）收敛，DB upsert 保持 gather 之后串行执行，
    与 12 片并发拉取同一并发模式。任何部门失败视为整体失败（与原串行语义
    一致），失败仅 warning 不阻断同步任务；返回 "ok"/"failed"。
    """
    try:
        departments = await client.list_departments()
        dept_name_map = {d.get("id"): (d.get("name") or "") for d in departments if d.get("id")}
        dept_ids = [int(d["id"]) for d in departments if d.get("id") is not None]
        sem = asyncio.Semaphore(SNAPSHOT_CONCURRENCY)

        async def _fetch_dept(dept_id: int):
            async with sem:
                return dept_id, await client.list_dept_user_simple(dept_id)

        # return_exceptions=True：与原串行语义一致——任一部门异常即整体失败，
        # 不让单个异常打断其余部门请求（全部收齐后统一判定）
        results = await asyncio.gather(
            *[_fetch_dept(i) for i in dept_ids], return_exceptions=True
        )
        members: Dict[str, Dict[str, Any]] = {}
        for result in results:
            if isinstance(result, BaseException):
                raise result
            dept_id, users = result
            for u in users:
                uid = str(u.get("userid") or "").strip()
                if not uid:
                    continue
                entry = members.setdefault(uid, {"name": "", "depts": set()})
                if u.get("name") and not entry["name"]:
                    entry["name"] = str(u.get("name"))
                entry["depts"].add(dept_name_map.get(dept_id, ""))
        for uid, info in members.items():
            upsert_unique_row(
                db,
                WeComMemberOperLogMember,
                {"userid": uid},
                {
                    "name": info["name"] or None,
                    "dept_names": "、".join(sorted(x for x in info["depts"] if x)) or None,
                    "sync_date": today,
                },
            )
        db.commit()
        return "ok"
    except Exception as exc:  # noqa: BLE001  快照失败不阻断
        db.rollback()
        logger.warning("成员快照刷新失败（不阻断操作日志同步）：%s", type(exc).__name__)
        return "failed"


async def run_member_oper_log_sync(
    db: Session, client, task_id: int, target_date: Optional[date] = None
) -> str:
    """成员操作日志同步主流程（async，由 runner._execute 分发）。

    target_date：None → 昨日（cron）；指定 → 手动补拉该日（幂等，任意次安全）。
    返回任务状态 "success" | "failed"。
    """
    task = db.get(WeComSyncTask, task_id)
    if task is None:
        raise RuntimeError(f"同步任务 #{task_id} 不存在")

    if target_date is None:
        target_date = date.today() - timedelta(days=1)
    lookback_days = (date.today() - target_date).days
    if lookback_days > OPERLOG_LOOKBACK_MAX or lookback_days < 0:
        task.end_time = datetime.now()
        task.status = "failed"
        task.remark = f"[RANGE] 补拉日期 {target_date} 超出回溯上限 {OPERLOG_LOOKBACK_MAX} 天"
        db.add(task)
        db.commit()
        logger.error("操作日志任务 #%s %s", task_id, task.remark)
        return "failed"

    # ① 成员快照刷新（独立 try，失败仅记 remark）——每日仅首个任务执行
    # （同日后续任务跳过：快照是「当前状态」口径，回填/补拉无需每日重复刷）
    global _snapshot_done_on
    if _snapshot_done_on == date.today():
        snapshot_status = "skipped"  # 当日已刷新过，直接复用
        logger.info("成员快照当日已刷新，跳过（date=%s）", date.today())
    else:
        snapshot_status = await _refresh_member_snapshot(db, client, date.today())
        if snapshot_status == "ok":
            _snapshot_done_on = date.today()

    # ② 12 片并发拉取（DB 写全部收口在 gather 之后串行执行，避免 Session 并发）
    day_start = int(datetime.combine(target_date, datetime.min.time()).timestamp())
    slice_count = 24 // OPERLOG_SLICE_HOURS
    slice_rows: List[List[Dict[str, Any]]] = [None] * slice_count  # type: ignore[list-item]
    slice_errors: List[Optional[str]] = [None] * slice_count
    semaphore = asyncio.Semaphore(OPERLOG_CONCURRENCY)

    async def _pull(index: int) -> None:
        start_ts = day_start + index * OPERLOG_SLICE_HOURS * 3600
        end_ts = start_ts + OPERLOG_SLICE_HOURS * 3600
        try:
            async with semaphore:
                rows = await _pull_slice(client, start_ts, end_ts)
            slice_rows[index] = rows
            slice_errors[index] = None
        except WeComApiError as exc:
            slice_rows[index] = []
            slice_errors[index] = (
                f"{exc.errcode if exc.errcode is not None else 'WECOM'}: {exc.errmsg or ''}"
            )
        except Exception as exc:  # noqa: BLE001
            slice_rows[index] = []
            slice_errors[index] = f"INTERNAL: {type(exc).__name__}"
            logger.exception("操作日志分片 %s 拉取异常 task_id=%s", index, task_id)

    await asyncio.gather(*[_pull(i) for i in range(slice_count)])

    # ③ 行归一化 + 去重 + 批量 upsert（明细表 detail_hash 幂等）
    normalized: Dict[str, Dict[str, Any]] = {}
    dropped = 0
    for rows in slice_rows:
        for item in rows:
            row = _normalize_row(item)
            if row is None:
                dropped += 1
                continue
            normalized.setdefault(row["detail_hash"], row)  # 片间重叠/接口重复行去重
    total_pulled = sum(len(r) for r in slice_rows)
    upserted = 0
    if normalized:
        upserted = upsert_unique_rows(
            db,
            WeComMemberOperLog,
            list(normalized.values()),
            unique_keys=["detail_hash"],
            value_keys=["oper_time", "oper_date", "userid", "oper_type", "payload"],
        )

    # ④ 日汇总重算（DELETE 目标日 + INSERT GROUP BY；数据源=明细表）
    db.execute(
        delete(WeComMemberOperLogDaily).where(WeComMemberOperLogDaily.oper_date == target_date)
    )
    agg_rows = db.execute(
        select(
            WeComMemberOperLog.userid,
            WeComMemberOperLog.oper_type,
            func.count().label("cnt"),
        )
        .where(WeComMemberOperLog.oper_date == target_date)
        .group_by(WeComMemberOperLog.userid, WeComMemberOperLog.oper_type)
    ).all()
    if agg_rows:
        db.add_all([
            WeComMemberOperLogDaily(
                oper_date=target_date,
                userid=row.userid,
                oper_type=row.oper_type,
                cnt=int(row.cnt),
            )
            for row in agg_rows
        ])
    db.commit()

    # ⑤ 预警评估（独立 try/except，不反噬任务）
    alert_note = ""
    try:
        alert_note = _evaluate_oper_log_alerts(db, target_date)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("操作日志预警评估异常 task_id=%s（不影响同步结果）", task_id)
        alert_note = "；预警评估异常"

    # ⑤-2 流失原因判定（0025）：本轮拉到 oper_type=2 删除日志后重判近 7 天解除事件
    # （员工删除客户需删除日志到齐才能判定）。独立 try/except，不反噬任务。
    try:
        from app.loss_classify import run_classify_pending

        run_classify_pending(db)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("流失原因判定异常 task_id=%s（不影响同步结果）", task_id)

    # 失败片 → 对象级日志（每片一条，便于任务台账定位）
    slice_fails = [(i, err) for i, err in enumerate(slice_errors) if err]
    for index, err in slice_fails:
        db.add(
            WeComSyncLog(
                sync_task_id=task_id,
                object_type=OBJECT_OPER_LOG,
                object_key=f"slice_{index:02d}"[:64],
                action="skip",
                status=0,
                error_code=err.split(":", 1)[0][:32],
                error_msg=sanitize_errmsg(err.split(":", 1)[1] if ":" in err else err, limit=255),
                sync_time=datetime.now(),
            )
        )
        db.commit()

    # 收尾：任务计数（total=拉取行数 / success=upsert 行数 / fail=失败片数，D2 §4.1）
    task = db.get(WeComSyncTask, task_id)
    task.total = total_pulled
    task.success = upserted
    task.fail = len(slice_fails)
    task.end_time = datetime.now()
    remark_parts = [
        f"date={target_date} slices={24 // OPERLOG_SLICE_HOURS} pulled={total_pulled}"
        f" upserted={upserted} dropped={dropped}"
    ]
    if slice_fails:
        remark_parts.append("失败片:" + ",".join(f"#{i}" for i, _ in slice_fails))
    if snapshot_status not in ("ok", "skipped"):
        remark_parts.append("成员快照刷新失败")
    if dropped:
        remark_parts.append(f"缺键行丢弃 {dropped}")
    remark_parts.append(alert_note.strip("；"))
    task.remark = sanitize_errmsg("；".join(x for x in remark_parts if x), limit=255)
    # V1.05 FR-OPS-002：统一阈值分档（fail=失败片数）
    # 日批缺口不自愈（次日只拉 [T-2,T-1]）：沿用原「有失败片即 failed」口径
    task.status = final_task_status(total_pulled, upserted, len(slice_fails),
                                    any_fail_failed=True)
    db.add(task)
    db.commit()
    logger.info(
        "操作日志同步完成 task_id=%s date=%s pulled=%s upserted=%s fail_slices=%s status=%s",
        task_id, target_date, total_pulled, upserted, len(slice_fails), task.status,
    )
    return task.status


def _day_bounds(target_date: date) -> Tuple[datetime, datetime]:
    """目标日的 [00:00, 次日 00:00) 半开区间（loss_time / add_time 比较用）。"""
    start = datetime.combine(target_date, datetime.min.time())
    return start, start + timedelta(days=1)


def _chunked(seq: List[str], size: int):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _transfer_counts(
    db: Session, target_date: date, userids: List[str]
) -> Tuple[Dict[str, int], bool]:
    """规则 1/2 的交接数（精确路径）：逐条 loss_event 判断客户是否被**其他成员**
    以 add_way∈{201,202} 且 status=1 有效持有（与 app/routers/stats.py 的
    `_is_handover` 同口径，常量取 app.calibers.ADD_WAY_TRANSFER）。

    返回 (userid → 交接数, 该日 loss_event 是否有数据)。
    - 「该日 loss_event 无数据」（11-25 之前的历史日期，官方无明细接口）→
      has_loss_data=False，调用方走兜底路径（suspect_transfer 判定）。
    - 批量 in_() 查询：loss_event 按日 + 成员一次性取，follow 按 external_userid
      分批（500/批）一次性取，**无 N+1 循环查询**。
    """
    day_start, day_end = _day_bounds(target_date)
    has_loss_data = bool(
        db.execute(
            select(func.count())
            .select_from(WeComFollowLossEvent)
            .where(
                WeComFollowLossEvent.loss_time >= day_start,
                WeComFollowLossEvent.loss_time < day_end,
            )
        ).scalar()
    )
    if not has_loss_data or not userids:
        return {}, has_loss_data

    loss_rows = db.execute(
        select(
            WeComFollowLossEvent.wecom_userid,
            WeComFollowLossEvent.external_userid,
        ).where(
            WeComFollowLossEvent.loss_time >= day_start,
            WeComFollowLossEvent.loss_time < day_end,
            WeComFollowLossEvent.wecom_userid.in_(userids),
        )
    ).all()
    if not loss_rows:
        return {}, True

    ext_ids = sorted({str(r.external_userid) for r in loss_rows if r.external_userid})
    transfer_holders: Dict[str, set] = defaultdict(set)
    for chunk in _chunked(ext_ids, _FOLLOW_IN_CHUNK):
        holder_rows = db.execute(
            select(
                WeComCustomerFollow.external_userid,
                WeComCustomerFollow.wecom_userid,
            ).where(
                WeComCustomerFollow.status == 1,
                WeComCustomerFollow.add_way.in_(ADD_WAY_TRANSFER),
                WeComCustomerFollow.external_userid.in_(chunk),
            )
        ).all()
        for euid, uid in holder_rows:
            transfer_holders.setdefault(str(euid), set()).add(str(uid))

    counts: Dict[str, int] = defaultdict(int)
    for row in loss_rows:
        uid = str(row.wecom_userid)
        holders = transfer_holders.get(str(row.external_userid)) or set()
        # 「其他成员」持有才算交接（本人重新以 201/202 持有不抵扣）
        if holders - {uid}:
            counts[uid] += 1
    return dict(counts), True


def _company_transfer_intake(db: Session, target_date: date) -> int:
    """当日全司 add_way∈{201,202} 接手量（兜底路径判据）。"""
    day_start, day_end = _day_bounds(target_date)
    return int(
        db.execute(
            select(func.count())
            .select_from(WeComCustomerFollow)
            .where(
                WeComCustomerFollow.add_way.in_(ADD_WAY_TRANSFER),
                WeComCustomerFollow.add_time >= day_start,
                WeComCustomerFollow.add_time < day_end,
            )
        ).scalar()
        or 0
    )


def _upsert_alert(
    db: Session,
    target_date: date,
    rule_code: str,
    userid: str,
    level: str,
    detail: Dict[str, Any],
) -> None:
    """按 UK (oper_date, rule_code, userid) upsert（重复评估覆盖，不重复告警）。"""
    upsert_unique_row(
        db,
        WeComOperLogAlert,
        {"oper_date": target_date, "rule_code": rule_code, "userid": userid},
        {
            "level": level,
            "detail": json.dumps(detail, ensure_ascii=False),
            "status": "pending",
            # V1.05：重复评估重置 pending 时同步清处置留痕
            "handled_by": None,
            "handled_at": None,
            "handle_note": None,
        },
    )


def _evaluate_oper_log_alerts(db: Session, target_date: date) -> str:
    """操作域预警评估（ALERT_BOARD_CONTRACT.md 第一节/第二节，2026-12-04）。

    评估源 = 日汇总表当日数据；只拉 ALERTED_OPER_TYPES（2/4/21）三类，其余类型
    （含 type=1 添加客户）SQL 层就不取，Python 层更不可能混入 items。

    | rule_code       | rule_key                    | 维度   | 阈值 | level | 命中值                      |
    |-----------------|-----------------------------|--------|------|-------|-----------------------------|
    | R_DEL_MEMBER    | staff_del_customer_member   | 单员工 | >10  | high  | type=2 数 **剔除交接**      |
    | R_DEL_COMPANY   | staff_del_customer_company  | 全司   | >50  | high  | 全司 type=2 汇总**剔除交接**|
    | R_NEW_DEVICE    | new_device_login            | 单员工 | >3   | low   | type=4 次数                 |
    | R_DEVICE_LOCK   | device_lock_company         | 全司   | >10人| low   | type=21 **去重成员数**      |

    - 规则 1/2 命中值 = oplog_cnt − transfer_cnt（交接剔除，见 _transfer_counts）；
      loss_event 无数据的历史日期走兜底：全司当日 201/202 接手量 ≥ 删除量×0.8
      → suspect_transfer=true，命中值按 0 计（不产生预警记录，仅记日志）。
    - 阈值语义一律「> 阈值」（即 >= 阈值+1）；每条规则 detail 只写**自己**那一个
      threshold（修掉历史 `max()` 混阈值的展示 bug）。
    - items 只包含该规则对应的单一 oper_type，且每项带 oper_type_name 中文名。
    - 去重：UK (oper_date, rule_code, userid) upsert（重复评估覆盖，不重复告警）。
    """
    t_del_member = _threshold(
        "SCRM_OPERLOG_ALERT_DEL_MEMBER_DAILY", ALERT_DEL_MEMBER_DAILY_DEFAULT
    )
    t_del_company = _threshold(
        "SCRM_OPERLOG_ALERT_DEL_COMPANY_DAILY", ALERT_DEL_COMPANY_DAILY_DEFAULT
    )
    t_new_device = _threshold(
        "SCRM_OPERLOG_ALERT_NEW_DEVICE_DAILY", ALERT_NEW_DEVICE_DAILY_DEFAULT
    )
    t_device_lock = _threshold(
        "SCRM_OPERLOG_ALERT_DEVICE_LOCK_USERS", ALERT_DEVICE_LOCK_USERS_DEFAULT
    )
    suspect_ratio = _ratio(
        "SCRM_OPERLOG_SUSPECT_TRANSFER_RATIO", SUSPECT_TRANSFER_RATIO_DEFAULT
    )

    rows = db.execute(
        select(
            WeComMemberOperLogDaily.userid,
            WeComMemberOperLogDaily.oper_type,
            WeComMemberOperLogDaily.cnt,
        ).where(
            WeComMemberOperLogDaily.oper_date == target_date,
            WeComMemberOperLogDaily.oper_type.in_(ALERTED_OPER_TYPES),
        )
    ).all()

    del_by_user: Dict[str, int] = {}
    device_by_user: Dict[str, int] = {}
    lock_by_user: Dict[str, int] = {}
    for row in rows:
        uid = str(row.userid or "").strip()
        if not uid:
            continue
        cnt = int(row.cnt or 0)
        if cnt <= 0:
            continue
        t = int(row.oper_type)
        if t == OPER_TYPE_DEL_CUSTOMER:
            del_by_user[uid] = del_by_user.get(uid, 0) + cnt
        elif t == OPER_TYPE_NEW_DEVICE:
            device_by_user[uid] = device_by_user.get(uid, 0) + cnt
        elif t == OPER_TYPE_DEVICE_LOCK:
            lock_by_user[uid] = lock_by_user.get(uid, 0) + cnt

    del_userids = sorted(del_by_user)
    transfer_map, has_loss_data = _transfer_counts(db, target_date, del_userids)
    company_intake = (
        0 if has_loss_data else _company_transfer_intake(db, target_date)
    )

    def _del_detail(
        rule_code: str,
        threshold: int,
        oplog_cnt: int,
        transfer_cnt: int,
        suspect: bool,
        items: List[Dict[str, Any]],
        items_total: int,
    ) -> Dict[str, Any]:
        real_cnt = max(oplog_cnt - transfer_cnt, 0)
        return {
            "rule_key": RULE_KEYS[rule_code],
            "oper_type": OPER_TYPE_DEL_CUSTOMER,
            "oper_type_name": oper_type_name(OPER_TYPE_DEL_CUSTOMER),
            "threshold": threshold,
            "oplog_cnt": oplog_cnt,
            "transfer_cnt": transfer_cnt,
            "real_cnt": real_cnt,
            "suspect_transfer": suspect,
            "items_total": items_total,
            "items": items,
        }

    # ---------------- 规则 1：员工主动删除客户 · 单员工 ----------------
    r1_count = 0
    suspect_users: List[str] = []
    for uid in del_userids:
        oplog_cnt = del_by_user[uid]
        transfer_cnt = min(int(transfer_map.get(uid, 0)), oplog_cnt)
        suspect = (not has_loss_data) and (
            company_intake >= oplog_cnt * suspect_ratio
        )
        if suspect:
            # 兜底路径：命中值按 0 计，不产生预警记录，仅留日志
            suspect_users.append(uid)
            logger.info(
                "操作预警疑似交接批量转移（不产生记录）date=%s rule=%s userid=%s "
                "oplog_cnt=%s 全司当日201/202接手量=%s",
                target_date, RULE_DEL_MEMBER, uid, oplog_cnt, company_intake,
            )
            continue
        real_cnt = oplog_cnt - transfer_cnt
        if real_cnt <= t_del_member:
            continue
        _upsert_alert(
            db, target_date, RULE_DEL_MEMBER, uid, "high",
            _del_detail(
                RULE_DEL_MEMBER, t_del_member, oplog_cnt, transfer_cnt, False,
                [{
                    "userid": uid,
                    "oper_type": OPER_TYPE_DEL_CUSTOMER,
                    "oper_type_name": oper_type_name(OPER_TYPE_DEL_CUSTOMER),
                    "cnt": oplog_cnt,
                    "transfer_cnt": transfer_cnt,
                    "real_cnt": real_cnt,
                }],
                1,
            ),
        )
        r1_count += 1

    # ---------------- 规则 2：员工主动删除客户 · 全司 ----------------
    r2_count = 0
    company_oplog = sum(del_by_user.values())
    company_transfer = sum(
        min(int(transfer_map.get(uid, 0)), del_by_user[uid]) for uid in del_userids
    )
    company_suspect = (not has_loss_data) and (
        company_intake >= company_oplog * suspect_ratio
    )
    if company_oplog > 0 and company_suspect:
        logger.info(
            "操作预警疑似交接批量转移（不产生记录）date=%s rule=%s oplog_cnt=%s "
            "全司当日201/202接手量=%s",
            target_date, RULE_DEL_COMPANY, company_oplog, company_intake,
        )
    elif company_oplog > 0 and (company_oplog - company_transfer) > t_del_company:
        # items 按删除量降序取前 N，全量条数写 items_total（防 detail 膨胀）
        ordered = sorted(del_by_user.items(), key=lambda kv: (-kv[1], kv[0]))
        items = [
            {
                "userid": uid,
                "oper_type": OPER_TYPE_DEL_CUSTOMER,
                "oper_type_name": oper_type_name(OPER_TYPE_DEL_CUSTOMER),
                "cnt": cnt,
                "transfer_cnt": min(int(transfer_map.get(uid, 0)), cnt),
                "real_cnt": cnt - min(int(transfer_map.get(uid, 0)), cnt),
            }
            for uid, cnt in ordered[:DETAIL_ITEMS_LIMIT]
        ]
        _upsert_alert(
            db, target_date, RULE_DEL_COMPANY, ALERT_RULE_SENTINEL_USER, "high",
            _del_detail(
                RULE_DEL_COMPANY, t_del_company, company_oplog, company_transfer,
                False, items, len(ordered),
            ),
        )
        r2_count = 1

    # ---------------- 规则 4：新设备登录 · 单员工 ----------------
    r4_count = 0
    for uid, cnt in sorted(device_by_user.items()):
        if cnt <= t_new_device:
            continue
        _upsert_alert(
            db, target_date, RULE_NEW_DEVICE, uid, "low",
            {
                "rule_key": RULE_KEYS[RULE_NEW_DEVICE],
                "oper_type": OPER_TYPE_NEW_DEVICE,
                "oper_type_name": oper_type_name(OPER_TYPE_NEW_DEVICE),
                "threshold": t_new_device,
                "oplog_cnt": cnt,
                "transfer_cnt": 0,
                "real_cnt": cnt,
                "suspect_transfer": False,
                "items_total": 1,
                "items": [{
                    "userid": uid,
                    "oper_type": OPER_TYPE_NEW_DEVICE,
                    "oper_type_name": oper_type_name(OPER_TYPE_NEW_DEVICE),
                    "cnt": cnt,
                }],
            },
        )
        r4_count += 1

    # ---------------- 规则 5：锁定设备 · 全司（去重成员数） ----------------
    r5_count = 0
    lock_users = len(lock_by_user)
    if lock_users > t_device_lock:
        ordered = sorted(lock_by_user.items(), key=lambda kv: (-kv[1], kv[0]))
        items = [
            {
                "userid": uid,
                "oper_type": OPER_TYPE_DEVICE_LOCK,
                "oper_type_name": oper_type_name(OPER_TYPE_DEVICE_LOCK),
                "cnt": cnt,
            }
            for uid, cnt in ordered[:DETAIL_ITEMS_LIMIT]
        ]
        _upsert_alert(
            db, target_date, RULE_DEVICE_LOCK, ALERT_RULE_SENTINEL_USER, "low",
            {
                "rule_key": RULE_KEYS[RULE_DEVICE_LOCK],
                "oper_type": OPER_TYPE_DEVICE_LOCK,
                "oper_type_name": oper_type_name(OPER_TYPE_DEVICE_LOCK),
                "threshold": t_device_lock,
                "oplog_cnt": sum(lock_by_user.values()),
                "transfer_cnt": 0,
                "real_cnt": lock_users,          # 命中值 = 去重成员数
                "hit_value": lock_users,
                "user_cnt": lock_users,
                "suspect_transfer": False,
                "items_total": len(ordered),
                "items": items,
            },
        )
        r5_count = 1

    db.commit()
    note = (
        f"预警 {RULE_DEL_MEMBER}×{r1_count}/{RULE_DEL_COMPANY}×{r2_count}"
        f"/{RULE_NEW_DEVICE}×{r4_count}/{RULE_DEVICE_LOCK}×{r5_count}"
    )
    if suspect_users:
        note += f"/疑似交接×{len(suspect_users)}"
    if r1_count or r2_count or r4_count or r5_count or suspect_users:
        logger.info("操作日志预警评估完成 date=%s %s", target_date, note)
    return f"；{note}"
