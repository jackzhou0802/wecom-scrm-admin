# -*- coding: utf-8 -*-
"""客户标签名称（92114 type=2 个人标签 / type=3 规则组标签的 tag_name）。

规则组标签库接口不能调用，名称只能从客户详情来。批量客户详情只返回标签 id。
同一个规则组标签 id（st 开头）在所有客户上共用一个名称，所以按标签补名称，
不按 62 万联系行逐个打 92114。个人标签（type=2）无 tag_id，只在详情里出现，
与规则组标签同一次读取即可带出，共用本落库表（tag_type 区分，group_name 存分组名）。

客户增量 / 全量 / 初始化结束时调用 refresh_rule_tag_budget：
先把库里的 st 标签 id 收齐，再按「一个客户能带出多种标签」去拉详情。
单轮详情调用上限 SCRM_RULE_TAG_SYNC_BUDGET（默认 2000）。
"""
import json
import logging
import os
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import (
    WeComCustomerFollow,
    WeComCustomerRuleTag,
    WeComCustomerRuleTagState,
    WeComRuleTagName,
    WeComRuleTagScan,
)
from app.sync.retry import call_with_retry
from wecom_client.contacts import WeComApiError

logger = logging.getLogger("wecom.sync.rule_tags")

RULE_TAG_TTL_DAYS = max(0, int(os.getenv("SCRM_RULE_TAG_TTL_DAYS", "7")))
RULE_TAG_FAIL_TTL_MINUTES = max(1, int(os.getenv("SCRM_RULE_TAG_FAIL_TTL_MINUTES", "10")))
RULE_TAG_SYNC_BUDGET = max(0, int(os.getenv("SCRM_RULE_TAG_SYNC_BUDGET", "2000")))
_SCAN_ID = 1


def tag_names_by_user(data: Dict[str, Any]) -> Dict[str, List[tuple]]:
    """从 92114 响应里取出各跟进人的个人标签（type=2）与规则组标签（type=3）。

    返回 ``{跟进人 userid: [(tag_type, group_name, tag_name), ...]}``；
    个人标签带分组名，规则组标签不保留规则组名称（group_name=None）。
    企业标签（type=1）走企业标签库管道，这里不收。
    """
    by_user: Dict[str, List[tuple]] = {}
    for fu in data.get("follow_user") or []:
        userid = fu.get("userid")
        if not userid:
            continue
        items: List[tuple] = []
        seen = set()
        for tag in fu.get("tags") or []:
            try:
                tag_type = int(tag.get("type") or 0)
            except (TypeError, ValueError):
                continue
            if tag_type not in (2, 3):
                continue
            name = str(tag.get("tag_name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            group = str(tag.get("group_name") or "").strip() or None
            if tag_type == 3:
                group = None
            items.append((tag_type, group, name))
        if items:
            by_user[str(userid)] = items
    return by_user


def type3_catalog(data: Dict[str, Any]) -> Dict[str, str]:
    """从 92114 取出规则组标签 id → 名称。没有 tag_id 的个人标签不收。"""
    found: Dict[str, str] = {}
    for fu in data.get("follow_user") or []:
        for tag in fu.get("tags") or []:
            try:
                tag_type = int(tag.get("type") or 0)
            except (TypeError, ValueError):
                continue
            if tag_type != 3:
                continue
            tag_id = str(tag.get("tag_id") or "").strip()
            name = str(tag.get("tag_name") or "").strip()
            if tag_id and name:
                found[tag_id] = name
    return found


def _st_ids(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    try:
        values = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [str(item) for item in values or [] if str(item).startswith("st")]


def lookup_rule_tag_names(db: Session, tag_ids: Sequence[str]) -> Dict[str, str]:
    """本页规则组标签 id 对应的名称。只查这几个 id。"""
    ids = [tag_id for tag_id in dict.fromkeys(tag_ids) if str(tag_id).startswith("st")]
    if not ids:
        return {}
    rows = db.execute(
        select(WeComRuleTagName.tag_id, WeComRuleTagName.tag_name).where(
            WeComRuleTagName.tag_id.in_(ids),
            WeComRuleTagName.tag_name.isnot(None),
            WeComRuleTagName.tag_name != "",
        )
    ).all()
    return {tag_id: name for tag_id, name in rows if name}


def persist_rule_tag_names(
    db: Session, external_userid: str, by_user: Dict[str, List[tuple]], *, commit: bool = True,
) -> None:
    """整客户删除重插标签名称，并写 state。空结果也写 state，避免反复拉取。

    ``by_user``：``{跟进人 userid: [(tag_type, group_name, tag_name), ...]}``（同
    tag_names_by_user 返回格式）。写入放在保存点里。commit=False 时并入调用方事务
    （事件消费），失败只撤销标签写入。
    """
    with db.begin_nested():
        db.execute(
            WeComCustomerRuleTag.__table__.delete().where(
                WeComCustomerRuleTag.external_userid == external_userid
            )
        )
        now = datetime.now()
        rows = [
            WeComCustomerRuleTag(
                external_userid=external_userid,
                follow_userid=userid,
                group_name=group,
                tag_name=name,
                tag_type=tag_type,
                fetched_at=now,
            )
            for userid, items in by_user.items()
            for tag_type, group, name in items
            if (name or "").strip()
        ]
        if rows:
            db.add_all(rows)
        state = db.get(WeComCustomerRuleTagState, external_userid)
        if state is None:
            state = WeComCustomerRuleTagState(external_userid=external_userid)
            db.add(state)
        state.fetched_at = now
        state.tag_count = len(rows)
    if commit:
        db.commit()


def mark_rule_tag_failed(
    db: Optional[Session], external_userid: str, *, commit: bool = True,
) -> None:
    """拉取失败：tag_count=-1，短时间内不再被同步任务选中。不回滚外层客户同步事务。"""
    if db is None:
        return
    try:
        with db.begin_nested():
            state = db.get(WeComCustomerRuleTagState, external_userid)
            if state is None:
                state = WeComCustomerRuleTagState(external_userid=external_userid)
                db.add(state)
            state.fetched_at = datetime.now()
            state.tag_count = -1
        if commit:
            db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("规则组标签失败状态写入失败 external_userid=%s", external_userid, exc_info=True)


def upsert_rule_tag_catalog(
    db: Session, mapping: Dict[str, str], *, commit: bool = True,
) -> None:
    """写入规则组标签 id → 名称。同一次详情里带出的标签一起落库。"""
    usable = {tag_id: name.strip() for tag_id, name in mapping.items() if tag_id and (name or "").strip()}
    if not usable:
        return
    now = datetime.now()
    with db.begin_nested():
        existing = {
            row.tag_id: row
            for row in db.execute(
                select(WeComRuleTagName).where(WeComRuleTagName.tag_id.in_(list(usable)))
            ).scalars()
        }
        for tag_id, name in usable.items():
            row = existing.get(tag_id)
            if row is None:
                db.add(WeComRuleTagName(tag_id=tag_id, tag_name=name, fetched_at=now))
            else:
                row.tag_name = name
                row.fetched_at = now
    if commit:
        db.commit()


def _remember_tag_ids(db: Session, samples: Dict[str, str], *, commit: bool) -> None:
    """记下还没有名称的规则组标签 id，并留一个能带出它的客户。"""
    if not samples:
        return
    with db.begin_nested():
        existing = set(db.execute(
            select(WeComRuleTagName.tag_id).where(WeComRuleTagName.tag_id.in_(list(samples)))
        ).scalars())
        now_rows = [
            WeComRuleTagName(tag_id=tag_id, tag_name=None, sample_external_userid=euid, fetched_at=None)
            for tag_id, euid in samples.items() if tag_id not in existing
        ]
        if now_rows:
            db.add_all(now_rows)
    if commit:
        db.commit()


def _scan_due(db: Session) -> bool:
    row = db.get(WeComRuleTagScan, _SCAN_ID)
    if row is None or row.scanned_at is None:
        return True
    return row.scanned_at < datetime.now() - timedelta(days=1)


def _mark_scanned(db: Session, *, commit: bool) -> None:
    with db.begin_nested():
        row = db.get(WeComRuleTagScan, _SCAN_ID)
        if row is None:
            row = WeComRuleTagScan(id=_SCAN_ID)
            db.add(row)
        row.scanned_at = datetime.now()
    if commit:
        db.commit()


def _collect_unknown_from_follows(db: Session, euids: Optional[Sequence[str]] = None) -> Dict[str, str]:
    """跟进关系上的 st 标签 id → 一个还带着它的客户。已有名称的跳过。"""
    known = set(db.execute(
        select(WeComRuleTagName.tag_id).where(
            WeComRuleTagName.tag_name.isnot(None),
            WeComRuleTagName.tag_name != "",
        )
    ).scalars())
    stmt = select(WeComCustomerFollow.external_userid, WeComCustomerFollow.tag_ids).where(
        WeComCustomerFollow.status == 1,
        WeComCustomerFollow.tag_ids.isnot(None),
        WeComCustomerFollow.tag_ids.contains('"st'),
    )
    if euids is not None:
        wanted = [euid for euid in euids if euid]
        if not wanted:
            return {}
        stmt = stmt.where(WeComCustomerFollow.external_userid.in_(wanted))
    found: Dict[str, str] = {}
    for euid, raw in db.execute(stmt).yield_per(2000):
        for tag_id in _st_ids(raw):
            if tag_id in known or tag_id in found:
                continue
            found[tag_id] = euid
    return found


def _pending_samples(db: Session, limit: int) -> Dict[str, str]:
    """上次没收齐名称、并且过了失败冷却的标签。"""
    if limit <= 0:
        return {}
    fail_cutoff = datetime.now() - timedelta(minutes=RULE_TAG_FAIL_TTL_MINUTES)
    rows = db.execute(
        select(WeComRuleTagName.tag_id, WeComRuleTagName.sample_external_userid).where(
            or_(WeComRuleTagName.tag_name.is_(None), WeComRuleTagName.tag_name == ""),
            or_(WeComRuleTagName.fetched_at.is_(None), WeComRuleTagName.fetched_at < fail_cutoff),
            WeComRuleTagName.sample_external_userid.isnot(None),
        ).limit(limit)
    ).all()
    return {tag_id: euid for tag_id, euid in rows if tag_id and euid}


def _touch_tags(db: Session, tag_ids: Sequence[str], *, commit: bool) -> None:
    if not tag_ids:
        return
    now = datetime.now()
    with db.begin_nested():
        for row in db.execute(
            select(WeComRuleTagName).where(WeComRuleTagName.tag_id.in_(list(tag_ids)))
        ).scalars():
            row.fetched_at = now
    if commit:
        db.commit()


async def refresh_rule_tag_budget(
    db: Session, client: Any, prefer: Sequence[str], *,
    budget: Optional[int] = None, commit: bool = True, scan: bool = True,
) -> int:
    """按标签补齐规则组标签名称。没有 get_contact 的客户端直接跳过。

    一次客户详情会带出该客户身上的全部规则组标签。连续 3 次企微失败就停。
    返回成功打到详情的次数。异常不向外抛。
    """
    if not hasattr(client, "get_contact"):
        return 0
    limit = RULE_TAG_SYNC_BUDGET if budget is None else max(0, budget)
    if limit <= 0:
        return 0
    try:
        samples: Dict[str, str] = {}
        if scan and _scan_due(db):
            samples.update(_collect_unknown_from_follows(db))
            _remember_tag_ids(db, samples, commit=commit)
            _mark_scanned(db, commit=commit)
        if prefer:
            extra = _collect_unknown_from_follows(db, prefer)
            _remember_tag_ids(db, extra, commit=commit)
            samples.update(extra)
        if len(samples) < limit:
            for tag_id, euid in _pending_samples(db, limit).items():
                samples.setdefault(tag_id, euid)
    except Exception:  # noqa: BLE001
        logger.warning("规则组标签补齐收集标签 id 失败", exc_info=True)
        if commit:
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        return 0
    by_euid: Dict[str, List[str]] = {}
    for tag_id, euid in samples.items():
        by_euid.setdefault(euid, []).append(tag_id)
    done = 0
    fail_streak = 0
    calls = 0
    for euid, tag_ids in by_euid.items():
        if calls >= limit:
            break
        calls += 1
        try:
            data = await call_with_retry(lambda eid=euid: client.get_contact(eid))
        except WeComApiError as exc:
            logger.warning("同步补齐规则组标签失败 external_userid=%s errcode=%s", euid, exc.errcode)
            _touch_tags(db, tag_ids, commit=commit)
            fail_streak += 1
        except Exception:  # noqa: BLE001
            logger.warning("同步补齐规则组标签异常 external_userid=%s", euid, exc_info=True)
            _touch_tags(db, tag_ids, commit=commit)
            fail_streak += 1
        else:
            if data.get("errcode") not in (None, 0):
                _touch_tags(db, tag_ids, commit=commit)
                fail_streak += 1
            else:
                try:
                    catalog = type3_catalog(data)
                    upsert_rule_tag_catalog(db, catalog, commit=commit)
                    missed = [tag_id for tag_id in tag_ids if tag_id not in catalog]
                    _touch_tags(db, missed, commit=commit)
                    done += 1
                    fail_streak = 0
                except Exception:  # noqa: BLE001
                    logger.warning("规则组标签名称落库失败 external_userid=%s", euid, exc_info=True)
                    fail_streak += 1
        if fail_streak >= 3:
            logger.warning("规则组标签补齐连续 %d 次失败，本轮停止（已成功 %d 次详情）", fail_streak, done)
            break
    logger.info("规则组标签补齐完成 详情 %d 次 / 计划客户 %d", done, len(by_euid))
    return done


async def refresh_rule_tags_remaining(
    db: Session, client: Any, *, batch: Optional[int] = None, rounds: int = 30,
) -> int:
    """把还没有名称的规则组标签尽量补齐。

    先把跟进关系上新出现的 st 标签记进目录，再按额度一轮轮拉客户详情。
    某一轮没有成功打到详情就停：目录已经补完，或连续失败停了。
    一轮里多个标签可以落在同一个客户上，所以成功次数可以小于额度，这不算补完。
    默认最多 30 轮，每轮沿用 SCRM_RULE_TAG_SYNC_BUDGET。
    """
    limit = RULE_TAG_SYNC_BUDGET if batch is None else max(0, batch)
    if limit <= 0 or not hasattr(client, "get_contact"):
        return 0
    try:
        samples = _collect_unknown_from_follows(db)
        _remember_tag_ids(db, samples, commit=True)
    except Exception:  # noqa: BLE001
        logger.warning("规则组标签全量收集标签 id 失败", exc_info=True)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    total = 0
    for _ in range(max(1, rounds)):
        n = await refresh_rule_tag_budget(db, client, [], budget=limit, scan=False)
        total += n
        if n <= 0:
            break
    logger.info("规则组标签全量补齐完成，详情 %d 次", total)
    return total
