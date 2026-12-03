# -*- coding: utf-8 -*-
"""客户全量同步流程（同步引擎设计 §3.2，W4；W10 T2 ④⑤⑥⑦ 抽取至 customer_common）。

流程：
① get_follow_user_list → 配置了客户联系权限的成员白名单
② 逐成员 externalcontact/list（cursor 分页，≤100/页）→ 该成员名下客户 external_userid
③ 按成员分批（≤100/批）externalcontact/batch/get_by_user（cursor 分页）→ 批量详情
④⑤⑥⑦ 共享落库层（app/sync/customer_common.py，W10 抽取，行为逐行不变）：
   主表/关系 upsert + 快照解除 + 软失效 + 标签聚合

坑位应对（同步引擎设计 §9）：
- list 是「按成员查客户」，必须遍历白名单并 cursor 分页
- batch/get_by_user 一次 ≤100 成员，响应另按 cursor 分页
- 同一客户多成员跟进重复出现 → external_userid 去重进主表，关系进 follow 表
- 批量仅返回 tag_id：tag_ids 先落库，标签名解析依赖 W5 标签库（展示层降级）

幂等：全部按业务唯一键 upsert；单成员失败不阻塞（partial）。
失败隔离（成员级，不中断同步）：
- 成员已离职/不在可见范围（60111 等 member_gone 错误）→ 跳过该成员（记 skip 日志，
  不计失败），其余成员照常
- 批量详情某批失败 → 二分降级到单成员，只跳过真正失败的成员，同批其余成员正常落库
- 任何环节失败的成员（list 失败 / 详情失败）都**豁免快照解除**：其名下关系不参与
  「本次缺失即解除」判定，也不参与 upsert（防止用空详情覆盖已有跟进信息）
安全：unionid 列级加密（评估报告 §2.1.2），库内无明文；错误信息经 sanitize_errmsg 脱敏。
"""
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy.orm import Session

from app.models import WeComSyncLog, WeComSyncTask
from app.sync.contacts import _TaskTracker, _error_of
from app.sync.rule_tags import refresh_rule_tag_budget
from app.sync.customer_common import (
    OBJECT_CUSTOMER,
    OBJECT_FOLLOW,
    entries_to_maps,
    refresh_customer_tags,
    release_stale_follows,
    upsert_contact_details,
)
from app.sync.retry import MEMBER_GONE_MSG, call_members_with_degrade, call_with_retry
from app.sync.task_status import apply_final_status, final_task_status
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.sync.customers")

# 成员分批上限（batch/get_by_user 一次 ≤100 成员）
_MEMBER_BATCH_SIZE = 100

OPERATOR = "admin"


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _task_failed(db: Session, task_id: int, error_code: Optional[str], error_msg: Optional[str]) -> None:
    """任务级失败（白名单拉取失败等）：落失败状态 + 一条整体失败日志（remark 脱敏）。"""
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
            object_type=OBJECT_CUSTOMER,
            object_key="*",
            action="skip",
            status=0,
            error_code=str(error_code)[:32] if error_code is not None else None,
            error_msg=sanitize_errmsg(error_msg, limit=255),
            sync_time=datetime.now(),
        )
    )
    db.commit()
    logger.error("客户同步任务 #%s 失败：%s", task_id, task.remark)


# 主流程
# ---------------------------------------------------------------------------
async def run_customers_sync(db: Session, client: Any, task_id: int) -> str:
    """执行客户全量同步（阻塞至完成）。返回任务最终状态。

    - client：ExternalContactClient 或任意实现 get_follow_user_list /
      list_contacts / batch_get_by_user 的可 mock 对象
    - 白名单拉取失败（授权/网络类）→ 任务直接 failed
    - 单成员 list 失败 → 记对象级失败日志，继续其余成员（partial 兜底）
    """
    tracker = _TaskTracker(db, task_id)
    task = tracker.task
    logger.info("客户同步开始 task_id=%s", task_id)

    # ---------------- ① 成员白名单 ----------------
    try:
        follow_users: List[Dict[str, Any]] = await call_with_retry(client.get_follow_user_list)
    except WeComApiError as exc:
        code, msg = _error_of(exc)
        _task_failed(db, task_id, code, msg)
        return "failed"
    except Exception as exc:  # noqa: BLE001
        code, msg = _error_of(exc)
        logger.exception("客户白名单拉取异常 task_id=%s", task_id)
        _task_failed(db, task_id, code, msg)
        return "failed"

    whitelist: List[str] = [str(u.get("userid")) for u in follow_users if u.get("userid")]
    if not whitelist:
        # 白名单为空：视为无客户联系权限配置，任务直接收尾（非失败）
        task.end_time = datetime.now()
        task.status = "success"
        task.remark = "客户联系成员白名单为空（未配置可见范围或无成员开通权限）"
        db.add(task)
        db.commit()
        logger.info("客户同步结束（白名单为空）task_id=%s", task_id)
        return "success"

    # ---------------- ② 逐成员 list（cursor 分页）→ 成员-客户关系 ----------------
    # relations: wecom_userid -> [external_userid, ...]（顺序保留，去重靠集合）
    # 注意：成员拉取成功不记对象日志（对象 = 客户/跟进关系，成员仅是遍历维度），
    # 失败才记（fail 计数与日志可追溯，任务收尾按 partial 收敛）
    relations: Dict[str, List[str]] = {}
    skipped_gone = 0  # 离职/不在可见范围而跳过的成员数（良性，不计失败）
    for userid in whitelist:
        try:
            euids: List[str] = []
            cursor = ""
            while True:
                page = await call_with_retry(
                    lambda u=userid, c=cursor: client.list_contacts(u, c)
                )
                euids.extend(str(x) for x in page.get("external_userid") or [])
                cursor = page.get("next_cursor") or ""
                if not cursor:
                    break
            relations[userid] = euids
        except WeComApiError as exc:
            if exc.errcode == 84061:
                relations[userid] = []
                continue
            code, msg = _error_of(exc)
            if exc.member_gone:
                # 成员已离职/不在可见范围：跳过继续，不计失败
                skipped_gone += 1
                tracker.log(OBJECT_FOLLOW, userid, "skip", ok=True,
                             error_code=code, error_msg=MEMBER_GONE_MSG)
                logger.warning("成员 %s 已离职或不在应用可见范围（%s），客户全量同步跳过该成员",
                               userid, code)
                continue
            tracker.log(OBJECT_FOLLOW, userid, "skip", ok=False, error_code=code, error_msg=msg)
            continue
        except Exception as exc:  # noqa: BLE001
            code, msg = _error_of(exc)
            logger.exception("成员 %s 客户列表拉取异常 task_id=%s", userid, task_id)
            tracker.log(OBJECT_FOLLOW, userid, "skip", ok=False, error_code=code, error_msg=msg)
            continue
    if not relations:
        task = tracker.task
        task.end_time = datetime.now()
        # V1.05 FR-OPS-002：统一阈值分档（成员全失败时 success=0 → failed，口径不变）
        task.status = final_task_status(task.total, task.success, task.fail)
        db.add(task)
        db.commit()
        logger.info("客户同步结束（全部成员拉取失败）task_id=%s status=%s", task_id, task.status)
        return task.status

    # ---------------- ③ 批量详情（成员 ≤100/批，cursor 分页）----------------
    # detail_map: (wecom_userid, external_userid) -> follow_info
    # contact_map: external_userid -> external_contact
    contact_map: Dict[str, Dict[str, Any]] = {}
    follow_info_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    # 详情拉取失败的成员：从 relations 摘除（不参与 upsert，防空详情覆盖已有跟进信息），
    # 同时豁免其名下关系的快照解除（缺失 ≠ 解除，口径同 W6 客户群的 failed_owners）
    detail_failed: Set[str] = set()

    async def _fetch_pages(members: List[str]) -> List[Dict[str, Any]]:
        """成员子集 → cursor 分页拉全量 entries（降级二分时按子集调用）。"""
        entries: List[Dict[str, Any]] = []
        cursor = ""
        while True:
            page = await call_with_retry(
                lambda b=members, c=cursor: client.batch_get_by_user(b, c)
            )
            entries.extend(page.get("external_contact_list") or [])
            cursor = page.get("next_cursor") or ""
            if not cursor:
                break
        return entries

    for i in range(0, len(whitelist), _MEMBER_BATCH_SIZE):
        batch = [u for u in whitelist[i:i + _MEMBER_BATCH_SIZE] if u in relations]
        if not batch:
            continue

        try:
            # 整批失败 → 二分降级：只跳过真正失败的成员，同批其余成员照常落库
            page_entries, failed = await call_members_with_degrade(batch, _fetch_pages)
        except WeComApiError as exc:
            # 鉴权类错误 / 熔断（接口整体异常）：整批按失败处理，豁免快照解除
            code, msg = _error_of(exc)
            for u in batch:
                relations.pop(u, None)
                detail_failed.add(u)
                tracker.log(OBJECT_FOLLOW, u, "skip", ok=False, error_code=code, error_msg=msg)
            continue
        except Exception as exc:  # noqa: BLE001
            code, msg = _error_of(exc)
            logger.exception("批量详情拉取异常 task_id=%s batch=%s", task_id, len(batch))
            for u in batch:
                relations.pop(u, None)
                detail_failed.add(u)
                tracker.log(OBJECT_FOLLOW, u, "skip", ok=False, error_code=code, error_msg=msg)
            continue
        for u, exc in failed.items():
            code, msg = _error_of(exc)
            relations.pop(u, None)
            detail_failed.add(u)
            if exc.member_gone:
                skipped_gone += 1
                tracker.log(OBJECT_FOLLOW, u, "skip", ok=True,
                            error_code=code, error_msg=MEMBER_GONE_MSG)
                logger.warning("成员 %s 已离职或不在应用可见范围（%s），客户全量同步跳过该成员",
                               u, code)
            else:
                tracker.log(OBJECT_FOLLOW, u, "skip", ok=False, error_code=code, error_msg=msg)
        for entry in page_entries:
            ec = entry.get("external_contact") or {}
            fi = entry.get("follow_info") or {}
            euid = ec.get("external_userid")
            if not euid:
                continue
            contact_map[str(euid)] = ec
            fuid = fi.get("userid")
            if fuid:
                follow_info_map[(str(fuid), str(euid))] = fi

    # ---------------- ④⑤⑥⑦ 共享落库层（W10 T2 抽取至 customer_common，行为逐行不变） ----------------
    now = tracker.now
    upsert_result = upsert_contact_details(db, tracker, contact_map, follow_info_map, relations, now)
    customer_ids = upsert_result["customer_ids"]
    seen_pairs = upsert_result["seen_pairs"]

    # ⑥ 快照对比：list + 详情均成功成员的缺失关系 → status=0 + 全解除客户主表软失效
    # 范围 = relations 的成员（失败成员已摘除）；绝不能传整个白名单——否则 list/详情
    # 失败成员名下关系会被当成「本次缺失」整体软删
    released_customers = release_stale_follows(db, tracker, set(relations), now, seen_pairs=seen_pairs)

    # ⑦ 刷新客户级标签聚合（wecom_customer_tag）
    refresh_customer_tags(db, customer_ids, now)
    tracker.commit()
    # 批量详情没有规则组标签名称。全量已经落库，这里按额度补还没拉过或已过期的客户。
    rule_n = await refresh_rule_tag_budget(db, client, [])
    if released_customers:
        logger.info("客户同步：%s 个客户全部跟进关系解除，主表已软失效", len(released_customers))
    if detail_failed:
        logger.warning("客户同步 task_id=%s：%s 个成员详情拉取失败，已跳过并豁免其关系解除判定",
                       task_id, len(detail_failed))

    # ---------------- 任务收尾 ----------------
    task = tracker.task
    task.end_time = datetime.now()
    # V1.05 FR-OPS-002：统一阈值分档（见 app/sync/task_status.py）
    apply_final_status(task)
    if skipped_gone or detail_failed:
        task.remark = (
            f"成员 {len(relations)}/{len(whitelist)} 完成"
            f"{f'，跳过离职/不可见成员 {skipped_gone}' if skipped_gone else ''}"
            f"{f'，详情失败豁免 {len(detail_failed)}' if detail_failed else ''}"
            f"{f'，规则组标签补齐 {rule_n}' if rule_n else ''}"
        )[:255]
    elif rule_n:
        task.remark = f"规则组标签补齐 {rule_n}"
    db.add(task)
    db.commit()
    logger.info(
        "客户同步结束 task_id=%s status=%s total=%s success=%s fail=%s customers=%s follows=%s",
        task_id, task.status, task.total, task.success, task.fail,
        len(customer_ids), len(seen_pairs),
    )
    return task.status
