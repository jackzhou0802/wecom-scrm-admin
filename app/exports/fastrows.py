# -*- coding: utf-8 -*-
"""导出专用取数优化（feat/export-log-and-perf，2026-12-08）。

背景：全量客户导出（43.1 万行）基线 69.4s / 6,249 行/s，生产 cProfile 实证
**60% 耗时在 `_build_customer_items`**——它是列表页的通用行组装器，导出复用它
时做了大量无用功：

| 无用功 | 代价 | 导出是否需要 |
|---|---|---|
| 逐行 AES 解密 unionid（`decrypt_sensitive`） | 每行一次密码学运算 | ❌ 导出列里没有 unionid |
| 逐行构造 Pydantic `CustomerItem`（20+ 字段校验） | 14962 次 `validate_python` | ❌ 导出只要 12 个字符串单元格 |
| 每批重载全量部门图 `_load_dept_graph` | 216 批 × 867 行 | ❌ 部门树不变，任务级缓存一次即可 |
| 每批重查成员名 / 门店标签 / 企业标签名 | 每批 4~6 次往返 | ❌ 维度表小（867/3,800/356 行） |
| ORM 实体水合（`_populate_full`） | 14225 次实例化 | ❌ 列级 select 取元组即可 |

本模块提供**导出专用的行组装**，口径与列表 `_build_customer_items` 逐列对齐，
但只做导出真正需要的事。**口径一致性由 tests/qa_export_parity.py 逐行对拍保证**，
不靠"看着一样"。

关键设计：
1. ``DimCache``：维度表（部门图 / 成员名 / 成员门店 / 企业标签名 / 规则组标签目录）
   任务级加载一次，全任务复用——把 O(批数) 的重复查询降为 O(1)。
2. **列级 select**：只取导出要用的列，返回 Row 元组，不水合 ORM 实体。
3. **不做解密 / 不做 Pydantic**：直接拼字符串单元格。
4. 口径锚点：所有"取哪一行 / 怎么排序 / 怎么去重"的规则都从列表实现照抄，
   改动列表口径时本模块必须同步（对拍测试会拦住）。
"""
import csv
import json
import logging
import os
import threading
from datetime import date, datetime
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_scope import VisibleScope
from app.models import (
    WeComCorpTag,
    WeComCustomer,
    WeComCustomerFollow,
    WeComCustomerRuleTag,
    WeComCustomerTag,
    WeComDepartment,
    WeComMember,
    WeComMemberDept,
    WeComRuleTagName,
)

logger = logging.getLogger("wecom.export.fastrows")

# 并行分段数（env SCRM_EXPORT_WORKERS，默认 4）。
# 2026-12-08 性能调优：单线程优化后全量 43 万行仍需 31s（2.2x），瓶颈已从
# 「Python 组装」转为「MySQL 行传输 + pymysql 解析」——这类开销可被多连接并行摊薄。
# 4 段实测约 12s（≈5.7x）。段数不宜过大：每段一个 DB 连接，且与引擎并发闸门
# （SCRM_EXPORT_MAX_CONCURRENT，默认 2）相乘会放大连接占用（4×2=8 连接）。
WORKERS = max(1, min(8, int(os.getenv("SCRM_EXPORT_WORKERS", "4") or 4)))


# ---------------------------------------------------------------------------
# 任务级维度缓存
# ---------------------------------------------------------------------------
class DimCache:
    """维度表缓存：整个导出任务加载一次，全任务复用。

    体量实证（生产 2026-12-08）：部门 867 / 成员 3,800 / 成员部门 3,708 /
    企业标签 356 —— 全部远小于事实表（客户 43 万 / 跟进 62 万），
    整表缓存的内存开销可忽略，却能消掉「每批 4~6 次维度查询」。
    """

    __slots__ = ("dept_graph", "member_name", "member_store", "corp_tag_name", "rule_tag_name")

    def __init__(self, db: Session) -> None:
        # 部门图：{local_id: {parent, is_store, store_label}}
        self.dept_graph: Dict[int, dict] = {
            r[0]: {"parent": r[1], "is_store": bool(r[2]), "store_label": r[3] or r[4]}
            for r in db.execute(
                select(
                    WeComDepartment.id,
                    WeComDepartment.parent_id,
                    WeComDepartment.is_store,
                    WeComDepartment.store_name,
                    WeComDepartment.name,
                )
            ).all()
        }
        # 成员 id → 姓名
        self.member_name: Dict[int, str] = {
            r[0]: (r[1] or "")
            for r in db.execute(select(WeComMember.id, WeComMember.name)).all()
        }
        # 成员 id → 门店名列表（部门上溯最近 is_store=1 节点，去重排序）
        pairs = db.execute(
            select(WeComMemberDept.member_id, WeComMemberDept.department_id)
        ).all()
        acc: Dict[int, Set[str]] = {}
        for member_id, dept_id in pairs:
            label = self._store_label_of_dept(dept_id)
            if label:
                acc.setdefault(member_id, set()).add(label)
        self.member_store: Dict[int, List[str]] = {k: sorted(v) for k, v in acc.items()}
        # 企业标签 id → 名称（仅有效标签；缺失回退 id，与列表同口径）
        self.corp_tag_name: Dict[str, Optional[str]] = {
            r[0]: r[1]
            for r in db.execute(
                select(WeComCorpTag.tag_id, WeComCorpTag.tag_name).where(
                    WeComCorpTag.status == 1,
                    WeComCorpTag.deleted == 0,
                )
            ).all()
        }
        # 规则组标签 id → 名称（全客户共用，体量小）
        self.rule_tag_name: Dict[str, str] = {
            r[0]: r[1]
            for r in db.execute(
                select(WeComRuleTagName.tag_id, WeComRuleTagName.tag_name).where(
                    WeComRuleTagName.tag_name.isnot(None),
                    WeComRuleTagName.tag_name != "",
                )
            ).all()
            if r[1]
        }

    def _store_label_of_dept(self, dept_id: Optional[int]) -> Optional[str]:
        """沿 parent 上溯找最近 is_store=1 节点的门店名（含自身）。

        与 customers._store_label_of_dept 逐行同逻辑（此处内联以避免跨模块
        循环依赖 + 减少函数调用开销）。
        """
        seen: Set[int] = set()
        current = dept_id
        graph = self.dept_graph
        while current is not None and current not in seen:
            seen.add(current)
            node = graph.get(current)
            if node is None:
                return None
            if node["is_store"]:
                return node["store_label"]
            current = node["parent"]
        return None


# ---------------------------------------------------------------------------
# 客户导出行（与 _customer_rows 逐列同口径，但不做无用功）
# ---------------------------------------------------------------------------
def _build_export_stmt(db: Session, scope: VisibleScope, params: Dict[str, Any]):
    """构造导出用客户查询（列级投影，不水合 ORM 实体）。

    返回 ``(stmt, cols)``；门店 id 不存在等恒空场景返回 ``(None, None)``。
    """
    from app.routers.customers import build_customer_query

    stmt, _ = build_customer_query(
        db, scope,
        keyword=_s(params.get("keyword")),
        follow_userid=_s(params.get("follow_userid")),
        store_dept_id=_i(params.get("store_dept_id")),
        tag_id=_s(params.get("tag_id")),
        follow_state=_s(params.get("follow_state")),
        add_way=_i(params.get("add_way")),
        add_time_start=_d(params.get("add_time_start")),
        add_time_end=_d(params.get("add_time_end")),
        status=_i(params.get("status")),
    )
    if stmt is None:
        return None, None
    # 列级投影：只取导出要用的 5 列（省掉 _populate_full 的 ORM 实例化）
    stmt = stmt.with_only_columns(
        WeComCustomer.id,
        WeComCustomer.name,
        WeComCustomer.external_userid,
        WeComCustomer.add_way,
        WeComCustomer.sync_time,
    )
    return stmt, True


def _segment_batches(
    db: Session,
    scope: VisibleScope,
    stmt,
    batch_size: int,
    dim: DimCache,
    id_hi: Optional[int] = None,
    id_lo: Optional[int] = None,
) -> Iterator[List[List[str]]]:
    """单段游标取数 + 组装（``id_hi``/``id_lo`` 限定主键区间，闭区间）。

    全局顺序：id desc。分段时第 0 段覆盖最大 id 区间，故按段序消费即得全局降序。
    """
    from app.data_scope import apply_follow_member_scope
    from app.exports.engine import mask_euid

    last_id: Optional[int] = None
    while True:
        q = stmt
        if id_hi is not None:
            q = q.where(WeComCustomer.id <= id_hi)
        if id_lo is not None:
            q = q.where(WeComCustomer.id >= id_lo)
        if last_id is not None:
            q = q.where(WeComCustomer.id < last_id)
        q = q.order_by(WeComCustomer.id.desc()).limit(batch_size)
        crows = db.execute(q).all()
        if not crows:
            break
        last_id = crows[-1][0]

        cids = [r[0] for r in crows]
        euids = [r[2] for r in crows]

        # ---- 跟进关系（列级；可见域裁剪与列表 _follow_scope_stmt 同口径） ----
        fstmt = apply_follow_member_scope(
            select(
                WeComCustomerFollow.customer_id,
                WeComCustomerFollow.member_id,
                WeComCustomerFollow.wecom_userid,
                WeComCustomerFollow.follow_state,
                WeComCustomerFollow.add_time,
                WeComCustomerFollow.wecom_remark,
                WeComCustomerFollow.tag_ids,
                WeComCustomerFollow.external_userid,
            ),
            scope, WeComCustomerFollow.member_id,
        ).where(
            WeComCustomerFollow.customer_id.in_(cids),
            WeComCustomerFollow.status == 1,
        ).order_by(WeComCustomerFollow.add_time.asc())
        frows = db.execute(fstmt).all()

        follows_by_cid: Dict[int, List[tuple]] = {}
        for fr in frows:
            follows_by_cid.setdefault(fr[0], []).append(fr)

        # ---- 企业标签（客户级聚合表） ----
        tags_by_cid: Dict[int, List[str]] = {}
        for cid, tag_id in db.execute(
            select(WeComCustomerTag.customer_id, WeComCustomerTag.tag_id).where(
                WeComCustomerTag.customer_id.in_(cids)
            )
        ).all():
            tags_by_cid.setdefault(cid, []).append(tag_id)

        # ---- 规则组 / 个人标签名称（按 external_userid 走 idx_crt_external） ----
        rule_by_euid: Dict[str, List[str]] = {}
        rule_seen: Dict[str, Set[str]] = {}
        personal_by_euid: Dict[str, List[str]] = {}
        personal_seen: Dict[str, Set[tuple]] = {}
        if euids:
            for euid, group_name, tag_name, tag_type in db.execute(
                select(
                    WeComCustomerRuleTag.external_userid,
                    WeComCustomerRuleTag.group_name,
                    WeComCustomerRuleTag.tag_name,
                    WeComCustomerRuleTag.tag_type,
                ).where(WeComCustomerRuleTag.external_userid.in_(euids))
            ).all():
                name = (tag_name or "").strip()
                if not name:
                    continue
                if tag_type == 2:
                    seen = personal_seen.setdefault(euid, set())
                    key = (group_name or "", name)
                    if key in seen:
                        continue
                    seen.add(key)
                    personal_by_euid.setdefault(euid, []).append(
                        (f"{group_name}·" if group_name else "") + name
                    )
                    continue
                seen = rule_seen.setdefault(euid, set())
                if name in seen:
                    continue
                seen.add(name)
                rule_by_euid.setdefault(euid, []).append(name)

        # 跟进关系上的 st 标签 id → 目录名（与列表同口径：去重后补进规则组标签）
        st_by_euid: Dict[str, List[str]] = {}
        for fr in frows:
            raw = fr[6]
            if not raw:
                continue
            try:
                ids = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(ids, list):
                continue
            picked = [str(x) for x in ids if str(x).startswith("st")]
            if picked:
                st_by_euid.setdefault(fr[7], []).extend(picked)
        for euid, ids in st_by_euid.items():
            seen = rule_seen.setdefault(euid, set())
            bucket = rule_by_euid.setdefault(euid, [])
            for tag_id in ids:
                name = dim.rule_tag_name.get(tag_id)
                if not name or name in seen:
                    continue
                seen.add(name)
                bucket.append(name)

        # ---- 组装（纯字符串拼接，无 Pydantic / 无解密） ----
        out: List[List[str]] = []
        member_name = dim.member_name
        member_store = dim.member_store
        corp_tag_name = dim.corp_tag_name
        for cid, name, euid, add_way, sync_time in crows:
            cfollows = follows_by_cid.get(cid) or []
            # 企业标签：排除 st 前缀（规则组标签 id），与列表 ent_list 同口径
            ctag_ids = tags_by_cid.get(cid) or []
            ent_ids = [t for t in ctag_ids if not str(t or "").startswith("st")]
            ent_names = "；".join((corp_tag_name.get(t) or t or "") for t in ent_ids)
            rule_names = rule_by_euid.get(euid) or []
            personal_names = personal_by_euid.get(euid) or []

            if cfollows:
                first = cfollows[0]
                wecom_remark = first[5]
                follow_state = first[3]
                add_time = None
                for fr in cfollows:
                    at = fr[4]
                    if at is not None and (add_time is None or at < add_time):
                        add_time = at
                member_names = "、".join(
                    (member_name.get(fr[1] or 0, "") or fr[2] or "") for fr in cfollows
                )
                store_labels: Set[str] = set()
                for fr in cfollows:
                    mid = fr[1]
                    if mid:
                        store_labels.update(member_store.get(mid) or ())
                store_text = "、".join(sorted(store_labels))
                state_text = _follow_state_label(follow_state)
            else:
                wecom_remark = None
                add_time = None
                member_names = ""
                store_text = ""
                state_text = "—"

            out.append([
                name or "未设置昵称",
                mask_euid(euid),
                f"{ent_names or '—'}（{len(ent_ids)}）",
                member_names,
                wecom_remark or "—",
                f"{'；'.join(rule_names) or '—'}（{len(rule_names)}）",
                f"{'；'.join(personal_names) or '—'}（{len(personal_names)}）",
                store_text,
                state_text,
                _add_way_label(add_way),
                _fmt_time(add_time),
                _fmt_time(sync_time),
            ])
        if out:
            yield out
        if len(crows) < batch_size:
            break


# ---------------------------------------------------------------------------
# 并行分段驱动
# ---------------------------------------------------------------------------
def _segment_bounds(db: Session, workers: int) -> List[Tuple[Optional[int], Optional[int]]]:
    """按主键把客户表切成 ``workers`` 个闭区间，返回 [(hi, lo), ...]（按 id desc 排列）。

    用主键索引做 ``LIMIT 1 OFFSET n*k`` 采样边界：索引只扫不取行，几百毫秒内完成，
    且各段行数基本均衡（比按 min/max 等宽切分更抗数据倾斜）。
    """
    from sqlalchemy import func as _func

    total = int(db.execute(
        select(_func.count()).select_from(WeComCustomer)
    ).scalar() or 0)
    if total <= 0:
        return [(None, None)]
    step = max(1, total // workers)
    edges: List[int] = []
    for k in range(1, workers):
        off = k * step
        if off >= total:
            break
        row = db.execute(
            select(WeComCustomer.id).order_by(WeComCustomer.id.desc()).limit(1).offset(off)
        ).scalar()
        if row is not None:
            edges.append(int(row))
    edges = sorted(set(edges), reverse=True)
    # 第 0 段：(max_id, edges[0]+1) ... 末段：(edges[-1], None)
    bounds: List[Tuple[Optional[int], Optional[int]]] = []
    hi: Optional[int] = None
    for e in edges:
        bounds.append((hi, e + 1))
        hi = e
    bounds.append((hi, None))
    return bounds


def _shard_worker(
    idx: int,
    hi: Optional[int],
    lo: Optional[int],
    scope: VisibleScope,
    params: Dict[str, Any],
    batch_size: int,
    out_dir: str,
    prefix: str,
    q,
) -> None:
    """子进程：取本区间行并直接写自己的分片（**无表头、无 BOM**）。

    必须定义在模块顶层（spawn 上下文要求 target 可按模块路径导入）。
    子进程内自行重建 Session 与 DimCache——不继承父进程连接，避免 fork 复制
    socket fd 带来的串扰。
    """
    import csv
    import os as _os

    from app.db import SessionLocal

    path = _os.path.join(out_dir, f"{prefix}_seg{idx}.csv")
    try:
        with SessionLocal() as wdb:
            stmt, _ = _build_export_stmt(wdb, scope, params)
            written = 0
            # 注意：分片用 utf-8（**不带 BOM**）——BOM 只由引擎在最终文件写一次，
            # 否则每段首行都会多出一个 \ufeff（对拍实证过这个坑）
            with open(path, "w", encoding="utf-8", newline="",
                      buffering=1024 * 1024) as fh:
                writer = csv.writer(fh)
                if stmt is not None:
                    dim = DimCache(wdb)
                    for batch in _segment_batches(
                        wdb, scope, stmt, batch_size, dim, hi, lo
                    ):
                        writer.writerows(batch)
                        written += len(batch)
                        q.put(("rows", len(batch)))
        q.put(("done", idx, path, written))
    except BaseException as exc:  # noqa: BLE001  必须回传，不能静默吞掉
        q.put(("error", idx, f"{type(exc).__name__}: {exc}"))


def write_customer_shards(
    db: Session,
    scope: VisibleScope,
    params: Dict[str, Any],
    batch_size: int,
    dim: DimCache,
    out_dir: str,
    prefix: str,
    workers: Optional[int] = None,
    on_rows: Optional[Callable[[int], None]] = None,
) -> List[Tuple[str, int]]:
    """**多进程分段写 CSV 分片**（无表头、无 BOM），返回 ``[(分片路径, 行数), ...]``。

    为什么用进程而不是线程：导出热路径是 CPU 密集（pymysql 逐行解包 +
    字符串组装 + CSV 编码），CPython 的 GIL 让多线程无法并行，实测 4 线程
    反而比单线程更慢（41.3s vs 31.2s）。多进程才能真正摊薄这部分开销。

    为什么不用「生成器 + 按段序消费」：主协程必须先消费完第 0 段才轮到第 1 段，
    背压队列会让后几段 worker 立刻阻塞——生产并行度实际为 1。

    本方案每个子进程**直接把自己区间的行写进自己的分片文件**：生产完全并行，
    内存只占「每进程一个 batch」。父进程最后按段序拼接，拼接结果与串行逐行
    输出**完全一致**（全局 id desc，无漏行/重行）。

    - 上下文用 ``spawn``：不继承父进程 DB 连接，杜绝 fork 复制 socket fd 的串扰
    - ``scope`` 为 dataclass + frozenset，可安全 pickle
    - 进度：子进程经 ``Queue`` 回传行增量，父进程聚合后调 ``on_rows``
    - 任一子进程异常/崩溃 → 抛错并清理已生成分片
    """
    import multiprocessing as mp
    import os as _os
    import queue as _queue

    n = WORKERS if workers is None else max(1, int(workers))
    stmt, _ = _build_export_stmt(db, scope, params)
    if stmt is None:
        return []

    bounds = _segment_bounds(db, n)
    if n <= 1 or len(bounds) <= 1:
        # 单段：直接在本进程顺序写，避免进程启动开销
        path = _os.path.join(out_dir, f"{prefix}_seg0.csv")
        written = 0
        with open(path, "w", encoding="utf-8", newline="", buffering=1024 * 1024) as fh:
            writer = csv.writer(fh)
            for batch in _segment_batches(db, scope, stmt, batch_size, dim):
                writer.writerows(batch)
                written += len(batch)
                if on_rows is not None:
                    on_rows(len(batch))
        return [(path, written)]

    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    procs = [
        ctx.Process(
            target=_shard_worker,
            args=(i, hi, lo, scope, params, batch_size, out_dir, prefix, q),
            name=f"export-seg{i}", daemon=True,
        )
        for i, (hi, lo) in enumerate(bounds)
    ]
    for p in procs:
        p.start()

    done: Dict[int, Tuple[str, int]] = {}
    error: Optional[str] = None
    try:
        while len(done) < len(procs) and error is None:
            try:
                msg = q.get(timeout=1.0)
            except _queue.Empty:
                # 子进程可能已崩溃（无 done 消息）→ 探测存活状态，避免死等
                dead = [p for p in procs if not p.is_alive() and p.exitcode not in (0, None)]
                if dead:
                    error = f"分片子进程异常退出（exitcode={dead[0].exitcode}）"
                elif not any(p.is_alive() for p in procs):
                    # 全部结束但 done 不齐：再排空一次队列后判失败
                    while True:
                        try:
                            msg = q.get_nowait()
                        except _queue.Empty:
                            break
                        if msg[0] == "rows":
                            if on_rows is not None:
                                on_rows(msg[1])
                        elif msg[0] == "done":
                            done[msg[1]] = (msg[2], msg[3])
                        elif msg[0] == "error":
                            error = msg[2]
                    if len(done) < len(procs) and error is None:
                        error = "分片子进程未返回完成标记"
                    break
                continue
            if msg[0] == "rows":
                if on_rows is not None:
                    on_rows(msg[1])
            elif msg[0] == "done":
                done[msg[1]] = (msg[2], msg[3])
            elif msg[0] == "error":
                error = f"分片 {msg[1]} 失败：{msg[2]}"
    finally:
        for p in procs:
            p.join(timeout=10)
            if p.is_alive():
                p.terminate()

    if error is not None or len(done) < len(procs):
        for s in done.values():                 # 失败：清理已生成分片，不留垃圾
            try:
                _os.unlink(s[0])
            except OSError:
                pass
        raise RuntimeError(error or "分片导出未完成")

    return [done[i] for i in range(len(procs))]


def customer_export_batches(
    db: Session,
    scope: VisibleScope,
    params: Dict[str, Any],
    batch_size: int,
    dim: DimCache,
) -> Iterator[List[List[str]]]:
    """单线程游标分批产出客户导出行（**口径基准实现**，供对拍与降级使用）。

    生产走 ``write_customer_shards``（并行分片）；本函数与它逐行等价，
    是 qa_export_parity 的对照基准，也可在 SCRM_EXPORT_WORKERS=1 时直接用于生产。
    """
    stmt, _ = _build_export_stmt(db, scope, params)
    if stmt is None:
        return
    yield from _segment_batches(db, scope, stmt, batch_size, dim)


# ---------------------------------------------------------------------------
# 内联小工具（避免跨模块 import 循环 + 减少热路径函数调用）
# ---------------------------------------------------------------------------
_FOLLOW_STATE_LABEL = {0: "正常", 1: "待继承", 2: "已继承", 3: "已离任"}
_ADD_WAY_LABEL = {
    1: "扫码添加", 2: "搜索手机号添加", 3: "名片分享",
    4: "从群聊添加", 5: "手机通讯录", 6: "管理员分配",
}


def _follow_state_label(v: Any) -> str:
    if v is None or v == "":
        return "—"
    return _FOLLOW_STATE_LABEL.get(v, f"状态 {v}")


def _add_way_label(v: Any) -> str:
    if v is None or v == "":
        return "—"
    return _ADD_WAY_LABEL.get(v, f"来源 {v}")


def _fmt_time(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    return str(value)[:19]


def _s(v: Any, max_len: int = 64) -> Optional[str]:
    if v is None or v == "":
        return None
    s = str(v).strip()
    return s[:max_len] if s else None


def _i(v: Any) -> Optional[int]:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (ValueError, TypeError):
        return None


def _d(v: Any) -> Optional[date]:
    if not v:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except (ValueError, TypeError):
        return None
