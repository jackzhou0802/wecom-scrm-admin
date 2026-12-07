# -*- coding: utf-8 -*-
"""客户增量同步引擎（W10 T3，w10_design.md §1.5）。

目标：初始化后的常态数据保鲜——externalcontact/list 轻量拉取（仅关系列表，
60 万规模 ≈ 数百次调用）与本地有效关系 diff，只处理差异三态：

- 新增对（远端有、本地无）：涉及成员分组 batch/get_by_user 批量详情 →
  复用 customer_common.upsert_contact_details 落库（entries 过滤到仅新增客户，
  未变化客户零写库——连 sync_time 都不刷新，QA 专项断言点）；
- 解除对（本地有、远端无）：customer_common.release_stale_follows 显式模式
  软删 status=0，全解除客户主表软失效；
- 无变化：客户主表与跟进关系零写库、batch 不发起。
  收尾仍按已落库的跟进标签重算 wecom_customer_tag，让解除关系和
  已经写下的 tag_ids 反映到标签人数。老客户在企微侧改标签，要等每周日
  19:00 的客户全量把详情拉回来。
- 收尾按规则组标签 id 补名称（见 app/sync/rule_tags.py）。
  同一种 st 标签只拉一次客户详情，不给约 62 万联系行逐个打详情。

失败豁免（沿用 W4/W6 口径防误删）：单成员 externalcontact/list 失败 →
该成员名下不做解除判定（本次跳过，下轮补判），其余成员正常处理；
有失败 → 任务 partial（全部失败 → failed）。

成员级失败隔离（不中断同步）：
- 成员已离职/不在可见范围（60111 等 member_gone 错误）→ 跳过该成员（记 skip 日志，
  不计失败），其余成员照常，任务不因此降级 partial
- 新增对的批量详情某批失败 → 二分降级到单成员，只放弃失败成员的新增对
  （下轮增量自动补齐），同批其余成员与解除判定照常进行
- 仅鉴权类错误 / 接口整体异常（熔断）/ 落库异常才整任务 failed

互斥：customer_delta 与 customer_init 双向 409（MUTEX_GROUP_INIT_DELTA，DB 为准，
runner/路由层前置校验）。

调度：10:00 起每 4 小时（02/06/10/14/18/22，scheduler.register_delta_job）。
"""
import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, List, Set, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import WeComCustomerFollow, WeComSyncLog, WeComSyncTask
from app.sync.contacts import _TaskTracker, _error_of
from app.sync.task_status import final_task_status
from app.sync.customer_common import (
    OBJECT_CUSTOMER,
    entries_to_maps,
    rebuild_customer_tags_from_follows,
    refresh_customer_tags,
    release_stale_follows,
    upsert_contact_details,
)
from app.sync.retry import MEMBER_GONE_MSG, call_members_with_degrade, call_with_retry
from app.sync.rule_tags import refresh_rule_tag_budget
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.sync.customer_delta")

OBJECT_MEMBER = "delta_member"

Pair = Tuple[str, str]


def _mark_delta_failed(db: Session, task_id: int, code: str, msg: str) -> None:
    """任务级失败（白名单拉取失败等）：总账收敛 failed + 失败日志。"""
    db.rollback()
    task = db.get(WeComSyncTask, task_id)
    remark = f"[{code}] {sanitize_errmsg(msg, limit=180) or ''}"
    if task is not None:
        task.status = "failed"
        task.end_time = datetime.now()
        task.remark = remark[:255]
        db.add(task)
    db.add(WeComSyncLog(
        sync_task_id=task_id,
        object_type=OBJECT_CUSTOMER,
        object_key="*",
        action="skip",
        status=0,
        error_code=str(code)[:32],
        error_msg=sanitize_errmsg(msg, limit=255),
        sync_time=datetime.now(),
    ))
    db.commit()
    logger.error("客户增量任务 #%s 失败：%s", task_id, remark)


async def _fetch_member_list(client: Any, userid: str) -> List[str]:
    """单成员 externalcontact/list cursor 分页 → 去重后的 external_userid 列表。

    84061（not external contact）表示该成员没有外部客户，按空名单成功返回。
    """
    try:
        return await _fetch_member_list_pages(client, userid)
    except WeComApiError as exc:
        if exc.errcode == 84061:
            return []
        raise


async def _fetch_member_list_pages(client: Any, userid: str) -> List[str]:
    euids: List[str] = []
    seen: Set[str] = set()
    cursor = ""
    while True:
        page = await call_with_retry(
            lambda u=userid, c=cursor: client.list_contacts(u, c)
        )
        for euid in page.get("external_userid") or []:
            euid = str(euid)
            if euid and euid not in seen:
                seen.add(euid)
                euids.append(euid)
        cursor = page.get("next_cursor") or ""
        if not cursor:
            break
    return euids


def _local_effective_pairs(db: Session, whitelist: List[str]) -> Dict[str, Set[str]]:
    """本地有效跟进关系快照：wecom_userid -> {external_userid, ...}（仅 status=1）。"""
    if not whitelist:
        return {}
    rows = db.execute(
        select(WeComCustomerFollow.wecom_userid, WeComCustomerFollow.external_userid)
        .where(
            WeComCustomerFollow.status == 1,
            WeComCustomerFollow.wecom_userid.in_(whitelist),
        )
    ).all()
    local_map: Dict[str, Set[str]] = {}
    for uid, euid in rows:
        local_map.setdefault(uid, set()).add(euid)
    return local_map


def _diff_pairs(
    remote_map: Dict[str, Set[str]],
    local_map: Dict[str, Set[str]],
) -> Tuple[Set[Pair], Set[Pair]]:
    """三态 diff（仅对 list 成功的成员判定，失败成员由调用方豁免）：
    返回 (new_pairs, stale_pairs)。"""
    new_pairs: Set[Pair] = set()
    stale_pairs: Set[Pair] = set()
    for uid, remote in remote_map.items():
        local = local_map.get(uid, set())
        new_pairs.update((uid, euid) for euid in remote - local)
        stale_pairs.update((uid, euid) for euid in local - remote)
    return new_pairs, stale_pairs


async def _fetch_new_pair_entries(
    client: Any,
    new_pairs: Set[Pair],
) -> Tuple[List[Dict[str, Any]], Dict[str, WeComApiError]]:
    """新增对涉及成员分组 batch/get_by_user → entries（仅保留新增对的客户条目）。

    过滤口径：batch 返回成员名下全部客户，但增量只落新增对——未变化客户的
    contact/follow 行连 sync_time 都不写（QA 专项断言「无变化零写库」）。

    失败隔离：某批调用失败 → 二分降级到单成员，只放弃失败成员的新增对
    （返回 failed：{userid: WeComApiError}，调用方记日志；下轮增量自动补齐）。
    鉴权类错误 / 接口整体异常（熔断）原样上抛，由任务级失败处理。
    """
    members = sorted({uid for uid, _ in new_pairs})
    want_euids: Dict[str, Set[str]] = {}
    for uid, euid in new_pairs:
        want_euids.setdefault(uid, set()).add(euid)

    async def _fetch_pages(sub: List[str]) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        cursor = ""
        while True:
            page = await call_with_retry(
                lambda b=sub, c=cursor: client.batch_get_by_user(b, c)
            )
            for entry in page.get("external_contact_list") or []:
                ec = entry.get("external_contact") or {}
                fi = entry.get("follow_info") or {}
                euid = ec.get("external_userid")
                fuid = fi.get("userid")
                if not euid or not fuid:
                    continue
                if str(euid) in want_euids.get(str(fuid), set()):
                    entries.append(entry)
            cursor = page.get("next_cursor") or ""
            if not cursor:
                break
        return entries

    entries: List[Dict[str, Any]] = []
    failed: Dict[str, WeComApiError] = {}
    for i in range(0, len(members), 100):  # BATCH_MEMBER_LIMIT=100
        chunk_entries, chunk_failed = await call_members_with_degrade(
            members[i:i + 100], _fetch_pages
        )
        entries.extend(chunk_entries)
        failed.update(chunk_failed)
    return entries, failed


async def run_customer_delta(db: Session, client: Any, task_id: int) -> str:
    """执行客户增量同步（阻塞至完成）。返回总账任务最终状态。

    - client：ExternalContactClient 或任意实现
      get_follow_user_list / list_contacts / batch_get_by_user 的可 mock 对象
    - 任务状态口径（wecom_sync_task，进度沿用 success/fail/total）：
      success（无失败）/ partial（有成员 list 失败但有成功）/ failed（全部失败）
    """
    tracker = _TaskTracker(db, task_id)
    task = tracker.task
    logger.info("客户增量同步开始 task_id=%s", task_id)

    # ---------------- ① 白名单（失败 → 任务 failed） ----------------
    try:
        follow_users: List[Dict[str, Any]] = await call_with_retry(client.get_follow_user_list)
    except Exception as exc:  # noqa: BLE001（WeComApiError/网络异常统一收敛）
        code, msg = _error_of(exc)
        logger.exception("增量白名单拉取异常 task_id=%s", task_id)
        _mark_delta_failed(db, task_id, code or "WECOM", msg)
        return "failed"

    whitelist = [str(u.get("userid")) for u in follow_users if u.get("userid")]
    if not whitelist:
        # 白名单为空：任务直接收尾（非失败，同 W4 口径）
        task.status = "success"
        task.end_time = datetime.now()
        task.remark = "客户联系成员白名单为空（未配置可见范围或无成员开通权限）"
        db.add(task)
        tracker.commit()
        logger.info("客户增量同步结束（白名单为空）task_id=%s", task_id)
        return "success"

    tracker.add_total(len(whitelist))
    n_total = len(whitelist)

    # ---------------- ② 逐成员 list，每批核对完就落库（页面不用干等到最后） ----------------
    failed_members: Dict[str, Tuple[str, str]] = {}
    skipped_gone: Set[str] = set()  # 离职/不在可见范围而跳过的成员（良性，不计失败）
    pending: Dict[str, Set[str]] = {}
    released_customers: Set[str] = set()
    follow_inserted = 0
    follow_updated = 0
    touched_euids: List[str] = []
    new_pair_count = 0
    stale_pair_count = 0
    checked = 0

    async def _flush_pending() -> None:
        nonlocal follow_inserted, follow_updated, new_pair_count, stale_pair_count, touched_euids
        if not pending:
            return
        chunk = dict(pending)
        pending.clear()
        local_map = _local_effective_pairs(db, list(chunk.keys()))
        new_pairs, stale_pairs = _diff_pairs(chunk, local_map)
        new_pair_count += len(new_pairs)
        stale_pair_count += len(stale_pairs)
        if new_pairs:
            entries, detail_failed = await _fetch_new_pair_entries(client, new_pairs)
            for uid, exc in detail_failed.items():
                code, msg = _error_of(exc)
                if exc.member_gone:
                    skipped_gone.add(uid)
                    tracker.log(OBJECT_MEMBER, uid, "skip", ok=True,
                                 error_code=code, error_msg=MEMBER_GONE_MSG)
                else:
                    failed_members[uid] = (str(code or "WECOM"), msg)
                    tracker.log(OBJECT_MEMBER, uid, "skip", ok=False,
                                 error_code=str(code or "WECOM"), error_msg=msg)
            contact_map, follow_info_map, relations = entries_to_maps(entries)
            result = upsert_contact_details(db, tracker, contact_map, follow_info_map,
                                            relations, tracker.now)
            touched_euids.extend(result["customer_ids"].keys())
            refresh_customer_tags(db, result["customer_ids"], tracker.now)
            follow_inserted += sum(1 for a in result["follow_actions"].values() if a == "insert")
            follow_updated += sum(1 for a in result["follow_actions"].values() if a == "update")
        if stale_pairs:
            released_customers.update(release_stale_follows(db, tracker, stale_pairs, tracker.now))
        task.remark = (
            f"核对中 {checked}/{n_total}，新增对 {new_pair_count}，已写入跟进 {follow_inserted}"
        )[:255]
        db.add(task)
        tracker.commit()
        logger.info(
            "客户增量进度 task_id=%s 已核对 %s/%s 新增对=%s 跟进写入=%s",
            task_id, checked, n_total, new_pair_count, follow_inserted,
        )

    for uid in whitelist:
        try:
            pending[uid] = set(await asyncio.wait_for(_fetch_member_list(client, uid), timeout=120))
            tracker.log(OBJECT_MEMBER, uid, "skip", ok=True)
        except asyncio.TimeoutError:
            failed_members[uid] = ("TIMEOUT", "成员客户列表超过 120 秒，本轮跳过")
            tracker.log(OBJECT_MEMBER, uid, "skip", ok=False,
                        error_code="TIMEOUT", error_msg="成员客户列表超过 120 秒，本轮跳过")
            logger.warning("增量成员 %s 客户列表超时，本次豁免", uid)
        except WeComApiError as exc:
            code, msg = _error_of(exc)
            if exc.member_gone:
                # 成员已离职/不在可见范围：跳过继续，不计失败
                skipped_gone.add(uid)
                tracker.log(OBJECT_MEMBER, uid, "skip", ok=True,
                            error_code=code, error_msg=MEMBER_GONE_MSG)
                logger.warning("增量成员 %s 已离职或不在应用可见范围（%s），跳过", uid, code)
            else:
                failed_members[uid] = (str(code or "WECOM"), msg)
                tracker.log(OBJECT_MEMBER, uid, "skip", ok=False,
                            error_code=str(code or "WECOM"), error_msg=msg)
                logger.warning("增量成员 %s list 拉取失败（%s），本次豁免其名下解除判定", uid, code)
        except Exception as exc:  # noqa: BLE001
            code, msg = _error_of(exc)
            failed_members[uid] = (str(code or "WECOM"), msg)
            tracker.log(OBJECT_MEMBER, uid, "skip", ok=False,
                        error_code=str(code or "WECOM"), error_msg=msg)
            logger.warning("增量成员 %s list 拉取失败（%s），本次豁免其名下解除判定", uid, code)
        checked += 1
        if len(pending) >= 20:
            try:
                await _flush_pending()
            except Exception as exc:  # noqa: BLE001
                code, msg = _error_of(exc)
                logger.exception("增量新增对落库异常 task_id=%s", task_id)
                _mark_delta_failed(db, task_id, code or "INTERNAL", msg)
                return "failed"

    try:
        await _flush_pending()
    except Exception as exc:  # noqa: BLE001
        code, msg = _error_of(exc)
        logger.exception("增量新增对落库异常 task_id=%s", task_id)
        _mark_delta_failed(db, task_id, code or "INTERNAL", msg)
        return "failed"

    # 新增对已经刷新过标签。这里把全部有效客户再按本地 tag_ids 重算一遍，
    # 解除关系会从人数里拿掉。不为此再打企业微信。失败不影响增量任务成败。
    tag_rebuilt = 0
    try:
        tag_rebuilt = rebuild_customer_tags_from_follows(db, datetime.now())
    except Exception:  # noqa: BLE001
        logger.exception("增量结束重算客户标签失败 task_id=%s", task_id)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass

    # 规则组标签名称不在批量详情里。本轮新增客户优先，其余额度补旧客户。
    # 客户主数据已经提交；这里失败不影响增量任务成败。
    rule_n = await refresh_rule_tag_budget(db, client, touched_euids)

    # ---------------- ⑥ 收尾：success / partial / failed ----------------
    task = tracker.task
    task.end_time = datetime.now()
    n_fail = len(failed_members)
    # V1.05 FR-OPS-002：统一阈值分档（total=成员数，fail=list 失败成员数）
    task.status = final_task_status(n_total, n_total - n_fail, n_fail)
    task.remark = (
        f"增量同步：成员 {n_total - n_fail}/{n_total} 成功"
        f"{f'（{n_fail} 个成员 list 失败豁免）' if n_fail else ''}"
        f"{f'，跳过离职/不可见成员 {len(skipped_gone)}' if skipped_gone else ''}，"
        f"新增对 {new_pair_count}（follow +{follow_inserted}/~{follow_updated}），"
        f"解除对 {stale_pair_count}（客户软失效 {len(released_customers)}）"
        f"{f'，客户标签重算 {tag_rebuilt}' if tag_rebuilt else ''}"
        f"{f'，规则组标签补齐 {rule_n}' if rule_n else ''}"
    )[:255]
    db.add(task)
    tracker.commit()
    # 流失原因判定（0025）：本轮新增的解除事件立即判一次（交接可立判；员工删除
    # 需等次日 04:00 操作日志同步后由该任务尾部重判）。独立 try/except，不反噬任务。
    try:
        from app.loss_classify import run_classify_pending

        run_classify_pending(db)
    except Exception:  # noqa: BLE001
        logger.exception("流失原因判定异常 task_id=%s（不影响增量结果）", task_id)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    logger.info(
        "客户增量同步结束 task_id=%s status=%s members=%s/%s new_pairs=%s stale_pairs=%s",
        task_id, task.status, n_total - n_fail, n_total, new_pair_count, stale_pair_count,
    )
    return task.status
