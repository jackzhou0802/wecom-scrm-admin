# -*- coding: utf-8 -*-
"""工程师自测：W10 T3 定时增量同步（list diff 三态 + 失败豁免 + 调度挂载 + 互斥）。

运行方式（在 wecom-admin 目录下）::

    python tests/test_w10_delta.py

覆盖：
  D1 diff 三态：新增对批量详情落库 / 解除对软删 status=0 + 客户软失效 / 未变化行零写库
     （新增对落库时 entries 过滤到仅新增客户，未变化客户连 sync_time 都不刷新）
  D2 失败豁免：单成员 list 失败 → 其名下不做解除判定（不误删），其余成员正常；任务 partial
  D3 幂等重跑：无差异重跑零写库（batch 零调用 + sync_time 不刷新）、任务 success
  D4 调度挂载：register_sync_jobs（contact 03:00 / stats 05:00 cron）+ register_delta_job
     （interval，SCRM_DELTA_INTERVAL_MINUTES 可调）
  E1 API：触发 401/403/400 + latest 404
  E2 互斥双向 409：init running → delta 409；delta running → init 409
"""
import asyncio
import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w10_delta.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w10_delta_report.txt"

os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

import socket  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

import httpx  # noqa: E402

DB_LABEL = os.environ.get("SCRM_TEST_DB_LABEL", "sqlite")
ADMIN_PASSWORD = "W10Delta#2026"
AUTH_BASE = "/api/v1/auth"
SYNC_BASE = "/api/v1/wecom/sync"

results: list[tuple[str, str, str]] = []


def record(status: str, name: str, msg: str = "") -> None:
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ===========================================================================
# mock 企微客户端（list diff + batch 详情，可编程失败注入 / 调用计数）
# ===========================================================================
class MockDeltaClient:
    """可编程增量客户端：get_follow_user_list + list_contacts（cursor 分页）+ batch。

    - remote: {userid: [external_userid, ...]}——远端当前关系（测试中可改写模拟变化）
    - fail_members: list 恒失败成员集合（WeComApiError 81013，不可恢复）
    - list_calls / batch_calls: 调用计数（验证豁免与零调用）
    """

    def __init__(self, whitelist: list[str], remote: dict[str, list[str]],
                 batch_page_size: int = 50):
        from wecom_client.contacts import WeComApiError

        self._err_cls = WeComApiError
        self.whitelist = whitelist
        self.remote = {u: list(v) for u, v in remote.items()}
        self.fail_members: set[str] = set()
        self.list_calls: dict[str, int] = {}
        self.batch_calls = 0
        self.batch_page_size = batch_page_size

    async def get_follow_user_list(self):
        return [{"userid": u} for u in self.whitelist]

    async def list_contacts(self, userid: str, cursor: str = ""):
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


def _make_task(db, task_type="customer_delta") -> int:
    from datetime import datetime

    from app.models import WeComSyncTask

    t = WeComSyncTask(task_type=task_type, trigger_type="manual", status="running",
                      total=0, success=0, fail=0, start_time=datetime.now())
    db.add(t)
    db.commit()
    db.refresh(t)
    return t.id


def _pair_rows(db, uid: str, euid: str):
    from sqlalchemy import select

    from app.models import WeComCustomer, WeComCustomerFollow

    frow = db.execute(
        select(WeComCustomerFollow).where(
            WeComCustomerFollow.wecom_userid == uid,
            WeComCustomerFollow.external_userid == euid,
        )
    ).scalar_one_or_none()
    crow = db.execute(
        select(WeComCustomer).where(WeComCustomer.external_userid == euid)
    ).scalar_one_or_none()
    return frow, crow


# ===========================================================================
# D1~D3 引擎级单测（mock client，内存库）
# ===========================================================================
def test_engine():
    print("== D1~D3 增量引擎（mock 企微，内存库）==")
    from sqlalchemy import select

    from app.models import WeComCustomer, WeComCustomerFollow, WeComSyncTask
    from app.sync.customer_delta import run_customer_delta

    # ---- D1 三态：新增 / 解除 / 未变化零写库 ----
    db, _ = _unit_session()
    client = MockDeltaClient(["A", "B"], {"A": ["e1", "e2"], "B": ["e2", "e3"]})
    task1 = _make_task(db)
    status1 = asyncio.run(run_customer_delta(db, client, task1))
    try:
        assert status1 == "success", status1
        f_a1, c_e1 = _pair_rows(db, "A", "e1")
        f_b3, c_e3 = _pair_rows(db, "B", "e3")
        assert f_a1 is not None and f_a1.status == 1 and f_b3 is not None and f_b3.status == 1
        assert c_e1 is not None and c_e1.status == 1
        customers = db.execute(select(WeComCustomer)).scalars().all()
        follows = db.execute(select(WeComCustomerFollow)).scalars().all()
        assert len(customers) == 3 and len(follows) == 4, (len(customers), len(follows))
        t1 = db.get(WeComSyncTask, task1)
        assert t1.status == "success" and t1.total == 9, (t1.status, t1.total)
        record("PASS", "D1a 首轮全量新增：3 客户 / 4 关系落库，任务 success", f"batch={client.batch_calls}")

        # 模拟变化：A 新增 e4；B 解除 e3；A 的 e1/e2 未变化
        client.remote = {"A": ["e1", "e2", "e4"], "B": ["e2"]}
        a1_sync_before, e1_sync_before = f_a1.sync_time, c_e1.sync_time
        f_a2, c_e2 = _pair_rows(db, "A", "e2")
        task2 = _make_task(db)
        client.batch_calls = 0
        status2 = asyncio.run(run_customer_delta(db, client, task2))
        f_a1, c_e1 = _pair_rows(db, "A", "e1")
        f_a4, c_e4 = _pair_rows(db, "A", "e4")
        f_b3, c_e3 = _pair_rows(db, "B", "e3")
        f_a2, c_e2 = _pair_rows(db, "A", "e2")
        assert status2 == "success", status2
        # 新增对：e4 落库
        assert f_a4 is not None and f_a4.status == 1 and c_e4.status == 1, "新增对应落库"
        # 解除对：B-e3 软删 + 客户 e3 软失效（无剩余有效关系）
        assert f_b3.status == 0, f_b3.status
        assert c_e3.status == 0, c_e3.status
        # 未变化行零写库：sync_time 不被刷新
        assert f_a1.sync_time == a1_sync_before, (f_a1.sync_time, a1_sync_before)
        assert c_e1.sync_time == e1_sync_before, (c_e1.sync_time, e1_sync_before)
        assert f_a2.sync_time is not None
        # batch 只对有新增对的成员发起（仅 A）
        assert client.batch_calls == 1, client.batch_calls
        t2 = db.get(WeComSyncTask, task2)
        assert t2.status == "success"
        record("PASS", "D1b 三态 diff：新增落库 / 解除软删+客户软失效 / 未变化 sync_time 不刷新",
               f"batch={client.batch_calls}（仅 A）")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "D1 三态 diff", f"{type(exc).__name__}: {exc}")

    # ---- D3 幂等重跑：无差异零写库 ----
    try:
        f_a1, c_e1 = _pair_rows(db, "A", "e1")
        f_a4, c_e4 = _pair_rows(db, "A", "e4")
        before = [(f_a1.sync_time, c_e1.sync_time, f_a4.sync_time, c_e4.sync_time)]
        client.batch_calls = 0
        task3 = _make_task(db)
        status3 = asyncio.run(run_customer_delta(db, client, task3))
        f_a1, c_e1 = _pair_rows(db, "A", "e1")
        f_a4, c_e4 = _pair_rows(db, "A", "e4")
        assert status3 == "success", status3
        assert client.batch_calls == 0, f"无差异不应发起 batch：{client.batch_calls}"
        after = [(f_a1.sync_time, c_e1.sync_time, f_a4.sync_time, c_e4.sync_time)]
        assert before == after, (before, after)
        t3 = db.get(WeComSyncTask, task3)
        assert t3.status == "success"
        record("PASS", "D3 幂等重跑：零 batch 调用 + 全部 sync_time 不刷新", "无变化零写库")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "D3 幂等重跑", f"{type(exc).__name__}: {exc}")

    # ---- D2 失败豁免：单成员 list 失败不误删 ----
    db2, _ = _unit_session()
    client2 = MockDeltaClient(["A", "B", "C"], {"A": ["a1"], "B": ["b1"], "C": ["c1"]})
    task4 = _make_task(db2)
    asyncio.run(run_customer_delta(db2, client2, task4))
    try:
        # 变化：B 全解除；C list 恒失败；A 不变
        client2.remote = {"A": ["a1"], "B": [], "C": ["c1"]}
        client2.fail_members = {"C"}
        client2.batch_calls = 0
        task5 = _make_task(db2)
        status5 = asyncio.run(run_customer_delta(db2, client2, task5))
        f_b1, c_b1 = _pair_rows(db2, "B", "b1")
        f_c1, c_c1 = _pair_rows(db2, "C", "c1")
        f_a1, c_a1 = _pair_rows(db2, "A", "a1")
        assert status5 == "partial", status5
        # B 正常解除（软删 + 客户软失效）
        assert f_b1.status == 0 and c_b1.status == 0, (f_b1.status, c_b1.status)
        # C 豁免：list 失败 → 名下关系不动（防误删）
        assert f_c1.status == 1 and c_c1.status == 1, (f_c1.status, c_c1.status)
        # A 未变化：零写库（batch 0 调用——A/B 均无新增对）
        assert client2.batch_calls == 0, client2.batch_calls
        assert f_a1.status == 1
        t5 = db2.get(WeComSyncTask, task5)
        assert t5.status == "partial" and t5.fail >= 1, (t5.status, t5.fail)
        record("PASS", "D2 失败豁免：C 名下不解除（防误删），B 正常解除，任务 partial",
               f"batch={client2.batch_calls}")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "D2 失败豁免", f"{type(exc).__name__}: {exc}")

    # ---- D4 调度挂载（stub scheduler，鸭子类型） ----
    from app.sync.scheduler import DELTA_JOB_ID, register_delta_job, register_sync_jobs

    class StubScheduler:
        def __init__(self):
            self.jobs = {}

        def remove_job(self, job_id):
            self.jobs.pop(job_id, None)

        def add_job(self, func, trigger=None, id=None, name=None, **kw):
            self.jobs[id] = {"trigger": trigger, "name": name, **kw}

    try:
        stub = StubScheduler()
        ids = register_sync_jobs(stub)
        assert set(ids) == {"sync_contact_full", "sync_stat_daily"}, ids
        assert stub.jobs["sync_contact_full"]["trigger"] == "cron"
        assert stub.jobs["sync_contact_full"]["hour"] == 3
        assert stub.jobs["sync_stat_daily"]["hour"] == 5, "W8 统计 05:00 cron 一并挂载"
        os.environ["SCRM_DELTA_INTERVAL_MINUTES"] = "45"
        delta_ids = register_delta_job(stub)  # env 注入 45 分钟
        assert delta_ids == [DELTA_JOB_ID], delta_ids
        assert stub.jobs[DELTA_JOB_ID]["trigger"] == "interval"
        assert stub.jobs[DELTA_JOB_ID]["minutes"] == 45, stub.jobs[DELTA_JOB_ID]
        os.environ["SCRM_DELTA_INTERVAL_MINUTES"] = "30"
        register_delta_job(stub, interval_minutes=15)  # 显式覆盖
        assert stub.jobs[DELTA_JOB_ID]["minutes"] == 15, stub.jobs[DELTA_JOB_ID]
        # 幂等重注册（remove+add 不报错）
        register_delta_job(stub)
        assert len(stub.jobs) == 3
        record("PASS", "D4 调度挂载：cron 03:00/05:00 + delta interval（env 可调/显式覆盖/幂等）",
               f"jobs={sorted(stub.jobs)}")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "D4 调度挂载", f"{type(exc).__name__}: {exc}")


# ===========================================================================
# E1/E2 API 级验证（起服务 + 库内造数）
# ===========================================================================
def start_server():
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update({
        "SCRM_KEK": KEK_FILE.read_text(encoding="utf-8").strip(),
        "DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{TEST_DB.as_posix()}",
        "SCRM_ADMIN_PASSWORD": ADMIN_PASSWORD,
        "HOST": "127.0.0.1", "PORT": str(port), "PYTHONUNBUFFERED": "1",
    })
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "w10_delta_server.log"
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


def test_e2e(base: str):
    print("== E1/E2 API 级验证 ==")
    r = httpx.post(f"{base}{AUTH_BASE}/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    token = r.json()["token"]

    # 401 未登录
    r = httpx.post(f"{base}{SYNC_BASE}/customer-delta")
    assert r.status_code == 401, r.text
    record("PASS", "E1 触发未登录 401")

    # 403 viewer
    r = httpx.post(f"{base}{AUTH_BASE}/users", headers={"Authorization": f"Bearer {token}"},
                   json={"username": "deltaviewer", "password": "Viewer#2026", "role": "viewer"})
    if r.status_code in (200, 201):
        r2 = httpx.post(f"{base}{AUTH_BASE}/login",
                        json={"username": "deltaviewer", "password": "Viewer#2026"})
        vtoken = r2.json().get("token")
        r = httpx.post(f"{base}{SYNC_BASE}/customer-delta",
                       headers={"Authorization": f"Bearer {vtoken}"})
        assert r.status_code == 403, r.text
        record("PASS", "E1 viewer 触发 403")
    else:
        record("SKIP", "E1 viewer 触发 403", f"建用户失败 {r.status_code}")

    # 400 无客户联系 secret 配置
    r = httpx.post(f"{base}{SYNC_BASE}/customer-delta", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 400, r.text
    record("PASS", "E1 无配置触发 400")

    # latest 无记录 404
    r = httpx.get(f"{base}{SYNC_BASE}/customer-delta/latest", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 404, r.text
    record("PASS", "E1 latest 无记录 404")

    # E2 互斥双向 409
    from datetime import datetime

    from app.db import SessionLocal
    from app.models import WeComSyncTask

    with SessionLocal() as db:
        db.add(WeComSyncTask(task_type="customer_init", trigger_type="manual", status="running",
                             total=0, success=0, fail=0, start_time=datetime.now()))
        db.commit()
    r = httpx.post(f"{base}{SYNC_BASE}/customer-delta", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 409, r.text
    record("PASS", "E2 互斥 409：init running → delta 拒绝")

    with SessionLocal() as db:
        db.add(WeComSyncTask(task_type="customer_delta", trigger_type="manual", status="running",
                             total=0, success=0, fail=0, start_time=datetime.now()))
        db.commit()
    r = httpx.post(f"{base}{SYNC_BASE}/customer-init", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 409, r.text
    record("PASS", "E2 互斥 409：delta running → init 拒绝")


def main() -> int:
    print(f"W10 T3 增量同步自测（dialect={DB_LABEL}）")
    if os.environ.get("DATABASE_URL", "").startswith("mysql"):
        from tests._qa_db_hook import reset_mysql_qa_if_needed
        reset_mysql_qa_if_needed()  # MySQL 回归模式：清空 scrm_qa 全表（残留用户会污染登录）
    elif TEST_DB.exists():
        TEST_DB.unlink()
    # 引擎单测用独立内存库，E2E 用 TEST_DB（服务需先建表）
    from app.db import init_tables

    init_tables()  # E2E 服务库建表（TEST_DB）
    test_engine()
    proc, base = start_server()
    try:
        test_e2e(base)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    passed = sum(1 for s, _, _ in results if s == "PASS")
    failed = sum(1 for s, _, _ in results if s == "FAIL")
    skipped = sum(1 for s, _, _ in results if s == "SKIP")
    lines = [f"W10 T3 增量同步自测报告（dialect={DB_LABEL}）| PASS {passed} | FAIL {failed} | SKIP {skipped}", ""]
    for status, name, msg in results:
        lines.append(f"[{status}] {name}" + (f" —— {msg}" if msg else ""))
    REPORT_FILE.write_text("\n".join(lines), encoding="utf-8")
    print("=" * 72)
    print(f"结果：{passed} PASS / {failed} FAIL / {skipped} SKIP")
    print(f"报告: {REPORT_FILE}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
