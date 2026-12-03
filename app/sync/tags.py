# -*- coding: utf-8 -*-
"""企业标签库全量同步（同步引擎设计 §3.4，W5）。

流程：
① get_corp_tag_list → 全量标签组 + 标签（一次拉全，无分页；官方格式 tag_group[].tag[].id）
② 展平（tag_id, tag_name, group_id, group_name, tag_type）→ 按 tag_id 唯一 upsert
   wecom_corp_tag（tag_type=3 规则组标签照常落库，展示层标注）
   响应认不出标签组列表键 → 任务 failed（不再静默「成功 0 个」）
③ 本次未出现的标签 → status=0 软删（企微侧已删除；标签体量小保留历史）

幂等：重跑时无变化的标签记 skip；软删的标签再次出现则恢复 status=1。
标签无行级数据语义（全公司共享），同步后无需失效可见域缓存。
"""
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import WeComCorpTag, WeComSyncLog, WeComSyncTask
from app.sync.contacts import _TaskTracker, _error_of
from app.sync.retry import call_with_retry
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.sync.tags")

# 对象类型（wecom_sync_log.object_type）
OBJECT_CORP_TAG = "corp_tag"

OPERATOR = "admin"

# 标签名字段长度上限（数据库设计 §2.7 VARCHAR(64)）
_NAME_LIMIT = 64


def _tag_groups(data: Dict[str, Any]) -> Optional[List[Any]]:
    """取标签组列表；两种形态都认不出返回 None。

    - 官方格式（document/path/92117）：``tag_group``
    - 历史 mock 形态：``taglist``
    """
    for key in ("tag_group", "taglist"):
        value = data.get(key)
        if isinstance(value, list):
            return value
    return None


def _flatten_taglist(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """展平 get_corp_tag_list 响应为标签行列表。

    官方格式（2026-11-25 线上实证）：

        tag_group = [{"group_id", "group_name", "tag": [{"id", "name", "create_time", "order"}]}]

    兼容历史 mock 形态：``taglist = [{"groupid", "group_name", "tag": [{"type", "name", "tag_id"}]}]``，
    以及未分组标签直挂（无 "tag" 键、自身带 tag_id）。两种形态的字段名都认。
    """
    rows: List[Dict[str, Any]] = []
    for entry in _tag_groups(data) or []:
        if not isinstance(entry, dict):
            continue
        group_id = entry.get("group_id") or entry.get("groupid") or None
        group_name = entry.get("group_name") or None
        tags = entry.get("tag")
        if isinstance(tags, list):
            for t in tags:
                if not isinstance(t, dict):
                    continue
                raw_id = t.get("id") or t.get("tag_id")
                if not raw_id:
                    continue
                rows.append({
                    "tag_id": str(raw_id)[:64],
                    "tag_name": (str(t.get("name") or raw_id)[:_NAME_LIMIT]),
                    "group_id": (str(group_id)[:64] if group_id else None),
                    "group_name": (str(group_name)[:64] if group_name else None),
                    "tag_type": int(t.get("type") or 1),
                })
        elif entry.get("tag_id"):
            # 未分组标签（历史 mock 形态）：自身即标签对象
            rows.append({
                "tag_id": str(entry["tag_id"])[:64],
                "tag_name": (str(entry.get("name") or entry["tag_id"])[:_NAME_LIMIT]),
                "group_id": (str(group_id)[:64] if group_id else None),
                "group_name": (str(group_name)[:64] if group_name else None),
                "tag_type": int(entry.get("type") or 1),
            })
    return rows


def _assert_recognizable(data: Dict[str, Any]) -> None:
    """响应结构守卫：认不出标签组列表键 → 抛 ValueError（由调用方判任务失败）。

    背景：2026-11-25 前按错误字段名解析，企微正常返回却恒得 0 个标签，任务还报「成功」，
    标签库空了却无人察觉。此后「结构不认识」一律显式失败，不再静默成功。
    """
    if _tag_groups(data) is None:
        keys = sorted(k for k in data.keys())
        raise ValueError(
            "企微标签接口返回了无法识别的结构（缺少 tag_group 键），顶层键=" + str(keys)[:120]
        )


async def run_tags_sync(db: Session, client: Any, task_id: int) -> str:
    """执行企业标签库全量同步（阻塞至完成）。返回任务最终状态。

    - client：CorpTagClient 或任意实现 get_corp_tag_list 的可 mock 对象
    - 拉取失败（授权/网络类）→ 任务直接 failed
    """
    tracker = _TaskTracker(db, task_id)
    task = tracker.task
    logger.info("标签库同步开始 task_id=%s", task_id)

    try:
        data = await call_with_retry(client.get_corp_tag_list)
    except WeComApiError as exc:
        code, msg = _error_of(exc)
        _task_failed(db, task_id, code, msg)
        return "failed"
    except Exception as exc:  # noqa: BLE001
        code, msg = _error_of(exc)
        logger.exception("标签库拉取异常 task_id=%s", task_id)
        _task_failed(db, task_id, code, msg)
        return "failed"

    # 结构守卫（单独 try：不要在上方 except 子句里 raise，否则后续 except 接不住）
    try:
        _assert_recognizable(data)
    except ValueError as exc:
        logger.error("标签库响应结构无法识别 task_id=%s: %s", task_id, exc)
        _task_failed(db, task_id, "SHAPE", str(exc))
        return "failed"

    rows = _flatten_taglist(data)
    now: datetime = tracker.now

    # 现存有效标签 → 快照对比（本次未出现 → 软删）
    existing: Dict[str, WeComCorpTag] = {
        r.tag_id: r for r in db.execute(
            select(WeComCorpTag).where(WeComCorpTag.deleted == 0)
        ).scalars()
    }
    seen_ids = {r["tag_id"] for r in rows}
    tracker.add_total(len(rows))

    for fields in rows:
        tag_id = fields["tag_id"]
        row = existing.get(tag_id)
        if row is None:
            db.add(WeComCorpTag(
                tag_id=tag_id,
                tag_name=fields["tag_name"],
                group_id=fields["group_id"],
                group_name=fields["group_name"],
                tag_type=fields["tag_type"],
                status=1,
                sync_time=now,
                creator=OPERATOR, updater=OPERATOR,
            ))
            action = "insert"
        else:
            changed = (
                row.tag_name != fields["tag_name"]
                or row.group_id != fields["group_id"]
                or row.group_name != fields["group_name"]
                or row.tag_type != fields["tag_type"]
                or row.status != 1
            )
            if changed:
                row.tag_name = fields["tag_name"]
                row.group_id = fields["group_id"]
                row.group_name = fields["group_name"]
                row.tag_type = fields["tag_type"]
                row.status = 1  # 软删后再次出现 → 恢复
                row.sync_time = now
                row.updater = OPERATOR
                db.add(row)
                action = "update"
            else:
                action = "skip"
                row.sync_time = now
                db.add(row)
        tracker.log(OBJECT_CORP_TAG, tag_id, action, ok=True)

    # ③ 快照软删：库内存在（含此前软删的不重复计）、本次未出现的有效标签 → status=0
    stale = [r for r in existing.values() if r.tag_id not in seen_ids and r.status == 1]
    if stale:
        tracker.add_total(len(stale))
    for row in stale:
        row.status = 0
        row.sync_time = now
        row.updater = OPERATOR
        db.add(row)
        tracker.log(OBJECT_CORP_TAG, row.tag_id, "delete", ok=True)

    tracker.commit()
    if stale:
        logger.info("标签库同步：%s 个标签在企微侧已删除，本地软删", len(stale))

    # ---------------- 任务收尾 ----------------
    task = tracker.task
    task.end_time = datetime.now()
    if (task.fail or 0) == 0:
        task.status = "success"
        task.remark = f"标签库同步完成：有效 {len(rows)} 个（含规则组标签），软删 {len(stale)} 个"
    elif (task.success or 0) > 0:
        task.status = "partial"
    else:
        task.status = "failed"
    db.add(task)
    db.commit()
    logger.info(
        "标签库同步结束 task_id=%s status=%s tags=%s stale=%s",
        task_id, task.status, len(rows), len(stale),
    )
    return task.status


def _task_failed(db: Session, task_id: int, error_code: Optional[str], error_msg: Optional[str]) -> None:
    """任务级失败（标签库拉取失败）：落失败状态 + 一条整体失败日志（remark 脱敏）。"""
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
            object_type=OBJECT_CORP_TAG,
            object_key="*",
            action="skip",
            status=0,
            error_code=str(error_code)[:32] if error_code is not None else None,
            error_msg=sanitize_errmsg(error_msg, limit=255),
            sync_time=datetime.now(),
        )
    )
    db.commit()
    logger.error("标签库同步任务 #%s 失败：%s", task_id, task.remark)
