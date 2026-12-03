# -*- coding: utf-8 -*-
"""QA 独立验证：W10 T2 初始化 + T3 增量同步（QA: Edward，与工程师自测互补的角度）。

T2 独立验证（QA: Edward）：
  V1  resume 语义实证：4 分片 shard1 持续失败 → 任务 failed/failed_shards=1 →
      resume（只重跑非 done）→ completed 且 failed_shards 回减为 0（工程师自修
      缺陷的独立实证）、progress=100、done 分片零调用
  V2  崩溃恢复：running 残留分片 resume 后置回 pending 并重跑至 done；
      resume 后库内无残留 running/failed 分片
  V3  进度单调性（batch 调用时采样 progress 非减）+ ETA API 口径
      （elapsed/finished × (running+pending)，完成后 None）
  V4  幂等重跑零重复行：同库二次初始化全 skip、行数/计数不涨、batch 全量发起但零写
  V5  W4 交叉：同一批 entries 走全量同步（run_customers_sync）vs 初始化
      （run_customer_init）落库，wecom_customer/wecom_customer_follow 逐列一致
      （排除 id/时间戳类噪声列）

T3 独立验证（QA: Edward）：
  V6  混合场景强化版：1 新增 + 1 解除 + 3 无变化——batch 调用参数只含新增对成员、
      batch 返回含未变化客户条目但落库被过滤（未变化行 update_time/sync_time
      逐字节不变）、解除软删 + 客户软失效、任务 success
  V7  失败豁免交叉：C list 失败（豁免不误删）+ B 正常解除 + A 有新增对（batch 正常
      发起落库）→ partial；三方互不反噬
  V8  互斥双向 409（API 级）：init running → delta 409；delta running → init 409
  V9  调度注册幂等：同一 scheduler 重复 register（模拟 lifespan 双启停）job 数不翻倍
  V10 30 分钟 interval 不误触发实证：next_run_time ≈ now+30min；观测窗口 3s 内
      cron 触发的 customer_delta 任务数为 0

运行（在 wecom-admin 目录下）::

    python tests/qa_w10_t2_t3_verify.py                 # sqlite
    SCRM_TEST_DATABASE_URL=mysql+pymysql://... python tests/qa_w10_t2_t3_verify.py
"""
import asyncio
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（env 注入 + reset）

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w10_t2t3_verify.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w10_t2t3_verify_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")
os.environ["SCRM_SYNC_RETRY_BASE"] = "0.05"
os.environ["SCRM_SYNC_RETRY_MAX"] = "2"
os.environ["SCRM_INIT_SHARD_RETRY"] = "1"   # 加速失败重试场景

DB_LABEL = os.environ.get("SCRM_TEST_DB_LABEL", "sqlite")

results: list[tuple[str, str, str]] = []


def record(status: str, name: str, msg: str = "") -> None:
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def scenario(name: str):
    def deco(fn):
        def wrapper(*a, **kw):
            try:
                fn(*a, **kw)
                record("PASS", name)
            except AssertionError as exc:
                record("FAIL", name, str(exc)[:400])
            except Exception as exc:  # noqa: BLE001
                record("FAIL", name, f"异常 {type(exc).__name__}: {exc}")
        return wrapper
    return deco


def _unit_session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    import app.models  # noqa: F401

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)(), engine


def _make_task(db, task_type="customer_init") -> int:
    from app.models import WeComSyncTask

    t = WeComSyncTask(task_type=task_type, trigger_type="manual", status="running",
                      total=0, success=0, fail=0, start_time=datetime.now())
    db.add(t)
    db.commit()
    db.refresh(t)
    return t.id


def _make_init_task(db, sync_task_id: int) -> int:
    from app.models import WeComCustomerInitTask

    it = WeComCustomerInitTask(sync_task_id=sync_task_id, status="pending")
    db.add(it)
    db.commit()
    db.refresh(it)
    return it.id


# ===========================================================================
# mock：初始化客户端（失败注入 + 调用计数 + 进度采样钩子）
# ===========================================================================
class MockInitClient:
    def __init__(self, whitelist, per_member_customers=1, members_per_page=40):
        from wecom_client.contacts import WeComApiError

        self._err_cls = WeComApiError
        self.whitelist = whitelist
        self.per_member = per_member_customers
        self.members_per_page = members_per_page
        self.fail_map: dict[int, int] = {}
        self.calls: dict[int, int] = {}
        self.batch_members_seen: list[list[str]] = []
        self._shard_size = 100
        self.progress_sampler = None  # fn(progress:int) -> None

    def _shard_index_of(self, userid_list) -> int:
        return self.whitelist.index(userid_list[0]) // self._shard_size

    async def get_follow_user_list(self):
        return [{"userid": u} for u in self.whitelist]

    async def batch_get_by_user(self, userid_list, cursor=""):
        idx = self._shard_index_of(userid_list)
        self.calls[idx] = self.calls.get(idx, 0) + 1
        if cursor == "":
            self.batch_members_seen.append(list(userid_list))
        if self.progress_sampler is not None:
            self.progress_sampler()
        fails = self.fail_map.get(idx, 0)
        if self.calls[idx] <= fails:
            raise self._err_cls(81013, f"mock 失败 shard{idx}", "unknown")
        entries = []
        for uid in userid_list:
            for n in range(self.per_member):
                euid = f"ext_{uid}_{n}"
                entries.append({
                    "external_contact": {"external_userid": euid, "name": f"客户-{euid}",
                                         "type": 2, "corp_name": "QA交叉 Corp"},
                    "follow_info": {"userid": uid, "createtime": 1700000000,
                                    "add_way": 1, "remark": f"备注-{euid}"},
                })
        pages = [entries[i:i + self.members_per_page]
                 for i in range(0, len(entries), self.members_per_page)] or [[]]
        page_no = int(cursor) if cursor else 0
        next_cursor = str(page_no + 1) if page_no + 1 < len(pages) else ""
        return {"external_contact_list": pages[page_no], "next_cursor": next_cursor}


# ===========================================================================
# T2-V1/V2/V4：resume 语义 / 崩溃恢复 / 幂等（引擎级，内存库）
# ===========================================================================
@scenario("T2-V1 resume 语义：部分分片失败 → resume → completed 且 failed_shards 回减 0")
def t2_v1_resume_semantics():
    from sqlalchemy import select

    from app.models import WeComCustomerInitShard, WeComCustomerInitTask
    from app.sync.customer_init import run_customer_init

    db, _ = _unit_session()
    whitelist = [f"v1_{i:03d}" for i in range(400)]  # 4 分片
    client = MockInitClient(whitelist)
    client.fail_map = {1: 99}  # shard1 持续失败
    task1 = _make_task(db)
    init1 = _make_init_task(db, task1)
    status1 = asyncio.run(run_customer_init(db, client, task1, init1))
    it = db.get(WeComCustomerInitTask, init1)
    # 1/4 分片失败：init 主任务 failed（可 resume）；总账任务 partial（部分成功口径）
    assert status1 == "partial", status1
    assert it.status == "failed" and it.failed_shards == 1, (it.status, it.failed_shards)
    assert it.finished_shards == 4, it.finished_shards

    # resume：清失败注入，calls 清零统计 resume 期调用
    client.fail_map = {}
    client.calls = {}
    task2 = _make_task(db)
    status2 = asyncio.run(run_customer_init(db, client, task2, init1, resume=True))
    it = db.get(WeComCustomerInitTask, init1)
    shards = db.execute(select(WeComCustomerInitShard)
                        .where(WeComCustomerInitShard.init_task_id == init1)
                        .order_by(WeComCustomerInitShard.shard_index)).scalars().all()
    assert status2 == "success", status2
    assert it.status == "completed", it.status
    assert it.failed_shards == 0, f"failed_shards 应回减为 0：{it.failed_shards}"
    assert it.progress == 100, it.progress
    assert all(s.status == "done" for s in shards), [s.status for s in shards]
    # 只重跑非 done 分片：shard0/2/3 已 done 零调用，仅 shard1 有调用
    assert set(client.calls) == {1}, f"resume 应只重跑 shard1：{client.calls}"
    # shard1 重跑成功后 attempt 如实累计（失败轮 2 次 + 重跑 1 次 = 3）
    assert shards[1].attempt == 3, shards[1].attempt


@scenario("T2-V2 崩溃恢复：running 残留分片 resume 后置回 pending 并重跑至 done")
def t2_v2_crash_recovery():
    from sqlalchemy import select

    from app.models import WeComCustomerInitShard, WeComCustomerInitTask
    from app.sync.customer_init import run_customer_init

    db, _ = _unit_session()
    whitelist = [f"v2_{i:03d}" for i in range(300)]  # 3 分片
    client = MockInitClient(whitelist)
    client.fail_map = {1: 99}
    task1 = _make_task(db)
    init1 = _make_init_task(db, task1)
    asyncio.run(run_customer_init(db, client, task1, init1))
    shards = db.execute(select(WeComCustomerInitShard)
                        .where(WeComCustomerInitShard.init_task_id == init1)
                        .order_by(WeComCustomerInitShard.shard_index)).scalars().all()
    assert [s.status for s in shards] == ["done", "failed", "done"]
    # 模拟 kill：shard2 执行中（running 残留，error_msg 空）
    shards[2].status = "running"
    shards[2].error_msg = None
    db.add(shards[2])
    db.commit()

    client.fail_map = {}
    client.calls = {}
    task2 = _make_task(db)
    status2 = asyncio.run(run_customer_init(db, client, task2, init1, resume=True))
    shards = db.execute(select(WeComCustomerInitShard)
                        .where(WeComCustomerInitShard.init_task_id == init1)
                        .order_by(WeComCustomerInitShard.shard_index)).scalars().all()
    it = db.get(WeComCustomerInitTask, init1)
    assert status2 == "success" and it.status == "completed", (status2, it.status)
    assert all(s.status == "done" for s in shards), [s.status for s in shards]
    # running 残留分片被重跑（有调用）且无残留 running/failed
    assert 2 in client.calls, f"崩溃残留分片应被重跑：{client.calls}"
    assert not any(s.status in ("running", "pending", "failed") for s in shards)
    # 恢复重跑后 attempt 递增（原 1 → 重跑 2）
    assert shards[2].attempt == 2, shards[2].attempt


@scenario("T2-V3 进度单调：shard 推进过程 progress 采样非减")
def t2_v3_progress_monotonic():
    from app.sync.customer_init import run_customer_init

    db, _ = _unit_session()
    whitelist = [f"v3_{i:03d}" for i in range(300)]  # 3 分片
    client = MockInitClient(whitelist)
    samples: list[int] = []

    def _sample():
        from app.models import WeComCustomerInitTask
        from sqlalchemy.orm import Session
        with Session(bind=db.bind) as s2:
            it = s2.get(WeComCustomerInitTask, _it_id)
            samples.append(int(it.progress))

    task1 = _make_task(db)
    init1 = _make_init_task(db, task1)
    globals()["_it_id"] = init1
    client.progress_sampler = _sample
    status = asyncio.run(run_customer_init(db, client, task1, init1))
    globals().pop("_it_id", None)
    assert status == "success"
    assert len(samples) >= 3, f"采样点不足：{samples}"
    # 采样点全部落在 shard 提交间隙 → 非减；终值 100 由主任务行独立核验
    assert all(b >= a for a, b in zip(samples, samples[1:])), \
        f"进度应单调非减：{samples}"
    from app.models import WeComCustomerInitTask
    assert db.get(WeComCustomerInitTask, init1).progress == 100


@scenario("T2-V4 幂等重跑零重复行：同库二次初始化全 skip、行数与计数不涨")
def t2_v4_idempotent_rerun():
    from sqlalchemy import func, select

    from app.models import WeComCustomer, WeComCustomerFollow, WeComCustomerInitTask
    from app.sync.customer_init import run_customer_init

    db, _ = _unit_session()
    whitelist = [f"v4_{i:03d}" for i in range(100)]
    client = MockInitClient(whitelist)
    task1 = _make_task(db)
    init1 = _make_init_task(db, task1)
    asyncio.run(run_customer_init(db, client, task1, init1))
    it1 = db.get(WeComCustomerInitTask, init1)
    assert it1.status == "completed" and it1.customer_inserted == 100, \
        (it1.status, it1.customer_inserted)
    cust_n, fol_n = (
        db.execute(select(func.count()).select_from(WeComCustomer)).scalar(),
        db.execute(select(func.count()).select_from(WeComCustomerFollow)).scalar(),
    )
    # 二次全量初始化（新任务）：全部命中已存在 → 全 skip
    client.calls = {}
    task2 = _make_task(db)
    init2 = _make_init_task(db, task2)
    status2 = asyncio.run(run_customer_init(db, client, task2, init2))
    it2 = db.get(WeComCustomerInitTask, init2)
    cust_n2, fol_n2 = (
        db.execute(select(func.count()).select_from(WeComCustomer)).scalar(),
        db.execute(select(func.count()).select_from(WeComCustomerFollow)).scalar(),
    )
    assert status2 == "success" and it2.status == "completed"
    assert it2.customer_inserted == 0, it2.customer_inserted
    assert it2.customer_updated == 0, it2.customer_updated
    assert it2.customer_skipped == 100, it2.customer_skipped
    assert (cust_n2, fol_n2) == (cust_n, fol_n) == (100, 100), \
        f"行数应不涨：{(cust_n, fol_n)} → {(cust_n2, fol_n2)}"


# ===========================================================================
# T2-V5：W4 全量同步 vs 初始化 落库逐列一致（双内存库对照）
# ===========================================================================
_VolatileCols = {"id", "sync_time", "create_time", "update_time"}


def _dump_rows(db, model, order_col):
    from sqlalchemy import select

    cols = [getattr(model, c.name) for c in model.__table__.columns
            if c.name not in _VolatileCols]
    names = [c.name for c in model.__table__.columns if c.name not in _VolatileCols]
    rows = db.execute(select(*cols).order_by(getattr(model, order_col))).all()
    return [names, *[tuple(r) for r in rows]]


@scenario("T2-V5 交叉：同一批数据 全量同步 vs 初始化 落库逐列一致（共享 upsert 行为不变）")
def t2_v5_cross_w4_init():
    from app.sync.contacts import run_contacts_sync  # noqa: F401  确保模块可导入
    from app.sync.customer_init import run_customer_init
    from app.sync.customers import run_customers_sync
    from app.models import WeComCustomer, WeComCustomerFollow

    whitelist = ["w4a", "w4b"]
    # 每成员 2 客户，其中 e1 双成员共有；字段多样以放大逐列比对面
    def entries_of(uid):
        out = []
        for n in range(2):
            euid = f"x{uid}_{n}" if n else "x_shared"
            out.append({
                "external_contact": {"external_userid": euid, "name": f"客户-{euid}",
                                     "type": 2, "corp_name": "CorpQA", "position": f"P-{n}"},
                "follow_info": {"userid": uid, "createtime": 1700000000 + n,
                                "add_way": 1 + n, "remark": f"R-{uid}-{euid}"},
            })
        return out

    remote = {uid: sorted({e["external_contact"]["external_userid"] for e in entries_of(uid)})
              for uid in whitelist}
    all_entries = {uid: entries_of(uid) for uid in whitelist}

    class MockW4Client:
        async def get_follow_user_list(self):
            return [{"userid": u} for u in whitelist]

        async def list_contacts(self, userid, cursor=""):
            return {"external_userid": remote.get(userid, []), "next_cursor": ""}

        async def batch_get_by_user(self, userid_list, cursor=""):
            entries = [e for uid in userid_list for e in all_entries[uid]]
            return {"external_contact_list": entries, "next_cursor": ""}

    # 路径 A：W4 全量同步（独立内存库）
    dbA, _ = _unit_session()
    taskA = _make_task(dbA, "customer")
    statusA = asyncio.run(run_customers_sync(dbA, MockW4Client(), taskA))
    assert statusA == "success", statusA

    # 路径 B：初始化（独立内存库；batch 数据与路径 A 同源，复现引擎对新增对的落库路径）
    dbB, _ = _unit_session()
    taskB = _make_task(dbB)
    initB = _make_init_task(dbB, taskB)
    clientB = MockInitClient(whitelist)
    clientB.per_member = 0  # 关闭内置数据生成，改用与 W4 mock 同源的 entries

    async def patched(userid_list, cursor=""):
        idx = clientB._shard_index_of(userid_list)
        clientB.calls[idx] = clientB.calls.get(idx, 0) + 1
        if clientB.progress_sampler is not None:
            clientB.progress_sampler()
        entries = [e for uid in userid_list for e in all_entries[uid]]
        return {"external_contact_list": entries, "next_cursor": ""}

    clientB.batch_get_by_user = patched  # type: ignore[method-assign]
    statusB = asyncio.run(run_customer_init(dbB, clientB, taskB, initB))
    assert statusB == "success", statusB

    # 逐列比对（排除 id/时间戳噪声列）
    dumpA_c = _dump_rows(dbA, WeComCustomer, "external_userid")
    dumpB_c = _dump_rows(dbB, WeComCustomer, "external_userid")
    assert dumpA_c == dumpB_c, f"客户主表逐列不一致：\nA={dumpA_c}\nB={dumpB_c}"
    fcols = [c.name for c in WeComCustomerFollow.__table__.columns]
    order = "wecom_userid" if "wecom_userid" in fcols else fcols[1]
    dumpA_f = _dump_rows(dbA, WeComCustomerFollow, order)
    dumpB_f = _dump_rows(dbB, WeComCustomerFollow, order)
    assert dumpA_f == dumpB_f, f"跟进表逐列不一致：\nA={dumpA_f}\nB={dumpB_f}"


# ===========================================================================
# T3-V6/V7：混合场景零写库 / 失败豁免交叉（引擎级，内存库）
# ===========================================================================
class MockDeltaClient:
    def __init__(self, whitelist, remote, batch_page_size=50):
        from wecom_client.contacts import WeComApiError

        self._err_cls = WeComApiError
        self.whitelist = whitelist
        self.remote = {u: list(v) for u, v in remote.items()}
        self.fail_members: set[str] = set()
        self.list_calls: dict[str, int] = {}
        self.batch_calls = 0
        self.batch_member_lists: list[list[str]] = []
        self.batch_page_size = batch_page_size

    async def get_follow_user_list(self):
        return [{"userid": u} for u in self.whitelist]

    async def list_contacts(self, userid, cursor=""):
        self.list_calls[userid] = self.list_calls.get(userid, 0) + 1
        if userid in self.fail_members:
            raise self._err_cls(81013, f"mock list 失败 {userid}", "unknown")
        euids = self.remote.get(userid, [])
        pages = [euids[i:i + 100] for i in range(0, len(euids), 100)] or [[]]
        page_no = int(cursor) if cursor else 0
        next_cursor = str(page_no + 1) if page_no + 1 < len(pages) else ""
        return {"external_userid": pages[page_no], "next_cursor": next_cursor}

    async def batch_get_by_user(self, userid_list, cursor=""):
        self.batch_calls += 1
        if cursor == "":
            self.batch_member_lists.append(list(userid_list))
        entries = []
        for uid in userid_list:
            for euid in self.remote.get(uid, []):
                entries.append({
                    "external_contact": {"external_userid": euid, "name": f"客户{euid}", "type": 2},
                    "follow_info": {"userid": uid, "createtime": 1700000000, "add_way": 1},
                })
        pages = [entries[i:i + self.batch_page_size]
                 for i in range(0, len(entries), self.batch_page_size)] or [[]]
        page_no = int(cursor) if cursor else 0
        next_cursor = str(page_no + 1) if page_no + 1 < len(pages) else ""
        return {"external_contact_list": pages[page_no], "next_cursor": next_cursor}


def _pair_rows(db, uid, euid):
    from sqlalchemy import select

    from app.models import WeComCustomer, WeComCustomerFollow

    frow = db.execute(select(WeComCustomerFollow).where(
        WeComCustomerFollow.wecom_userid == uid,
        WeComCustomerFollow.external_userid == euid)).scalar_one_or_none()
    crow = db.execute(select(WeComCustomer).where(
        WeComCustomer.external_userid == euid)).scalar_one_or_none()
    return frow, crow


@scenario("T3-V6 混合场景：1 新增+1 解除+3 无变化——batch 只含新增对、无变化行逐字节不变")
def t3_v6_mixed_zero_write():
    from app.sync.customer_delta import run_customer_delta

    db, _ = _unit_session()
    client = MockDeltaClient(["A", "B"], {"A": ["c1", "c2", "c3", "c4"], "B": ["c5"]})
    task1 = _make_task(db, "customer_delta")
    status1 = asyncio.run(run_customer_delta(db, client, task1))
    assert status1 == "success", status1

    # 首轮快照：A-c2/c3/c4 与 B-c5 为「未来无变化」样本
    f_a2, cu_a2 = _pair_rows(db, "A", "c2")
    f_a3, cu_a3 = _pair_rows(db, "A", "c3")
    f_a4, cu_a4 = _pair_rows(db, "A", "c4")
    f_b5, cu_b5 = _pair_rows(db, "B", "c5")
    snap = {k: (getattr(r, "update_time", None), getattr(r, "sync_time", None))
            for k, r in [("f_a2", f_a2), ("cu_a2", cu_a2), ("f_a3", f_a3), ("cu_a3", cu_a3),
                         ("f_a4", f_a4), ("cu_a4", cu_a4), ("f_b5", f_b5), ("cu_b5", cu_b5)]}
    assert all(v[1] is not None for v in snap.values()), snap

    # 混合变化：A 新增 c6；B 解除 c5；A-c2/c3/c4 共 3 行无变化
    client.remote = {"A": ["c1", "c2", "c3", "c4", "c6"], "B": []}
    client.batch_calls = 0
    client.batch_member_lists = []
    task2 = _make_task(db, "customer_delta")
    status2 = asyncio.run(run_customer_delta(db, client, task2))
    assert status2 == "success", status2

    # batch 参数只含新增对成员（仅 A）；返回虽含 c1..c5 全部条目，但落库被过滤
    assert client.batch_member_lists == [["A"]], \
        f"batch 只应发起给新增对成员 A：{client.batch_member_lists}"
    # 新增对落库
    f_a6, cu_a6 = _pair_rows(db, "A", "c6")
    assert f_a6 is not None and f_a6.status == 1 and cu_a6 is not None, "新增对 c6 应落库"
    # 解除对软删 + 客户软失效
    f_b5n, cu_b5n = _pair_rows(db, "B", "c5")
    assert f_b5n.status == 0, f_b5n.status
    assert cu_b5n.status == 0, "全解除客户应软失效"
    # 无变化行逐字节不变（update_time/sync_time 均不刷新；跟进表 + 客户主表都查）
    after = {"f_a2": _pair_rows(db, "A", "c2")[0], "cu_a2": _pair_rows(db, "A", "c2")[1],
             "f_a3": _pair_rows(db, "A", "c3")[0], "cu_a3": _pair_rows(db, "A", "c3")[1],
             "f_a4": _pair_rows(db, "A", "c4")[0], "cu_a4": _pair_rows(db, "A", "c4")[1]}
    for key, r in after.items():
        assert (getattr(r, "update_time", None), getattr(r, "sync_time", None)) == snap[key], \
            f"无变化行 {key} 时间戳被刷新：{snap[key]} → " \
            f"{(getattr(r, 'update_time', None), getattr(r, 'sync_time', None))}"


@scenario("T3-V7 失败豁免交叉：C 失败不误删 + B 正常解除 + A 新增正常落库 → partial")
def t3_v7_fail_exempt_cross():
    from app.sync.customer_delta import run_customer_delta

    db, _ = _unit_session()
    client = MockDeltaClient(["A", "B", "C"],
                             {"A": ["a1", "a2"], "B": ["b1"], "C": ["c1", "c2"]})
    task1 = _make_task(db, "customer_delta")
    asyncio.run(run_customer_delta(db, client, task1))

    # 变化：A 新增 a3；B 全解除；C（本地 c1/c2）list 失败——远端真实为空但不可见
    client.remote = {"A": ["a1", "a2", "a3"], "B": [], "C": []}
    client.fail_members = {"C"}
    client.batch_calls = 0
    client.batch_member_lists = []
    task2 = _make_task(db, "customer_delta")
    status2 = asyncio.run(run_customer_delta(db, client, task2))
    assert status2 == "partial", f"有失败成员但有成功成员应 partial：{status2}"

    # C 豁免：名下关系不动（防误删核心断言）
    f_c1, cu_c1 = _pair_rows(db, "C", "c1")
    f_c2, _ = _pair_rows(db, "C", "c2")
    assert f_c1.status == 1 and cu_c1.status == 1, (f_c1.status, cu_c1.status)
    assert f_c2.status == 1, f_c2.status
    # B 正常解除
    f_b1, cu_b1 = _pair_rows(db, "B", "b1")
    assert f_b1.status == 0 and cu_b1.status == 0, (f_b1.status, cu_b1.status)
    # A 新增对正常落库（batch 正常发起，仅 A）
    f_a3, cu_a3 = _pair_rows(db, "A", "a3")
    assert f_a3.status == 1 and cu_a3.status == 1, (f_a3.status, cu_a3.status)
    assert client.batch_member_lists == [["A"]], client.batch_member_lists
    # A 既有关系不动
    assert _pair_rows(db, "A", "a1")[0].status == 1


# ===========================================================================
# API 级：互斥双向 409 + ETA 口径（E2E 服务 + 库内造数）
# ===========================================================================
def start_server():
    import socket
    import subprocess

    import httpx

    def _free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update({
        "SCRM_KEK": KEK_FILE.read_text(encoding="utf-8").strip(),
        "DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{TEST_DB.as_posix()}",
        "SCRM_ADMIN_PASSWORD": "T2T3Verify#2026",
        "HOST": "127.0.0.1", "PORT": str(port), "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "t2t3_verify_server.log"
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
                            stdout=log_file, stderr=subprocess.STDOUT)
    deadline = time.time() + 25
    while time.time() < deadline:
        try:
            if httpx.get(f"{base}/healthz", timeout=2).status_code == 200:
                return proc, base
        except httpx.HTTPError:
            time.sleep(0.3)
    proc.terminate()
    raise AssertionError(f"服务 {base} 25s 内未就绪")


def run_api_checks(base: str):
    import httpx

    SYNC = "/api/v1/wecom/sync"
    r = httpx.post(f"{base}/api/v1/auth/login",
                   json={"username": "admin", "password": "T2T3Verify#2026"})
    token = r.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    from app.db import SessionLocal
    from app.models import WeComCustomerInitShard, WeComCustomerInitTask, WeComSyncTask

    def _db_add(obj):
        with SessionLocal() as db:
            db.add(obj)
            db.commit()
            db.refresh(obj)
            return obj.id

    # ---- V8 互斥双向 409 ----
    rid = _db_add(WeComSyncTask(task_type="customer_init", trigger_type="manual",
                                status="running", total=0, success=0, fail=0,
                                start_time=datetime.now()))
    r = httpx.post(f"{base}{SYNC}/customer-delta", headers=headers)
    assert r.status_code == 409, f"init running → delta 应 409：{r.status_code} {r.text[:150]}"
    r = httpx.post(f"{base}{SYNC}/customer-init", headers=headers)
    assert r.status_code == 409, f"init running → init 应 409：{r.status_code}"
    with SessionLocal() as db:
        row = db.get(WeComSyncTask, rid)
        row.status = "success"
        row.end_time = datetime.now()
        db.add(row)
        db.commit()
    rid = _db_add(WeComSyncTask(task_type="customer_delta", trigger_type="manual",
                                status="running", total=0, success=0, fail=0,
                                start_time=datetime.now()))
    r = httpx.post(f"{base}{SYNC}/customer-init", headers=headers)
    assert r.status_code == 409, f"delta running → init 应 409：{r.status_code} {r.text[:150]}"
    r = httpx.post(f"{base}{SYNC}/customer-delta", headers=headers)
    assert r.status_code == 409, f"delta running → delta 应 409：{r.status_code}"
    with SessionLocal() as db:
        row = db.get(WeComSyncTask, rid)
        row.status = "success"
        row.end_time = datetime.now()
        db.add(row)
        db.commit()
    record("PASS", "T3-V8 互斥双向 409（init↔delta API 级）")

    # ---- V3b ETA 口径 ----
    # 造：total=4 finished=2 failed=0 start_time=40s 前；分片 2 done/1 running/1 pending
    start = datetime.now() - timedelta(seconds=40)
    it_id = _db_add(WeComCustomerInitTask(sync_task_id=0, status="running",
                                          total_shards=4, finished_shards=2, failed_shards=0,
                                          progress=50, start_time=start))
    with SessionLocal() as db:
        for i, st in enumerate(["done", "done", "running", "pending"]):
            db.add(WeComCustomerInitShard(init_task_id=it_id, shard_index=i,
                                          member_userids='["m1"]', member_count=1, status=st))
        db.commit()
    r = httpx.get(f"{base}{SYNC}/customer-init/{it_id}", headers=headers)
    assert r.status_code == 200, r.text[:200]
    body = r.json()
    assert body["done_shards"] == 2 and body["running_shards"] == 1 \
        and body["pending_shards"] == 1, body
    # ETA = elapsed(≈40s)/finished(2) × (running+pending=2) ≈ 40s
    eta = body["eta_seconds"]
    assert eta is not None and 30 <= eta <= 55, f"ETA 口径异常：{eta}"
    # 完成态：running/pending 清零 → ETA None
    with SessionLocal() as db:
        it = db.get(WeComCustomerInitTask, it_id)
        it.status = "completed"
        it.progress = 100
        db.add(it)
        for sh in db.execute(__import__("sqlalchemy").select(
                WeComCustomerInitShard).where(
                WeComCustomerInitShard.init_task_id == it_id)).scalars():
            sh.status = "done"
            db.add(sh)
        db.commit()
    r = httpx.get(f"{base}{SYNC}/customer-init/{it_id}", headers=headers)
    assert r.json()["eta_seconds"] is None, r.json()["eta_seconds"]
    record("PASS", "T2-V3b ETA 口径（分片粒度 ≈40s，完成态 None）")


# ===========================================================================
# T3-V9/V10：调度注册幂等 + 30min interval 不误触发
# ===========================================================================
def run_scheduler_checks():
    from apscheduler.schedulers.background import BackgroundScheduler

    from app.sync.scheduler import DELTA_JOB_ID, register_delta_job, register_sync_jobs

    sched = BackgroundScheduler()
    sched.start()
    try:
        first_cron = register_sync_jobs(sched)
        first_delta = register_delta_job(sched, interval_minutes=30)
        jobs1 = {j.id for j in sched.get_jobs()}
        assert jobs1 == set(first_cron) | set(first_delta), (jobs1, first_cron, first_delta)

        # 重复注册（模拟 lifespan 双启停）：job 数不翻倍
        register_sync_jobs(sched)
        register_delta_job(sched, interval_minutes=30)
        jobs2 = {j.id for j in sched.get_jobs()}
        assert jobs1 == jobs2, f"重复注册后 job 集应不变：{jobs1} → {jobs2}"
        record("PASS", "T3-V9 调度注册幂等（重复 register job 集不翻倍）")

        # V10：30 分钟 interval——next_run_time ≈ now+30min；观测窗口内零触发
        delta_job = next(j for j in sched.get_jobs() if j.id == DELTA_JOB_ID)
        gap = (delta_job.next_run_time - datetime.now(delta_job.next_run_time.tzinfo)).total_seconds()
        assert 29 * 60 <= gap <= 31 * 60, f"next_run_time 应 ≈+30min：{gap:.0f}s"
        # 观测窗：注册前后库内 cron 触发的 customer_delta 任务数不变（3s 窗口 < 30min）
        from app.db import SessionLocal
        from sqlalchemy import func, select
        from app.models import WeComSyncTask

        def _cron_delta_count():
            with SessionLocal() as db:
                return db.execute(
                    select(func.count()).select_from(WeComSyncTask).where(
                        WeComSyncTask.task_type == "customer_delta",
                        WeComSyncTask.trigger_type == "cron")).scalar() or 0

        before = _cron_delta_count()
        time.sleep(3)
        after = _cron_delta_count()
        assert before == after, f"30min interval 在 3s 窗口不应触发：{before} → {after}"
        record("PASS", "T3-V10 30min interval 不误触发（next≈+30min，3s 窗口零触发）",
               f"next_run_time≈+{gap:.0f}s")
    finally:
        sched.shutdown(wait=False)


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    print(f"W10 T2/T3 QA 独立验证（dialect={DB_LABEL}）")
    print("=" * 72)

    if DB_LABEL == "sqlite":
        if TEST_DB.exists():
            TEST_DB.unlink()
    else:
        from tests._qa_db_hook import reset_mysql_qa_if_needed
        reset_mysql_qa_if_needed()

    from app.db import init_tables
    init_tables()  # E2E/调度检查共用库建表

    t2_v1_resume_semantics()
    t2_v2_crash_recovery()
    t2_v3_progress_monotonic()
    t2_v4_idempotent_rerun()
    t2_v5_cross_w4_init()
    t3_v6_mixed_zero_write()
    t3_v7_fail_exempt_cross()
    run_scheduler_checks()

    proc, base = start_server()
    try:
        run_api_checks(base)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            proc.kill()

    passed = sum(1 for s, _, _ in results if s == "PASS")
    failed = sum(1 for s, _, _ in results if s == "FAIL")
    skipped = sum(1 for s, _, _ in results if s == "SKIP")
    print("=" * 72)
    print(f"结果：{passed} PASS / {failed} FAIL / {skipped} SKIP")
    lines = [f"W10 T2/T3 QA 独立验证报告（dialect={DB_LABEL}）| PASS {passed} | FAIL {failed} | SKIP {skipped}", ""]
    for status, name, msg in results:
        lines.append(f"[{status}] {name}" + (f" —— {msg}" if msg else ""))
    REPORT_FILE.write_text("\n".join(lines), encoding="utf-8")
    print(f"报告: {REPORT_FILE}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
