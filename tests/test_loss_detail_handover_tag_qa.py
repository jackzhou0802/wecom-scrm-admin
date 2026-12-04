# -*- coding: utf-8 -*-
"""流失明细「内部交接」标注专项回归（2026-12-04 feat/loss-detail-handover-tag）。

背景：wecom_follow_loss_event 记录一切跟进关系 1→0 解除（交接也会解除原跟进
关系），此前 /loss-detail 一律标「删除/拉黑」→ 交接被误报为客户流失（线上实
测 203 条流水中 61 客户为交接场景）。方案 A：按页判断「客户当前仍被其他成员
以 add_way∈{201,202}（继承/分配路径）有效持有」→ 标「内部交接」；流失统计
数字不动（官方 92132 口径本就不含交接）。

覆盖点：
  H1 客户被其他成员以 202 持有 → 内部交接
  H2 客户被「同成员」以 202 重新持有（丢失后经分配回流） → 删除/拉黑
  H3 客户无任何有效跟进人 → 删除/拉黑
  H4 客户被其他成员以 add_way=1（主动添加）持有 → 删除/拉黑（201/202 之外不算）
  H5 客户同时被多个 201/202 成员持有 → 内部交接
  H6 member_userid 筛选下标注不漂移
  H7 流水总量不受影响（total=5，标注只改类型不改行数）

运行（QA MySQL，须在服务器 /tmp/msd_qa/wecom-admin 下）：
  source /tmp/msd_qa/.qa_env 2>/dev/null; \
  SCRM_TEST_DATABASE_URL="mysql+pymysql://wecom_admin:<pwd>@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4" \
  SCRM_KEK="$(cat /tmp/msd_qa/.kek_test)" python tests/test_loss_detail_handover_tag_qa.py
（未注入 SCRM_TEST_DATABASE_URL 时自动退回 sqlite 临时库，便于本地快速自测）
"""
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_loss_handover_report.txt"

if not os.environ.get("SCRM_KEK") and KEK_FILE.exists():
    os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("SCRM_ADMIN_PASSWORD", "LossHand_Admin_9x")
os.environ.setdefault("SCRM_SCOPE_CACHE_TTL_SECONDS", "0")
os.environ.setdefault("SCRM_WECOM_API_BASE", "http://127.0.0.1:9")  # 不出网

import httpx  # noqa: E402

results = []
AUTH_BASE = "/api/v1/auth"
STAT_API = "/api/v1/wecom/stats"
ADMIN_PASSWORD = os.environ["SCRM_ADMIN_PASSWORD"]

NOW = datetime.now()
LOSS_TIME = (NOW - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")

SEED_DEPTS = [
    (1, "总部", None, 0, 0),
    (10, "成都宝悦", 1, 10, 1),
    (11, "成都宝创", 1, 11, 1),
]
SEED_MEMBERS = [
    ("zhangsan", "张三", [10], 1),
    ("lisi", "李四", [11], 1),
    ("wangwu", "王五", [1], 1),
]

# 有效跟进：(ext, userid, add_way) —— status=1 现持有人
SEED_ACTIVE_FOLLOWS = [
    ("H1", "lisi", 202),
    ("H2", "zhangsan", 202),   # 同成员重新获得（分配回流）
    ("H4", "wangwu", 1),
    ("H5", "lisi", 201),
    ("H5", "zhangsan", 201),
]

# 流失流水：(ext, 失去者 userid) —— H3 无现持有人
SEED_LOSS_EVENTS = [
    ("H1", "zhangsan"),
    ("H2", "zhangsan"),
    ("H3", "lisi"),
    ("H4", "lisi"),
    ("H5", "wangwu"),
]

# 期望标注
EXPECT = {"H1": "内部交接", "H2": "删除/拉黑", "H3": "删除/拉黑",
          "H4": "删除/拉黑", "H5": "内部交接"}


def record(status, name, msg=""):
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def seed_org():
    from tests._qa_db_hook import qa_execute
    db_url = os.environ["DATABASE_URL"]
    now = NOW.strftime("%Y-%m-%d %H:%M:%S")

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=db_url)

    for wecom_id, name, parent, order, is_store in SEED_DEPTS:
        _ex(
            "INSERT INTO wecom_department (wecom_dept_id,name,wecom_parent_id,"
            "order_no,is_store,store_name,status,sync_time,creator,create_time,updater,"
            "update_time,deleted) VALUES (?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (wecom_id, name, wecom_id, order, is_store, name, now, now, now))
    dept_rows = qa_execute(
        "SELECT id, wecom_dept_id FROM wecom_department", (), db_url=db_url, commit=False)
    wid2local = {r[1]: r[0] for r in dept_rows}
    for wecom_id, name, parent, order, is_store in SEED_DEPTS:
        _ex(
            "UPDATE wecom_department SET parent_id=? WHERE wecom_dept_id=?",
            (wid2local[parent] if parent is not None else None, wecom_id))
    for userid, name, dept_list, status in SEED_MEMBERS:
        _ex(
            "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,"
            "is_leader,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,NULL,?,NULL,0,?,?,'admin',?,'admin',?,0)",
            (userid, name, wid2local[dept_list[0]], status, now, now, now))
    id_rows = qa_execute(
        "SELECT id, wecom_userid FROM wecom_member", (), db_url=db_url, commit=False)
    uid2mid = {r[1]: r[0] for r in id_rows}
    for userid, _name, dept_list, _status in SEED_MEMBERS:
        for d in dept_list:
            _ex(
                "INSERT INTO wecom_member_dept (member_id,department_id) VALUES (?,?)",
                (uid2mid[userid], wid2local[d]))

    # 客户主表
    ext_full_map = {}
    for ext in ["H1", "H2", "H3", "H4", "H5"]:
        ext_full = f"woHand{ext}"
        ext_full_map[ext] = ext_full
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,?,'admin',?,'admin',?,0)",
            (ext_full, f"交接客户{ext}", now, now, now))
    cust_rows = qa_execute(
        "SELECT id, external_userid FROM wecom_customer", (), db_url=db_url, commit=False)
    ext2cid = {r[1]: r[0] for r in cust_rows}

    # 有效跟进（现持有人）
    add_ts = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d 10:00:00")
    for ext, userid, add_way in SEED_ACTIVE_FOLLOWS:
        ef = ext_full_map[ext]
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,"
            "wecom_userid,add_way,add_time,status,sync_time,creator,create_time,updater,"
            "update_time,deleted) VALUES (?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (ext2cid[ef], ef, uid2mid[userid], userid, add_way, add_ts, now, now, now))

    # 流失流水（解除事件，昨天发生）
    for ext, loser in SEED_LOSS_EVENTS:
        ef = ext_full_map[ext]
        _ex(
            "INSERT INTO wecom_follow_loss_event (customer_id,external_userid,member_id,"
            "wecom_userid,follow_state,add_way,add_time,loss_time,sync_task_id,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,NULL,1,?,?,NULL,'admin',?,'admin',?,0)",
            (ext2cid[ef], ef, uid2mid[loser], loser, add_ts, LOSS_TIME, now, now))


def _free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_server():
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update({"HOST": "127.0.0.1", "PORT": str(port), "PYTHONUNBUFFERED": "1"})
    if not env.get("DATABASE_URL", "").startswith("sqlite"):
        pass
    else:
        env.setdefault("DATABASE_URL", f"sqlite:///{(PROJECT_DIR / 'data' / 'qa_loss_hand.db').as_posix()}")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "loss_hand_server.log"
    import subprocess, time
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
                            stdout=log_file, stderr=subprocess.STDOUT)
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if httpx.get(f"{base}/healthz", timeout=2).status_code == 200:
                return proc, base, log_path
        except httpx.HTTPError:
            time.sleep(0.3)
    proc.terminate()
    raise AssertionError(f"服务 {base} 30s 内未就绪（见 {log_path}）")


def stop_server(proc):
    import subprocess as sp
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except sp.TimeoutExpired:
            proc.kill()


def call(method, path, base, token=None, **kw):
    headers = kw.pop("headers", {})
    if token:
        headers.setdefault("Authorization", f"Bearer {token}")
    return httpx.request(method, f"{base}{path}", timeout=kw.pop("timeout", 30),
                         headers=headers, **kw)


def fetch_loss_map(base, tok, extra=""):
    r = call("GET", f"{STAT_API}/loss-detail?page=1&page_size=100{extra}", base, token=tok)
    assert r.status_code == 200, r.text[:300]
    data = r.json()
    by_name = {}
    for it in data["items"]:
        by_name[it["customer_name"]] = it["loss_type"]
    return data, by_name


def main():
    from tests._qa_db_hook import reset_mysql_qa_if_needed
    mysql_mode = (os.environ.get("DATABASE_URL", "") or os.environ.get(
        "SCRM_TEST_DATABASE_URL", "")).startswith("mysql")
    if mysql_mode and not os.environ.get("DATABASE_URL"):
        os.environ["DATABASE_URL"] = os.environ["SCRM_TEST_DATABASE_URL"]
    if mysql_mode:
        print(f"[hook] QA MySQL 回归：{os.environ['DATABASE_URL'].split('@')[-1]}")
        reset_mysql_qa_if_needed()
    seed_org()

    proc, base, log_path = start_server()
    try:
        r = call("POST", f"{AUTH_BASE}/login", base,
                 json={"username": "admin", "password": ADMIN_PASSWORD})
        assert r.status_code == 200, f"admin 登录失败: {r.status_code} {r.text[:200]}"
        tok = r.json()["token"]

        data, by_name = fetch_loss_map(base, tok)

        # H7：总量与行数不受标注影响
        if data["total"] == 5 and len(by_name) == 5:
            record("PASS", "H7 流水总量=5，标注不改行数")
        else:
            record("FAIL", "H7 流水总量应为 5", f"total={data['total']} 行数={len(by_name)}")

        for case in ["H1", "H2", "H3", "H4", "H5"]:
            name = f"交接客户{case}"
            actual = by_name.get(name)
            expect = EXPECT[case]
            if actual == expect:
                record("PASS", f"{case} {name} → {actual}")
            else:
                record("FAIL", f"{case} 应标 {expect}", f"实际 {actual}")

        # H6：成员筛选下标注不漂移
        _, by_name_f = fetch_loss_map(base, tok, "&member_userid=zhangsan")
        ok = (by_name_f.get("交接客户H1") == "内部交接"
              and by_name_f.get("交接客户H2") == "删除/拉黑")
        record("PASS" if ok else "FAIL",
               "H6 member_userid=zhangsan 筛选下标注不漂移",
               "" if ok else f"实际 {by_name_f}")
    finally:
        stop_server(proc)

    fails = [r for r in results if r[0] == "FAIL"]
    REPORT_FILE.write_text(
        "\n".join(
            (f"[{s}] {n}" + (f" —— {m}" if m else "")) for s, n, m in results),
        encoding="utf-8")
    print(f"\n共 {len(results)} 项：PASS {len(results) - len(fails)} / FAIL {len(fails)}")
    if fails:
        sys.exit(1)


if __name__ == "__main__":
    main()
