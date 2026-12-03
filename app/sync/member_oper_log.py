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
⑤ 预警评估 R2/R3（独立 try/except，异常只记日志不反噬任务）

口径：
- target_date 默认昨日（cron 04:00 在 02:00 通讯录同步之后）；指定历史日期 =
  手动补拉，任意次均安全（幂等 upsert + 日汇总整日重算）
- 接口约束（100178）：跨度 ≤7 天、回溯 ≤180 天、limit ≤400/页、限频 600 次/分钟
- 任务计数（D2 §4.1）：total=拉取行数、success=upsert 行数、fail=失败片数，
  失败片记入 remark；状态 = fail>0 ? failed : success（重跑即可补齐）
- op_type 枚举映射首次真实拉取后校准（constants 集中一处），校准前类型分布
  显示「类型 N」，不影响落库与预警阈值判定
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

from app.models import (
    WeComMemberOperLog,
    WeComMemberOperLogDaily,
    WeComMemberOperLogMember,
    WeComOperLogAlert,
    WeComSyncLog,
    WeComSyncTask,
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

# 预警阈值（env 可调；用户裁决先按建议值跑后校准，HANDOFF §七第 7 项）
ALERT_RULE_SENTINEL_USER = "__company__"   # R3 全公司口径的 userid 哨兵值
ALERT_MEMBER_DAILY_DEFAULT = 3             # R2：单成员单日同一类型次数阈值
ALERT_TYPE_DAILY_DEFAULT = 50              # R3：某类型全公司单日总量阈值

# 操作类型枚举（企微 100178 接口官方定义，2025/07/10 版）
# 1-添加外部联系人 2-删除外部联系人 3-标记企业客户 4-新设备登录 5-更换手机号
# 6-绑定微信号 7-换绑微信号 8-邀请成员 9-封禁登录 11-修改昵称 12-修改姓名
# 13-副设备登录 15-确认高级功能订单 16-应用变更 17-确认会话内容存档订单
# 20-封禁互通 21-锁定设备
OPER_TYPE_ADD_EXTERNAL = 1    # 添加外部联系人：正常获客行为，不做预警（用户裁决）
OPER_TYPE_DEL_EXTERNAL = 2    # 删除外部联系人：客户资产流失，单成员单日超阈值才预警

# 删除外部联系人专属阈值：单成员单日 >5（即 ≥6）才预警（用户裁决，区别于
# 其他类型默认 3 次；其余类型沿用 ALERT_MEMBER_DAILY_DEFAULT）
ALERT_DEL_EXTERNAL_DAILY_DEFAULT = 6


def _threshold(env_key: str, default: int) -> int:
    try:
        return int(os.getenv(env_key, str(default)))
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


def _evaluate_oper_log_alerts(db: Session, target_date: date) -> str:
    """预警评估 v1（R2/R3，D2 §4.3）：评估源=日汇总表当日数据。

    - R2：单成员单日同一操作类型次数超阈值（默认 3，high）；删除外部联系人
      （type=2）用专属阈值（>5 即 ≥6）；添加外部联系人（type=1）不做预警
      ——同一成员多种类型命中合并为一条，触发项进 detail JSON
    - R3：某操作类型全公司单日总量 > SCRM_OPERLOG_ALERT_TYPE_DAILY（默认 50，mid）
      —— userid 存哨兵 __company__；添加外部联系人（type=1）排除（正常获客量级大）
    - 去重：UK (oper_date, rule_code, userid) upsert（重复评估覆盖，不重复告警）
    - R1/R4（敏感类型锚点）留 rule_code 占位，op_type 枚举校准后启用
    """
    t_member = _threshold("SCRM_OPERLOG_ALERT_MEMBER_DAILY", ALERT_MEMBER_DAILY_DEFAULT)
    t_del = _threshold("SCRM_OPERLOG_ALERT_DEL_EXTERNAL_DAILY", ALERT_DEL_EXTERNAL_DAILY_DEFAULT)
    t_type = _threshold("SCRM_OPERLOG_ALERT_TYPE_DAILY", ALERT_TYPE_DAILY_DEFAULT)

    # R2：命中行按成员聚合。SQL 先按较低阈值 t_member 拉候选，排除添加联系人
    # （type=1），删除联系人（type=2）在 Python 层用更高阈值 t_del 二次过滤
    # （删除需 >5 次才预警，其他类型 ≥3 即预警）。
    r2_rows = db.execute(
        select(
            WeComMemberOperLogDaily.userid,
            WeComMemberOperLogDaily.oper_type,
            WeComMemberOperLogDaily.cnt,
        )
        .where(
            WeComMemberOperLogDaily.oper_date == target_date,
            WeComMemberOperLogDaily.oper_type != OPER_TYPE_ADD_EXTERNAL,
            WeComMemberOperLogDaily.cnt >= t_member,
        )
        .order_by(WeComMemberOperLogDaily.userid, WeComMemberOperLogDaily.cnt.desc())
    ).all()
    r2_count = 0
    per_user: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
    for row in r2_rows:
        # 删除外部联系人：单成员单日需 >5（≥6）才预警；其余类型维持 t_member 阈值
        if row.oper_type == OPER_TYPE_DEL_EXTERNAL:
            if int(row.cnt) < t_del:
                continue
        per_user[row.userid].append((row.oper_type, int(row.cnt)))
    for userid, items in per_user.items():
        # detail 阈值按类型区分：删除联系人展示专属阈值，其余展示通用阈值
        max_threshold = max(
            (t_del if t == OPER_TYPE_DEL_EXTERNAL else t_member for t, _ in items),
            default=t_member,
        )
        upsert_unique_row(
            db,
            WeComOperLogAlert,
            {"oper_date": target_date, "rule_code": "R2", "userid": userid},
            {
                "level": "high",
                "detail": json.dumps(
                    {"threshold": max_threshold, "items": [
                        {"oper_type": t, "cnt": c} for t, c in items
                    ]},
                    ensure_ascii=False,
                ),
                "status": "pending",
                # V1.05：重复评估重置 pending 时同步清处置留痕
                "handled_by": None,
                "handled_at": None,
                "handle_note": None,
            },
        )
        r2_count += 1

    # R3：全公司口径按类型聚合（排除添加外部联系人 type=1）
    r3_rows = db.execute(
        select(
            WeComMemberOperLogDaily.oper_type,
            func.sum(WeComMemberOperLogDaily.cnt).label("total"),
        )
        .where(
            WeComMemberOperLogDaily.oper_date == target_date,
            WeComMemberOperLogDaily.oper_type != OPER_TYPE_ADD_EXTERNAL,
        )
        .group_by(WeComMemberOperLogDaily.oper_type)
    ).all()
    r3_count = 0
    for row in r3_rows:
        total = int(row.total or 0)
        if total <= t_type:
            continue
        upsert_unique_row(
            db,
            WeComOperLogAlert,
            {
                "oper_date": target_date,
                "rule_code": "R3",
                "userid": ALERT_RULE_SENTINEL_USER,
            },
            {
                "level": "mid",
                "detail": json.dumps(
                    {"threshold": t_type, "oper_type": row.oper_type, "total": total},
                    ensure_ascii=False,
                ),
                "status": "pending",
                # V1.05：重复评估重置 pending 时同步清处置留痕
                "handled_by": None,
                "handled_at": None,
                "handle_note": None,
            },
        )
        r3_count += 1
    db.commit()
    note = f"预警 R2×{r2_count}/R3×{r3_count}"
    if r2_count or r3_count:
        logger.info("操作日志预警评估完成 date=%s %s", target_date, note)
    return f"；{note}"
