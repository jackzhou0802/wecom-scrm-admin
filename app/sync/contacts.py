# -*- coding: utf-8 -*-
"""通讯录全量同步流程（同步引擎设计 §3.1）。

流程：
① department/list → 拉全量部门树
② 本地 upsert wecom_department（按 wecom_dept_id 唯一）；is_store/store_name 为本地
   维护字段，同步只更新企微侧字段，绝不覆盖门店标记
③ 按部门逐个 user/list（fetch_child=0）拉成员 → 同一成员多部门去重合并
④ upsert wecom_member（按 wecom_userid 唯一）+ wecom_member_dept（member_id+department_id 唯一）
⑤ 快照对比：企微侧已删除的部门/成员 status 置 0（软失效，保留历史）

幂等：全部按业务唯一键 upsert，重复执行不产生重复数据。
频控：ContactsClient 出站前经 RateLimiter（进程内信号量 + 最小间隔）。
失败重试：单对象调用经 call_with_retry 指数退避；单部门成员拉取失败不阻塞整体。
任务/日志：每对象写 wecom_sync_log（action + 错误码），任务统计随进度分批提交（可轮询进度）。

安全：所有落库错误信息经 sanitize_errmsg 脱敏（不含 token/secret）。
"""
import logging
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import WeComDepartment, WeComMember, WeComMemberDept, WeComSyncLog, WeComSyncTask
from app.sync.retry import call_with_retry
from app.sync.task_status import apply_final_status
from wecom_client.contacts import WeComApiError, sanitize_errmsg

logger = logging.getLogger("wecom.sync.contacts")

# 对象类型（wecom_sync_log.object_type）
OBJECT_DEPT = "department"
OBJECT_MEMBER = "member"

# 分批提交粒度：每处理 N 个对象提交一次任务进度（保证前端可轮询）
_FLUSH_EVERY = 50

OPERATOR = "admin"


def sync_root_dept_id() -> Optional[int]:
    """通讯录同步根部门（企微部门 id）。

    设置 ``SCRM_SYNC_ROOT_DEPT_ID`` 后只同步该部门及其全部下级；
    未设置则保持全量同步（单测默认走全量）。
    """
    raw = (os.getenv("SCRM_SYNC_ROOT_DEPT_ID") or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        logger.warning("SCRM_SYNC_ROOT_DEPT_ID=%s 不是整数，忽略并全量同步", raw)
        return None
    return value or None


def _filter_dept_subtree(raw: List[Dict[str, Any]], root_id: int) -> List[Dict[str, Any]]:
    """从部门列表中保留 root_id 自身及其全部下级。"""
    index = {int(d["id"]): d for d in raw if d.get("id") is not None}
    children: Dict[int, List[int]] = {}
    for wid, d in index.items():
        parent = d.get("parentid") or 0
        children.setdefault(int(parent), []).append(wid)
    if root_id not in index:
        return []
    kept: List[Dict[str, Any]] = []
    stack = [root_id]
    seen: Set[int] = set()
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        kept.append(index[cur])
        stack.extend(children.get(cur, []))
    return kept


# ---------------------------------------------------------------------------
# 任务进度跟踪器：统计 + 对象日志缓冲 + 分批落库
# ---------------------------------------------------------------------------
class _TaskTracker:
    def __init__(self, db: Session, task_id: int, flush_every: int = _FLUSH_EVERY,
                 count_task: bool = True) -> None:
        self.db = db
        self.task_id = task_id
        self.flush_every = flush_every
        # count_task=False（W10 T5 shard 并发专用）：仅本地记账 + 缓冲对象日志，
        # 不读写共享 wecom_sync_task 行——并发 worker 各持独立 Session，避免
        # 并发写同一任务行造成丢失更新/行锁竞争；计数由主协程 gather 后串行回写。
        self.count_task = count_task
        self._pending: List[WeComSyncLog] = []
        self._since_flush = 0
        self._local_total = 0
        self._local_success = 0
        self._local_fail = 0
        self.now = datetime.now()

    @property
    def task(self) -> WeComSyncTask:
        task = self.db.get(WeComSyncTask, self.task_id)
        if task is None:
            raise RuntimeError(f"同步任务 #{self.task_id} 不存在")
        return task

    def add_total(self, count: int) -> None:
        """扩大总对象数（部门树/成员数在拉取后才能确定，分阶段累加）。"""
        if count:
            self._local_total += count
            if self.count_task:
                self.task.total = (self.task.total or 0) + count
                self.db.add(self.task)

    def log(
        self,
        object_type: str,
        object_key: Any,
        action: str,
        ok: bool,
        error_code: Optional[str] = None,
        error_msg: Optional[str] = None,
    ) -> None:
        """记录一个对象的处理结果并累加任务统计。"""
        if self.count_task:
            task = self.task
            if ok:
                task.success = (task.success or 0) + 1
            else:
                task.fail = (task.fail or 0) + 1
        if ok:
            self._local_success += 1
        else:
            self._local_fail += 1
        self._pending.append(
            WeComSyncLog(
                sync_task_id=self.task_id,
                object_type=object_type,
                object_key=str(object_key)[:64],
                action=action,
                status=1 if ok else 0,
                error_code=str(error_code)[:32] if error_code is not None else None,
                error_msg=sanitize_errmsg(error_msg, limit=255),
                sync_time=self.now,
            )
        )
        self._since_flush += 1
        if self._since_flush >= self.flush_every:
            self.commit()

    def counts(self) -> Tuple[int, int, int]:
        """本地累计 (total, success, fail)——count_task=False 时供主协程串行回写。"""
        return self._local_total, self._local_success, self._local_fail

    def commit(self) -> None:
        """提交缓冲的日志与任务统计。"""
        if self._pending:
            self.db.add_all(self._pending)
            self._pending.clear()
        self.db.commit()
        self._since_flush = 0


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _mark_task_failed(db: Session, task_id: int, error_code: Optional[str], error_msg: Optional[str]) -> None:
    """任务级失败：回滚未提交变更后落失败状态（remark 脱敏）。

    同时补一条对象级失败日志（object_key="*" 代表整体拉取失败），
    保证「查看日志」不为空、错误码可追溯。
    """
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
            object_type=OBJECT_DEPT,
            object_key="*",
            action="skip",
            status=0,
            error_code=str(error_code)[:32] if error_code is not None else None,
            error_msg=sanitize_errmsg(error_msg, limit=255),
            sync_time=datetime.now(),
        )
    )
    db.commit()
    logger.error("同步任务 #%s 失败：%s", task_id, task.remark)


def _error_of(exc: BaseException) -> tuple:
    """从异常中提取 (errcode, errmsg)——errcode 转字符串、errmsg 脱敏。"""
    if isinstance(exc, WeComApiError):
        code = str(exc.errcode) if exc.errcode is not None else None
        return code, exc.errmsg
    return None, f"{type(exc).__name__}（详见服务日志）"


def _parse_dept(d: Dict[str, Any]) -> Dict[str, Any]:
    """归一企微部门字段：parentid 缺省/0 → None（根）。"""
    raw_parent = d.get("parentid")
    return {
        "wecom_dept_id": int(d["id"]),
        "name": str(d.get("name") or f"部门{d['id']}")[:128],
        "wecom_parent_id": int(raw_parent) if raw_parent else None,
        "order_no": int(d.get("order") or 0),
    }


def _member_status(u: Dict[str, Any]) -> int:
    """企微成员状态归一：1 在职 / 0 离职。

    企微 status：1 已激活 / 2 已禁用 / 4 未激活 / 5 退出企业；
    enabled=false（被管理员禁用）同样视为离职。
    """
    if u.get("status") == 5 or u.get("enabled") is False:
        return 0
    return 1


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
async def run_contacts_sync(db: Session, client: Any, task_id: int) -> str:
    """执行通讯录全量同步（阻塞至完成）。返回任务最终状态。

    - client：ContactsClient 或任意实现 list_departments/list_dept_user_detail 的可 mock 对象
    - 部门树拉取失败（授权类/网络类）→ 任务直接 failed
    - 单部门成员拉取失败 → 记对象级失败日志，继续其余部门（partial 兜底）
    """
    tracker = _TaskTracker(db, task_id)
    task = tracker.task
    logger.info("通讯录同步开始 task_id=%s", task_id)

    # ---------------- ① 拉部门树（可限定根部门及其下级）----------------
    root_id = sync_root_dept_id()
    if root_id:
        logger.info("通讯录同步范围 task_id=%s 根部门=%s（含全部下级）", task_id, root_id)

    async def _load_departments() -> List[Dict[str, Any]]:
        if root_id is None:
            return await client.list_departments()
        try:
            scoped = await client.list_departments(root_id)
        except TypeError:
            # 旧 mock 不接收 dept_id：拉全量后本地裁剪
            scoped = await client.list_departments()
        return _filter_dept_subtree(scoped, root_id)

    try:
        raw_depts: List[Dict[str, Any]] = await call_with_retry(_load_departments)
    except WeComApiError as exc:
        code, msg = _error_of(exc)
        _mark_task_failed(db, task_id, code, msg)
        return "failed"
    except Exception as exc:  # noqa: BLE001
        code, msg = _error_of(exc)
        logger.exception("部门树拉取异常 task_id=%s", task_id)
        _mark_task_failed(db, task_id, code, msg)
        return "failed"

    depts = [_parse_dept(d) for d in raw_depts if d.get("id") is not None]
    if root_id is not None and not any(d["wecom_dept_id"] == root_id for d in depts):
        _mark_task_failed(
            db, task_id, "SCOPE",
            f"未找到企微部门 {root_id} 或其下级，已中止，未改动已有部门",
        )
        return "failed"
    tracker.add_total(len(depts))

    # ---------------- ② upsert 部门（wecom_dept_id 唯一）----------------
    seen_dept_ids: Set[int] = set()
    local_ids: Dict[int, int] = {}  # wecom_dept_id -> 本地 id
    dept_rows: Dict[int, WeComDepartment] = {}
    for d in depts:
        wid = d["wecom_dept_id"]
        seen_dept_ids.add(wid)
        row = db.execute(
            select(WeComDepartment).where(WeComDepartment.wecom_dept_id == wid)
        ).scalar_one_or_none()
        if row is None:
            row = WeComDepartment(
                wecom_dept_id=wid,
                name=d["name"],
                wecom_parent_id=d["wecom_parent_id"],
                order_no=d["order_no"],
                status=1,
                sync_time=tracker.now,
                creator=OPERATOR,
                updater=OPERATOR,
            )
            db.add(row)
            db.flush()  # 取自增 id 供父引用解析
            action = "insert"
        else:
            changed = (
                row.name != d["name"]
                or row.wecom_parent_id != d["wecom_parent_id"]
                or row.order_no != d["order_no"]
                or row.status != 1
            )
            if changed:
                row.name = d["name"]
                row.wecom_parent_id = d["wecom_parent_id"]
                row.order_no = d["order_no"]
                row.status = 1
                row.sync_time = tracker.now
                row.updater = OPERATOR
                db.add(row)
                action = "update"
            else:
                action = "skip"
                row.sync_time = tracker.now
                db.add(row)
        dept_rows[wid] = row
        local_ids[wid] = row.id
        tracker.log(OBJECT_DEPT, wid, action, ok=True)

    # 第二遍：解析本地 parent_id（父部门此时均已存在本地行）
    for wid, row in dept_rows.items():
        parent_local_id = local_ids.get(row.wecom_parent_id) if row.wecom_parent_id is not None else None
        if row.parent_id != parent_local_id:
            row.parent_id = parent_local_id
            db.add(row)
    db.flush()

    # ---------------- ⑤a 部门快照对比：企微侧已删除 → status=0 ----------------
    stale_depts: Sequence[WeComDepartment] = db.execute(
        select(WeComDepartment).where(
            WeComDepartment.status == 1, WeComDepartment.wecom_dept_id.notin_(seen_dept_ids)
        )
    ).scalars().all()
    if stale_depts:
        tracker.add_total(len(stale_depts))
    for row in stale_depts:
        row.status = 0
        row.sync_time = tracker.now
        row.updater = OPERATOR
        db.add(row)
        tracker.log(OBJECT_DEPT, row.wecom_dept_id, "delete", ok=True)
    tracker.commit()
    logger.info(
        "部门阶段完成 task_id=%s 部门=%s 失效=%s", task_id, len(depts), len(stale_depts)
    )

    # ---------------- ③ 拉成员 ----------------
    # 限定根部门时一次 fetch_child=1，避免按 800+ 部门逐个拉取、写库前长时间 0 人。
    member_data: Dict[str, Dict[str, Any]] = {}
    relation_data: Dict[str, Set[int]] = {}  # userid -> 企微部门 id 集合
    if root_id is not None:
        dept_fetches = [(root_id, 1)]
    else:
        dept_fetches = [(wid, 0) for wid in sorted(local_ids.keys())]
    member_fetch_failed = False
    for wid, fetch_child in dept_fetches:
        try:
            try:
                users = await call_with_retry(
                    lambda w=wid, fc=fetch_child: client.list_dept_user_detail(w, fetch_child=fc)
                )
            except TypeError:
                # 旧签名客户端（无 fetch_child 形参，鸭子类型）回退单参调用；
                # W29：回退调用同样要被下方异常处理覆盖——此前 WeComApiError
                # 会从 except TypeError 分支内击穿 try，导致引擎整体中断
                users = await call_with_retry(lambda w=wid: client.list_dept_user_detail(w))
        except WeComApiError as exc:
            code, msg = _error_of(exc)
            member_fetch_failed = True
            tracker.log(OBJECT_DEPT, wid, "skip", ok=False, error_code=code, error_msg=msg)
            continue
        except Exception as exc:  # noqa: BLE001
            code, msg = _error_of(exc)
            member_fetch_failed = True
            logger.exception("部门 %s 成员拉取异常 task_id=%s", wid, task_id)
            tracker.log(OBJECT_DEPT, wid, "skip", ok=False, error_code=code, error_msg=msg)
            continue
        logger.info("部门 %s 成员拉取 %s 人 fetch_child=%s task_id=%s", wid, len(users), fetch_child, task_id)
        for u in users:
            uid = u.get("userid")
            if not uid:
                continue
            member_data[uid] = u  # 多部门重复出现，覆盖为最新数据
            dept_list = u.get("department")
            if isinstance(dept_list, list) and dept_list:
                relation_data.setdefault(uid, set()).update(int(x) for x in dept_list if x)
            else:
                relation_data.setdefault(uid, set()).add(wid)

    tracker.add_total(len(member_data))

    # ---------------- ④ upsert 成员 + 成员部门关系 ----------------
    seen_userids: Set[str] = set()
    for uid, u in member_data.items():
        seen_userids.add(uid)
        dept_ids = sorted(relation_data.get(uid) or set())
        main_wecom_dept = u.get("main_department")
        if main_wecom_dept is None and dept_ids:
            main_wecom_dept = dept_ids[0]
        main_local_id = local_ids.get(main_wecom_dept) if main_wecom_dept is not None else None
        is_leader = 1 if u.get("is_leader_in_dept") else 0
        new_status = _member_status(u)
        # 变更检测不含 sync_time（每次同步必然刷新，不作为“有变化”的依据）
        fields = {
            "name": str(u.get("name") or uid)[:128],
            "avatar": (u.get("avatar") or None),
            "mobile": (str(u.get("mobile"))[:32] if u.get("mobile") else None),
            "position": (str(u.get("position"))[:128] if u.get("position") else None),
            "department_id": main_local_id,
            "is_leader": is_leader,
            "status": new_status,
        }
        row = db.execute(
            select(WeComMember).where(WeComMember.wecom_userid == uid)
        ).scalar_one_or_none()
        if row is None:
            row = WeComMember(
                wecom_userid=uid, creator=OPERATOR, updater=OPERATOR,
                sync_time=tracker.now, **fields
            )
            db.add(row)
            db.flush()
            action = "insert"
        else:
            changed = any(getattr(row, k) != v for k, v in fields.items())
            if changed:
                for k, v in fields.items():
                    setattr(row, k, v)
                row.sync_time = tracker.now
                row.updater = OPERATOR
                db.add(row)
                action = "update"
            else:
                action = "skip"
                row.sync_time = tracker.now
                db.add(row)

        # 成员-部门关系 upsert（member_id + department_id 唯一）；
        # 本次快照未再出现的关系物理删除（关系表无状态字段，成员表保留软失效历史）
        current_pairs: Set[int] = {local_ids[w] for w in dept_ids if w in local_ids}
        existing_pairs: Set[int] = set(
            db.execute(
                select(WeComMemberDept.department_id).where(WeComMemberDept.member_id == row.id)
            ).scalars().all()
        )
        for dept_local_id in current_pairs - existing_pairs:
            db.add(WeComMemberDept(member_id=row.id, department_id=dept_local_id))
        for dept_local_id in existing_pairs - current_pairs:
            db.execute(
                WeComMemberDept.__table__.delete().where(
                    WeComMemberDept.member_id == row.id,
                    WeComMemberDept.department_id == dept_local_id,
                )
            )
        tracker.log(OBJECT_MEMBER, uid, action, ok=True)

    # 成员接口整批失败时不要把已有在职员工打成失效
    if member_fetch_failed and not seen_userids:
        tracker.commit()
        _mark_task_failed(db, task_id, "MEMBER", "成员接口拉取失败，已中止，未改动已有员工")
        return "failed"  # 函数契约 -> str（性能审查 P3-10：原返回 ORM 对象）

    # ---------------- ⑤b 成员快照对比：企微侧已删除 → status=0 ----------------
    stale_members: Sequence[WeComMember] = db.execute(
        select(WeComMember).where(
            WeComMember.status == 1, WeComMember.wecom_userid.notin_(seen_userids)
        )
    ).scalars().all()
    if stale_members:
        tracker.add_total(len(stale_members))
    for row in stale_members:
        row.status = 0
        row.sync_time = tracker.now
        row.updater = OPERATOR
        db.add(row)
        tracker.log(OBJECT_MEMBER, row.wecom_userid, "delete", ok=True)
    tracker.commit()

    # ---------------- 任务收尾 ----------------
    task = tracker.task
    task.end_time = datetime.now()
    # V1.05 FR-OPS-002：统一阈值分档（success/partial/failed，见 app/sync/task_status.py）
    apply_final_status(task)
    db.add(task)
    db.commit()
    logger.info(
        "通讯录同步结束 task_id=%s status=%s total=%s success=%s fail=%s",
        task_id, task.status, task.total, task.success, task.fail,
    )
    return task.status
