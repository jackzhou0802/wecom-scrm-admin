# -*- coding: utf-8 -*-
"""初始化/增量/行级查询压测入口（W10 T5，w10_design.md §T5.1）。

端到端链路：mock 企微子进程 ←SCRM_WECOM_API_BASE← 应用服务子进程（run.py）→ 压测库
（独立 bench 库，绝不指向 scrm/scrm_qa；8300 端口不占——服务/mock 均随机空闲端口）。

模式（--mode）：
- init    60 万（或 --scale 缩放）初始化压测：触发 POST /customer-init → 3s 轮询进度
          → 终态后行数对账（60 万 follow / 45 万 customer）+ batch 调用数 + 分片耗时分布
          + 服务进程内存峰值（tasklist 轮询，psutil 可用则优先）
- resume  init 中断续跑压测：init 跑 --kill-after 秒后 kill -9 服务 → 重启 → resume
          → 只补跑非 done 分片 → 行数对账不重复不遗漏
- delta   增量压测：0 变化轮（耗时 + 零写库断言）+ 小变更轮（mock 注入 1000 新对 → 耗时 + 对账）
- query   行级四档客户列表 P95（ALL/SUB/DEPT/SELF，1 万客户成员 × 3 连发，60 万库复测 PRD ≤2s）
- all     init → delta → query 顺序执行

产出：tests/qa_logs/w10_bench/bench_report.json + 控制台摘要。

用法示例：
  python tests/w10_sim/run_init_bench.py --scale 0.1 --mode init          # 6 万 dry-run
  python tests/w10_sim/run_init_bench.py --mode all                      # 60 万全量
  SCRM_BENCH_DATABASE_URL='mysql+pymysql://...' python tests/w10_sim/run_init_bench.py --mode all
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_DIR = Path(__file__).resolve().parents[2]
SIM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SIM_DIR))
sys.path.insert(0, str(PROJECT_DIR))  # app/wecom_client 可达（seed.prepare_bench_db 用）

import httpx  # noqa: E402

from seed import (  # noqa: E402
    DEFAULT_BENCH_MYSQL,
    DEFAULT_BENCH_SQLITE,
    SimSpec,
    db_counts,
    prepare_bench_db,
    shard_stats,
    sim_digest,
)

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs" / "w10_bench"
AUTH_BASE = "/api/v1/auth"
SYNC_BASE = "/api/v1/wecom/sync"
CUST_BASE = "/api/v1/wecom/customers"
ADMIN_PASSWORD = "W10Bench#2026"

# 压测窗口关闭 delta 定时任务（interval 设为约 7 年，等效禁用，防自动轮次干扰对账）
DELTA_DISABLE_MINUTES = 4000000


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _resolve_db_url(args: argparse.Namespace) -> str:
    if args.db_url:
        return args.db_url
    if args.dialect == "mysql":
        return os.environ.get("SCRM_BENCH_DATABASE_URL") or DEFAULT_BENCH_MYSQL
    return DEFAULT_BENCH_SQLITE


def _resolve_scale(args: argparse.Namespace) -> SimSpec:
    """scale 1.0 → 600×1000（60 万对）；0.1 → 60×1000（6 万对 dry-run）。

    --per-member 可覆盖每成员关系数（默认 1000）：6 万 dry-run 默认 60 成员仅 1 片，
    无法演练「并发 + kill-shard 1 断点续跑」；用 --scale 0.2 --per-member 500 得
    120 成员 × 500 = 6 万对、2 片（100/20），保持 6 万规模又覆盖并发 resume。
    """
    members = max(1, int(round(600 * args.scale)))
    per_member = max(1, int(args.per_member))
    return SimSpec(members=members, per_member=per_member)


class MemSampler:
    """服务进程内存峰值采样：psutil 可用用 RSS；否则 tasklist 兜底（Windows）。"""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.peak_mb = 0.0
        try:
            import psutil  # noqa: PLC0415

            self._ps = psutil.Process(pid)
        except Exception:  # noqa: BLE001
            self._ps = None

    def sample(self) -> float:
        mb = 0.0
        if self._ps is not None:
            try:
                mb = self._ps.memory_info().rss / (1024 * 1024)
            except Exception:  # noqa: BLE001
                mb = 0.0
        else:
            try:
                # tasklist 输出为 ANSI/GBK 编码（中文环境），显式指定防解码崩溃
                out = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {self.pid}", "/FO", "CSV", "/NH"],
                    capture_output=True, text=True, encoding="gbk", errors="replace",
                    timeout=5).stdout or ""
                for line in out.splitlines():
                    parts = [p.strip('"') for p in line.split('","')]
                    # CSV/NH 列序：映像名, PID, 会话名, 会话号, 内存(K)——内存是末列
                    if len(parts) >= 5 and str(self.pid) in parts[1]:
                        mem = parts[-1].replace(",", "").replace(" K", "").replace("K", "")
                        mb = float(mem) / 1024
            except Exception:  # noqa: BLE001
                mb = 0.0
        self.peak_mb = max(self.peak_mb, mb)
        return mb


class BenchHarness:
    """压测 harness：mock + 服务子进程生命周期与指标采集。"""

    def __init__(self, db_url: str, spec: SimSpec, rate_interval: float) -> None:
        self.db_url = db_url
        self.spec = spec
        self.rate_interval = rate_interval
        self.mock_proc: Optional[subprocess.Popen] = None
        self.svc_proc: Optional[subprocess.Popen] = None
        self.svc_base = ""
        self.mock_port = _free_port()
        self.svc_port = _free_port()
        self.mem: Optional[MemSampler] = None
        LOG_DIR.mkdir(parents=True, exist_ok=True)

    # ---------------- mock 企微子进程 ----------------
    def start_mock(self) -> None:
        self.mock_proc = subprocess.Popen(
            [sys.executable, str(SIM_DIR / "mock_wecom.py"),
             "--port", str(self.mock_port),
             "--members", str(self.spec.members),
             "--per-member", str(self.spec.per_member)],
            stdout=open(LOG_DIR / "mock_wecom.log", "w", encoding="utf-8"),
            stderr=subprocess.STDOUT)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if httpx.get(f"http://127.0.0.1:{self.mock_port}/healthz",
                             timeout=2).status_code == 200:
                    # 等 sim 数据装配完成（/healthz 不依赖数据，再探 /_sim/summary）
                    httpx.get(f"http://127.0.0.1:{self.mock_port}/_sim/summary", timeout=10)
                    return
            except httpx.HTTPError:
                time.sleep(0.3)
        raise RuntimeError("mock 企微 30s 内未就绪")

    # ---------------- 应用服务子进程 ----------------
    def start_service(self) -> None:
        env = os.environ.copy()
        env.update({
            "SCRM_KEK": KEK_FILE.read_text(encoding="utf-8").strip(),
            "DATABASE_URL": self.db_url,
            "SCRM_WECOM_API_BASE": f"http://127.0.0.1:{self.mock_port}",
            "SCRM_ADMIN_PASSWORD": ADMIN_PASSWORD,
            "SCRM_INIT_RATE_INTERVAL": str(self.rate_interval),
            "SCRM_DELTA_INTERVAL_MINUTES": str(DELTA_DISABLE_MINUTES),
            "HOST": "127.0.0.1", "PORT": str(self.svc_port),
            "PYTHONUNBUFFERED": "1",
        })
        self.svc_proc = subprocess.Popen(
            [sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
            stdout=open(LOG_DIR / "bench_service.log", "a", encoding="utf-8"),
            stderr=subprocess.STDOUT)
        self.mem = MemSampler(self.svc_proc.pid)
        base = f"http://127.0.0.1:{self.svc_port}"
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if httpx.get(f"{base}/healthz", timeout=2).status_code == 200:
                    self.svc_base = base
                    return
            except httpx.HTTPError:
                time.sleep(0.3)
        raise RuntimeError("压测服务 30s 内未就绪")

    def kill_service(self) -> None:
        """模拟崩溃：先 terminate 后 kill（Windows 无 SIGKILL 等价物，硬杀用 kill()）。"""
        if self.svc_proc is not None:
            self.svc_proc.kill()
            self.svc_proc.wait(timeout=10)
            self.svc_proc = None
            self.svc_base = ""

    def stop(self) -> None:
        self.kill_service()
        if self.mock_proc is not None:
            self.mock_proc.terminate()
            try:
                self.mock_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.mock_proc.kill()
            self.mock_proc = None

    # ---------------- HTTP 助手 ----------------
    def login(self) -> str:
        r = httpx.post(f"{self.svc_base}{AUTH_BASE}/login",
                       json={"username": "admin", "password": ADMIN_PASSWORD}, timeout=15)
        assert r.status_code == 200, f"登录失败：{r.status_code} {r.text[:200]}"
        return r.json()["token"]

    def mock_url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.mock_port}{path}"

    def trigger_init(self, token: str) -> Dict[str, Any]:
        r = httpx.post(f"{self.svc_base}{SYNC_BASE}/customer-init",
                       headers={"Authorization": f"Bearer {token}"}, timeout=30)
        assert r.status_code == 200, f"触发 init 失败：{r.status_code} {r.text[:300]}"
        return r.json()

    def poll_init(self, token: str, init_task_id: int,
                  interval: float = 3.0, max_wait: float = 28800.0) -> Dict[str, Any]:
        """轮询进度至终态；沿途采样内存。返回最终进度响应。

        容错：SQLite 写事务期间轮询 GET 可能被阻塞超时（引擎 shard 级 commit
        持锁窗口），瞬时 httpx.HTTPError 记日志重试，不中止压测。
        """
        url = f"{self.svc_base}{SYNC_BASE}/customer-init/{init_task_id}"
        headers = {"Authorization": f"Bearer {token}"}
        last: Dict[str, Any] = {}
        deadline = time.time() + max_wait
        while time.time() < deadline:
            try:
                r = httpx.get(url, headers=headers, timeout=15)
            except httpx.HTTPError as exc:
                print(f"  [poll] 请求异常 {type(exc).__name__}（写锁阻塞/瞬断，重试）", flush=True)
                time.sleep(interval)
                continue
            if r.status_code == 200:
                last = r.json()
                print(f"  [poll] progress={last.get('progress')}% "
                      f"shards={last.get('finished_shards')}/{last.get('total_shards')} "
                      f"mem={self.mem.sample() if self.mem else 0:.0f}MB", flush=True)
                if last.get("status") in ("completed", "failed"):
                    return last
            elif r.status_code == 404:
                print("  [poll] 进度端点 404（主任务行未落库，稍后重试）", flush=True)
            time.sleep(interval)
        raise TimeoutError(f"init #{init_task_id} {max_wait}s 内未达终态")

    def latest_init(self, token: str) -> Optional[Dict[str, Any]]:
        r = httpx.get(f"{self.svc_base}{SYNC_BASE}/customer-init/latest",
                      headers={"Authorization": f"Bearer {token}"}, timeout=15)
        return r.json() if r.status_code == 200 else None


# ---------------------------------------------------------------------------
# 各模式实现
# ---------------------------------------------------------------------------
def mode_init(h: BenchHarness, token: str, out: Dict[str, Any]) -> Dict[str, Any]:
    """初始化压测：触发 → 轮询 → 对账 → 指标。"""
    httpx.post(h.mock_url("/_sim/stats/reset"), timeout=10)
    trig = h.trigger_init(token)
    t0 = time.time()
    final = h.poll_init(token, int(trig["init_task_id"]))
    elapsed = time.time() - t0

    stats = httpx.get(h.mock_url("/_sim/stats"), timeout=10).json()
    summary = httpx.get(h.mock_url("/_sim/summary"), timeout=10).json()
    counts = db_counts(h.db_url)
    shards = shard_stats(h.db_url, int(trig["init_task_id"]))

    expected_pairs = sum(len(v) for v in _relations_of(h).values())
    expected_customers = summary["customer_total"]
    result = {
        "mode": "init",
        "init_task_id": trig["init_task_id"],
        "status": final.get("status"),
        "elapsed_sec": round(elapsed, 1),
        "total_shards": final.get("total_shards"),
        "reconcile": {
            "expected_follow": expected_pairs, "actual_follow": counts["follow_active"],
            "expected_customer": expected_customers, "actual_customer": counts["customer"],
            "follow_match": counts["follow_active"] == expected_pairs,
            "customer_match": counts["customer"] == expected_customers,
        },
        "batch_calls": stats["endpoint_calls"].get("batch_get_by_user", 0),
        "gettoken_calls": stats["endpoint_calls"].get("gettoken", 0),
        "shard_stats": shards,
        "service_mem_peak_mb": round(h.mem.peak_mb, 1) if h.mem else None,
        "init_task": {k: final.get(k) for k in
                      ("customer_inserted", "customer_updated", "customer_skipped",
                       "follow_inserted", "follow_updated")},
    }
    out.update(result)
    print(f"  [init] status={result['status']} elapsed={elapsed:.0f}s "
          f"follow={counts['follow_active']}/{expected_pairs} "
          f"customer={counts['customer']}/{expected_customers} "
          f"batch_calls={result['batch_calls']} mem_peak={result['service_mem_peak_mb']}MB")
    return result


def _relations_of(h: BenchHarness) -> Dict[str, List[str]]:
    """mock 内存关系（对账基准）：经 /_sim/summary 无法逐对获取，用规模断言替代——
    通过 seed 重建同参数关系仅取规模（避免子进程/进程间传 60 万行）。"""
    from seed import build_sim_data

    relations, _ = build_sim_data(h.spec)
    return relations


def _wait_shard_running(db_url: str, init_task_id: int, shard_index: int,
                        timeout: float = 28800.0) -> bool:
    """直连 bench 库轮询等待指定分片进入 running（kill -9 中断点对齐）。

    team-lead 细则：中断演练点选「第 2 片执行中」——即 shard_index=1 置 running
    且尚未 finished（第 1 片已提交落库、第 2 片灌库中被杀 → resume 只补非 done）。
    sqlite 写锁期间 SELECT 可能 busy，容错重试。
    """
    from sqlalchemy import create_engine, select

    from app.models import WeComCustomerInitShard

    deadline = time.time() + timeout
    engine = create_engine(db_url, future=True)
    try:
        while time.time() < deadline:
            try:
                with engine.connect() as conn:
                    row = conn.execute(
                        select(WeComCustomerInitShard.status)
                        .where(WeComCustomerInitShard.init_task_id == init_task_id,
                               WeComCustomerInitShard.shard_index == shard_index)
                    ).scalar_one_or_none()
                if row == "running":
                    return True
            except Exception:  # noqa: BLE001  # busy/瞬时连接异常：重试
                pass
            time.sleep(2.0)
        return False
    finally:
        engine.dispose()


def mode_resume(h: BenchHarness, token: str, out: Dict[str, Any],
                kill_after: float, kill_shard: Optional[int] = None) -> Dict[str, Any]:
    """中断续跑压测：init 中途硬杀 → 重启服务（启动恢复）→ resume → 对账。

    kill_shard 指定中断点分片号（0 起；team-lead 细则：第 2 片执行中 → 传 1），
    未指定按 kill_after 秒硬杀。
    """
    trig = h.trigger_init(token)
    init_task_id = int(trig["init_task_id"])
    if kill_shard is not None:
        print(f"  [resume] init #{init_task_id} 等待第 {kill_shard + 1} 片进入 running 后硬杀", flush=True)
        hit = _wait_shard_running(h.db_url, init_task_id, kill_shard)
        assert hit, f"{h.db_url} 等待 shard {kill_shard} running 超时"
        print(f"  [resume] shard {kill_shard} running 中 → 硬杀服务进程", flush=True)
    else:
        print(f"  [resume] init #{init_task_id} 运行 {kill_after}s 后硬杀服务进程", flush=True)
        time.sleep(kill_after)
    h.kill_service()
    time.sleep(1)
    h.start_service()
    token = h.login()
    r = httpx.post(f"{h.svc_base}{SYNC_BASE}/customer-init/{init_task_id}/resume",
                   headers={"Authorization": f"Bearer {token}"}, timeout=30)
    assert r.status_code == 200, f"resume 失败：{r.status_code} {r.text[:300]}"
    final = h.poll_init(token, init_task_id)
    counts = db_counts(h.db_url)
    shards = shard_stats(h.db_url, init_task_id)
    expected_pairs = sum(len(v) for v in _relations_of(h).values())
    summary = httpx.get(h.mock_url("/_sim/summary"), timeout=10).json()
    result = {
        "mode": "resume",
        "init_task_id": init_task_id,
        "status": final.get("status"),
        "kill_after_sec": kill_after,
        "reconcile": {
            "expected_follow": expected_pairs,
            "actual_follow": counts["follow_active"],
            "expected_customer": summary["customer_total"],
            "actual_customer": counts["customer"],
            "no_dup_no_missing": counts["follow_active"] == expected_pairs
                                 and counts["customer"] == summary["customer_total"],
        },
        "shard_stats": shards,
    }
    out.update(result)
    print(f"  [resume] status={result['status']} follow={counts['follow_active']}/"
          f"{expected_pairs} customer={counts['customer']}/{summary['customer_total']}")
    return result


def mode_delta(h: BenchHarness, token: str, out: Dict[str, Any]) -> Dict[str, Any]:
    """增量压测：0 变化轮（零写库断言）+ 小变更轮（1000 新对）。"""
    results: Dict[str, Any] = {}

    def run_delta_round(label: str) -> Dict[str, Any]:
        httpx.post(h.mock_url("/_sim/stats/reset"), timeout=10)
        before = db_counts(h.db_url)
        before_max = _max_follow_sync_time(h.db_url)
        t0 = time.time()
        r = httpx.post(f"{h.svc_base}{SYNC_BASE}/customer-delta",
                       headers={"Authorization": f"Bearer {token}"}, timeout=30)
        assert r.status_code == 200, f"触发 delta 失败：{r.status_code} {r.text[:300]}"
        task_id = int(r.json().get("task_id") or 0)
        final = _poll_sync_task(h, token, task_id)
        elapsed = time.time() - t0
        after = db_counts(h.db_url)
        after_max = _max_follow_sync_time(h.db_url)
        stats = httpx.get(h.mock_url("/_sim/stats"), timeout=10).json()
        return {
            "round": label, "task_id": task_id, "status": final.get("status"),
            "elapsed_sec": round(elapsed, 1),
            "list_calls": stats["endpoint_calls"].get("externalcontact_list", 0),
            "zero_write": (before == after and before_max == after_max),
            "counts_after": after,
        }

    results["idle"] = run_delta_round("0变化轮")
    add = httpx.post(h.mock_url("/_sim/delta/add-pairs"), json={"count": 1000}, timeout=15).json()
    results["small_change"] = run_delta_round("小变更轮(+1000对)")
    results["small_change"]["expected_new_pairs"] = add["added"]
    results["small_change"]["actual_new_follow"] = (
        results["small_change"]["counts_after"]["follow_active"]
        - results["idle"]["counts_after"]["follow_active"])
    out["delta"] = results
    print(f"  [delta] idle={results['idle']['elapsed_sec']}s zero_write="
          f"{results['idle']['zero_write']} | +1000对 {results['small_change']['elapsed_sec']}s "
          f"新增 follow={results['small_change']['actual_new_follow']}")
    return results


def _max_follow_sync_time(db_url: str):
    from sqlalchemy import create_engine, func, select

    from app.models import WeComCustomerFollow

    engine = create_engine(db_url, future=True)
    with engine.connect() as conn:
        v = conn.execute(select(func.max(WeComCustomerFollow.sync_time))).scalar()
    engine.dispose()
    return str(v)


def _poll_sync_task(h: BenchHarness, token: str, task_id: int,
                    interval: float = 2.0, max_wait: float = 28800.0) -> Dict[str, Any]:
    url = f"{h.svc_base}{SYNC_BASE}/tasks/{task_id}"
    headers = {"Authorization": f"Bearer {token}"}
    deadline = time.time() + max_wait
    while time.time() < deadline:
        try:
            r = httpx.get(url, headers=headers, timeout=15)
        except httpx.HTTPError as exc:
            print(f"  [delta poll] 请求异常 {type(exc).__name__}（重试）", flush=True)
            time.sleep(interval)
            continue
        if r.status_code == 200:
            data = r.json()
            if data.get("status") in ("success", "failed", "partial"):
                return data
        time.sleep(interval)
    raise TimeoutError(f"delta task #{task_id} {max_wait}s 内未达终态")


def mode_query(h: BenchHarness, token: str, out: Dict[str, Any]) -> Dict[str, Any]:
    """行级四档客户列表 P95（60 万库复测 PRD ≤2s；1 万客户成员 × 3 连发）。

    四档口径（data_scope.VisibleScope）：
    - ALL：member_ids=None（全量）
    - SUB：前 50% 成员（海量行集）
    - DEPT：1/3 成员
    - SELF：1 名万级客户成员（万级行集，PRD ≤2s 主口径）
    """
    from datetime import datetime
    from functools import reduce

    from sqlalchemy import create_engine, func, select
    from sqlalchemy.orm import sessionmaker

    from app.data_scope import VisibleScope, apply_follow_member_scope
    from app.models import WeComCustomer, WeComCustomerFollow, WeComMember

    engine = create_engine(h.db_url, future=True)
    Session = sessionmaker(bind=engine, future=True)

    # 挑一个关系数最多的成员（≈1000+ 客户，万级口径在 60 万库由共享放大）
    with Session() as db:
        rows = db.execute(
            select(WeComMember.id, WeComMember.wecom_userid,
                   func.count(WeComCustomerFollow.id))
            .join(WeComCustomerFollow, WeComCustomerFollow.member_id == WeComMember.id)
            .where(WeComCustomerFollow.status == 1)
            .group_by(WeComMember.id, WeComMember.wecom_userid)
            .order_by(func.count(WeComCustomerFollow.id).desc())
        ).all()
        member_ids = [r[0] for r in rows]
        top_member = rows[0][0]
    assert member_ids, "bench 库无成员（先跑 init）"

    def timed_query(scope: VisibleScope, name_filter: Optional[str]) -> float:
        with Session() as db:
            stmt = (
                select(WeComCustomer.id, WeComCustomer.name, WeComCustomer.status)
                .join(WeComCustomerFollow, WeComCustomerFollow.customer_id == WeComCustomer.id)
                .where(WeComCustomerFollow.status == 1, WeComCustomer.status == 1)
            )
            stmt = apply_follow_member_scope(stmt, scope, WeComCustomerFollow.member_id)
            if name_filter:
                stmt = stmt.where(WeComCustomer.name.like(f"%{name_filter}%"))
            stmt = stmt.distinct().limit(20)
            t0 = time.time()
            db.execute(stmt).all()
            return (time.time() - t0) * 1000

    tiers = {
        "ALL": VisibleScope(level="ALL", dept_ids=None, member_ids=None, wecom_userids=None),
        "SUB": VisibleScope(level="SUB", dept_ids=None,
                            member_ids=frozenset(member_ids[:len(member_ids) // 2]),
                            wecom_userids=None),
        "DEPT": VisibleScope(level="DEPT", dept_ids=None,
                             member_ids=frozenset(member_ids[:len(member_ids) // 3]),
                             wecom_userids=None),
        "SELF": VisibleScope(level="SELF", dept_ids=None,
                             member_ids=frozenset([top_member]), wecom_userids=None),
    }
    report: Dict[str, Any] = {}
    for tier, scope in tiers.items():
        runs = [timed_query(scope, None) for _ in range(3)]
        runs_name = [timed_query(scope, "仿真客户9") for _ in range(3)]
        report[tier] = {
            "ms_runs": [round(x, 1) for x in runs],
            "p95_ms": round(sorted(runs)[-1], 1),
            "ms_runs_namefilter": [round(x, 1) for x in runs_name],
            "p95_namefilter_ms": round(sorted(runs_name)[-1], 1),
        }
        print(f"  [query] {tier}: p95={report[tier]['p95_ms']}ms "
              f"名称筛选 p95={report[tier]['p95_namefilter_ms']}ms")
    engine.dispose()
    out["query_p95"] = report
    return report


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="W10 T5 60 万压测入口")
    parser.add_argument("--mode", default="init", choices=["init", "resume", "delta", "query", "all"])
    parser.add_argument("--scale", type=float, default=1.0,
                        help="1.0=60万全量；0.1=6万 dry-run")
    parser.add_argument("--per-member", type=int, default=1000,
                        help="每成员关系数（默认 1000；dry-run 可用 500 换更多分片演练并发）")
    parser.add_argument("--dialect", default="sqlite", choices=["sqlite", "mysql"])
    parser.add_argument("--db-url", default=None, help="压测库 DSN（默认按 dialect 选 scrm_bench/sqlite）")
    parser.add_argument("--rate-interval", type=float, default=0.1,
                        help="初始化频控间隔（SCRM_INIT_RATE_INTERVAL）")
    parser.add_argument("--kill-after", type=float, default=20.0,
                        help="resume 模式：init 运行多少秒后硬杀")
    parser.add_argument("--kill-shard", type=int, default=None,
                        help="resume 模式：指定中断点分片号（0 起），等待该分片 running 后硬杀；"
                             "优先于 --kill-after（正式压测细则：第 2 片执行中 → 1）")
    parser.add_argument("--no-reset", action="store_true",
                        help="保留 bench 库已灌数据（delta/query 复测模式）")
    parser.add_argument("--keep", action="store_true", help="结束时保留 mock/服务进程（调试用）")
    args = parser.parse_args()

    spec = _resolve_scale(args)
    # bench 进程自身加密配置行需要 KEK（服务子进程在 start_service 里单独注入）
    os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
    db_url = prepare_bench_db(_resolve_db_url(args), os.environ["SCRM_KEK"],
                              reset=not args.no_reset)
    digest = sim_digest(spec)
    print(f"W10 T5 压测 | mode={args.mode} scale={args.scale} "
          f"members={spec.members} pairs={spec.members * spec.per_member} "
          f"unique≈{spec.unique_customers} dialect={'mysql' if db_url.startswith('mysql') else 'sqlite'}")
    print(f"  digest={digest}（确定性可重放）\n  bench_db={db_url}")

    h = BenchHarness(db_url, spec, args.rate_interval)
    out: Dict[str, Any] = {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "mode": args.mode, "scale": args.scale,
        "members": spec.members, "pairs": spec.members * spec.per_member,
        "unique_customers": spec.unique_customers, "digest": digest,
        "db_url_label": "mysql" if db_url.startswith("mysql") else "sqlite",
        "rate_interval": args.rate_interval,
    }
    exit_code = 0
    try:
        h.start_mock()
        h.start_service()
        token = h.login()
        modes = ["init", "delta", "query"] if args.mode == "all" else [args.mode]
        for m in modes:
            if m == "init":
                res = mode_init(h, token, out)
                if not res["reconcile"]["follow_match"] or not res["reconcile"]["customer_match"]:
                    exit_code = 1
            elif m == "resume":
                res = mode_resume(h, token, out, args.kill_after, args.kill_shard)
                if not res["reconcile"]["no_dup_no_missing"]:
                    exit_code = 1
            elif m == "delta":
                mode_delta(h, token, out)
            elif m == "query":
                mode_query(h, token, out)
    finally:
        if not args.keep:
            h.stop()
        else:
            print(f"  [keep] mock=: {h.mock_port}  svc=: {h.svc_port}（进程保留）")

    report_path = LOG_DIR / "bench_report.json"
    report_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("=" * 72)
    print(f"压测完成 → {report_path}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
