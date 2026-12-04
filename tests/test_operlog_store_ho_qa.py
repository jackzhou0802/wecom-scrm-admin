# -*- coding: utf-8 -*-
"""操作日志/预警 日/月/门店筛选 + HO 归属 专项回归（2026-12-04 feat/operlog-alert-filters）。

覆盖点：
  A1  /store-options 首项 HO（dept_id=0）
  A2  /overview 无门店筛选（基线口径不变）
  A3  /overview store_dept_id={ST_BY}（宝悦）：聚合+预警数收敛、R3 哨兵排除
  A4  /overview store_dept_id=0（HO）：未匹配门店成员（wangwu）收敛
  A5  /trend 门店筛选：all_cnt/risk_cnt 收敛
  A6  /types HO 筛选：仅 type=2
  A7  /alerts 门店筛选：store_name 回显真实门店
  A8  /alerts HO 筛选：store_name=HO
  A9  /alerts 域外门店 id：恒空响应
  A10 /detail HO 筛选：store_name=HO
  A11 /detail 门店筛选：store_name=成都宝悦
  A12 /detail 无筛选：混合回显（门店名/HO）
  A13 /alerts month + store 组合筛选
  A14 /detail oper_type + HO 组合

运行（QA MySQL）：
  SCRM_TEST_DATABASE_URL="mysql+pymysql://wecom_admin:<pwd>@172.29.107.83:3306/wecom_admin_qa_roleperm?charset=utf8mb4" \
  python tests/test_operlog_store_ho_qa.py
（未注入 SCRM_TEST_DATABASE_URL 时自动退回 sqlite 临时库，便于本地快速自测）
"""
import os
import sys
from datetime import date, timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_operlog_store_ho_report.txt"

if not os.environ.get("SCRM_KEK") and KEK_FILE.exists():
    os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("SCRM_ADMIN_PASSWORD", "OperLogHO_Admin_9x")
os.environ.setdefault("SCRM_SCOPE_CACHE_TTL_SECONDS", "0")
os.environ.setdefault("SCRM_WECOM_API_BASE", "http://127.0.0.1:9")  # 不出网：任何意外出站调用即失败

import httpx  # noqa: E402

results = []
AUTH_BASE = "/api/v1/auth"
OPERLOG_API = "/api/v1/wecom/oper-log"
ADMIN_PASSWORD = os.environ["SCRM_ADMIN_PASSWORD"]

DAY1 = date.today() - timedelta(days=1)   # T-1 统计日

# 部门（本地 id=企微 id；总部非门店；两门店 + 宝悦销售组子部门）
SEED_DEPTS = [
    (1, "总部", None, 0, 0),
    (10, "成都宝悦", 1, 10, 1),
    (20, "宝悦销售组", 10, 10, 0),
    (11, "成都宝创", 1, 11, 1),
]
# (userid, name, dept_local_ids, status) —— wangwu 只挂总部 → HO 归属靶子
SEED_MEMBERS = [
    ("zhangsan", "张三", [10, 20], 1),
    ("lisi", "李四", [11], 1),
    ("wangwu", "王五", [1], 1),
]
SEED_SNAPSHOTS = [
    ("zhangsan", "张三", "成都宝悦、宝悦销售组"),
    ("lisi", "李四", "成都宝创"),
    ("wangwu", "王五", "总部"),
]
# 日汇总：(userid, oper_type, cnt)（全部落在 DAY1）
SEED_DAILY = [
    ("zhangsan", 1, 3), ("zhangsan", 2, 1),
    ("lisi", 1, 8),
    ("wangwu", 2, 5),
]
# 预警：R2 门店成员 / R2 HO 成员 / R3 全公司哨兵
SEED_ALERTS = [
    (DAY1, "R2", "zhangsan", "high"),
    (DAY1, "R2", "wangwu", "high"),
    (DAY1, "R3", "__company__", "mid"),
]
SEED_DETAILS = [
    ("zhangsan", 1, '{"op_type":1}'),
    ("lisi", 1, '{"op_type":1}'),
    ("wangwu", 2, '{"op_type":2}'),
]


def record(status, name, msg=""):
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def seed_org():
    from tests._qa_db_hook import qa_execute
    db_url = os.environ["DATABASE_URL"]
    now = "2026-12-04 09:00:00"

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=db_url)

    for wecom_id, name, parent, order, is_store in SEED_DEPTS:
        _ex(
            "INSERT INTO wecom_department (wecom_dept_id,name,wecom_parent_id,"
            "order_no,is_store,store_name,status,sync_time,creator,create_time,updater,"
            "update_time,deleted) VALUES (?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (wecom_id, name, wecom_id, order, is_store, name, now, now, now))
    # id 为自增本地 id：回填 parent_id 与成员归属必须用真实本地 id（防断链）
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
    # 成员-部门多对多关系（门店归属 _member_store_depts 从本表上溯 is_store=1）
    id_rows = qa_execute(
        "SELECT id, wecom_userid FROM wecom_member", (), db_url=db_url, commit=False)
    uid2mid = {r[1]: r[0] for r in id_rows}
    for userid, _name, dept_list, _status in SEED_MEMBERS:
        for d in dept_list:
            _ex(
                "INSERT INTO wecom_member_dept (member_id,department_id) VALUES (?,?)",
                (uid2mid[userid], wid2local[d]))
    for userid, name, dept_names in SEED_SNAPSHOTS:
        _ex(
            "INSERT INTO wecom_member_oper_log_member (userid,name,dept_names,sync_date,"
            "creator,updater,deleted) VALUES (?,?,?,?, 'admin','admin',0)",
            (userid, name, dept_names, DAY1))
    for userid, oper_type, cnt in SEED_DAILY:
        _ex(
            "INSERT INTO wecom_member_oper_log_daily (oper_date,userid,oper_type,cnt,"
            "creator,updater,deleted) VALUES (?,?,?,?,'admin','admin',0)",
            (DAY1, userid, oper_type, cnt))
    for oper_date, rule_code, userid, level in SEED_ALERTS:
        _ex(
            "INSERT INTO wecom_oper_log_alert (oper_date,rule_code,userid,level,detail,"
            "status,creator,updater,deleted) VALUES (?,?,?,?,?,'pending','admin','admin',0)",
            (oper_date, rule_code, userid, level, '{"items":[]}' if rule_code == "R2"
             else '{"oper_type":1,"total":99,"threshold":50}'))
    import hashlib
    for i, (userid, oper_type, payload) in enumerate(SEED_DETAILS):
        ts = f"{DAY1} 10:{i:02d}:00"
        h = hashlib.md5(f"{userid}|{ts}|{oper_type}|{payload}".encode()).hexdigest()
        _ex(
            "INSERT INTO wecom_member_oper_log (oper_time,oper_date,userid,oper_type,"
            "detail_hash,payload,creator,updater,deleted) VALUES (?,?,?,?,?,?,'admin','admin',0)",
            (ts, DAY1, userid, oper_type, h, payload))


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
    env.update({
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    })
    if not env.get("DATABASE_URL", "").startswith("sqlite"):
        pass  # QA MySQL：钩子已注入 DATABASE_URL，直接继承
    else:
        env.setdefault("DATABASE_URL", f"sqlite:///{(PROJECT_DIR / 'data' / 'qa_operlog_ho.db').as_posix()}")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "operlog_ho_server.log"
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

        ys = DAY1.isoformat()
        # 门店筛选参数是**本地部门 id**（前端从 /store-options 取值）——动态解析
        from tests._qa_db_hook import qa_execute
        _rows = qa_execute(
            "SELECT wecom_dept_id, id FROM wecom_department", (),
            db_url=os.environ["DATABASE_URL"], commit=False)
        local = {wid: lid for wid, lid in _rows}
        ST_BY = local[10]      # 成都宝悦
        ST_BC = local[11]      # 成都宝创

        # A1 store-options 首项 HO
        r = call("GET", f"{OPERLOG_API}/store-options", base, token=tok)
        assert r.status_code == 200, r.text[:200]
        items = r.json()["items"]
        assert items[0]["dept_id"] == 0 and items[0]["name"] == "HO", items[:2]
        names = [i["name"] for i in items]
        assert "成都宝悦" in names and "成都宝创" in names, names
        record("PASS", "A1 store-options 首项 HO + 门店齐全", str(names))

        # A2 overview 无门店（基线）
        r = call("GET", f"{OPERLOG_API}/overview?start={ys}&end={ys}", base, token=tok)
        assert r.status_code == 200, r.text[:200]
        o = r.json()
        assert o["total_cnt"] == 17 and o["member_cnt"] == 3, o
        assert o["alert_cnt"] == 3 and o["high_cnt"] == 2, o
        record("PASS", "A2 overview 基线（total=17 members=3 alerts=3 high=2）")

        # A3 overview 门店=宝悦(10)
        r = call("GET", f"{OPERLOG_API}/overview?start={ys}&end={ys}&store_dept_id={ST_BY}",
                 base, token=tok)
        o = r.json()
        assert o["total_cnt"] == 4 and o["member_cnt"] == 1, o
        assert o["alert_cnt"] == 1 and o["high_cnt"] == 1, o  # R3 哨兵排除
        record("PASS", "A3 overview store=10（total=4 alerts=1，R3 排除）")

        # A4 overview HO=0
        r = call("GET", f"{OPERLOG_API}/overview?start={ys}&end={ys}&store_dept_id=0",
                 base, token=tok)
        o = r.json()
        assert o["total_cnt"] == 5 and o["member_cnt"] == 1, o
        assert o["alert_cnt"] == 1 and o["high_cnt"] == 1, o
        record("PASS", "A4 overview HO=0（total=5 alerts=1）")

        # A5 trend 门店=10
        r = call("GET", f"{OPERLOG_API}/trend?start={ys}&end={ys}&store_dept_id={ST_BY}",
                 base, token=tok)
        t = r.json()
        assert t["items"][-1]["all_cnt"] == 4 and t["items"][-1]["risk_cnt"] == 1, t["items"][-1]
        record("PASS", "A5 trend store=10（all_cnt=4 risk_cnt=1）")

        # A6 types HO
        r = call("GET", f"{OPERLOG_API}/types?start={ys}&end={ys}&store_dept_id=0",
                 base, token=tok)
        tp = r.json()
        assert len(tp["items"]) == 1 and tp["items"][0]["oper_type"] == 2 \
            and tp["items"][0]["cnt"] == 5, tp["items"]
        record("PASS", "A6 types HO（仅 type=2 cnt=5）")

        # A7 alerts 门店=10
        r = call("GET", f"{OPERLOG_API}/alerts?start={ys}&end={ys}&store_dept_id={ST_BY}",
                 base, token=tok)
        a = r.json()
        assert a["total"] == 1 and a["items"][0]["userid"] == "zhangsan", a
        assert a["items"][0]["store_name"] == "成都宝悦", a["items"][0]
        record("PASS", "A7 alerts store=10（zhangsan，store_name=成都宝悦）")

        # A8 alerts HO=0
        r = call("GET", f"{OPERLOG_API}/alerts?start={ys}&end={ys}&store_dept_id=0",
                 base, token=tok)
        a = r.json()
        assert a["total"] == 1 and a["items"][0]["userid"] == "wangwu", a
        assert a["items"][0]["store_name"] == "HO", a["items"][0]
        record("PASS", "A8 alerts HO=0（wangwu，store_name=HO）")

        # A9 alerts 域外门店 → 恒空
        r = call("GET", f"{OPERLOG_API}/alerts?start={ys}&end={ys}&store_dept_id=99999",
                 base, token=tok)
        a = r.json()
        assert a["total"] == 0 and a["items"] == [], a
        record("PASS", "A9 alerts 域外门店 id=999 恒空")

        # A10 detail HO
        r = call("GET", f"{OPERLOG_API}/detail?start={ys}&end={ys}&store_dept_id=0",
                 base, token=tok)
        d = r.json()
        assert d["total"] == 1 and d["items"][0]["userid"] == "wangwu", d
        assert d["items"][0]["store_name"] == "HO", d["items"][0]
        record("PASS", "A10 detail HO（wangwu，store_name=HO）")

        # A11 detail 门店=10
        r = call("GET", f"{OPERLOG_API}/detail?start={ys}&end={ys}&store_dept_id={ST_BY}",
                 base, token=tok)
        d = r.json()
        assert d["total"] == 1 and d["items"][0]["store_name"] == "成都宝悦", d["items"]
        record("PASS", "A11 detail store=10（store_name=成都宝悦）")

        # A12 detail 无筛选混合回显
        r = call("GET", f"{OPERLOG_API}/detail?start={ys}&end={ys}", base, token=tok)
        d = r.json()
        smap = {i["userid"]: i["store_name"] for i in d["items"]}
        assert d["total"] == 3, d
        assert smap["zhangsan"] == "成都宝悦" and smap["lisi"] == "成都宝创" \
            and smap["wangwu"] == "HO", smap
        record("PASS", "A12 detail 无筛选混合回显（宝悦/宝创/HO）")

        # A13 alerts month + store 组合
        mm = ys[:7]
        r = call("GET", f"{OPERLOG_API}/alerts?month={mm}&store_dept_id={ST_BY}", base, token=tok)
        a = r.json()
        assert a["total"] == 1 and a["items"][0]["userid"] == "zhangsan", a
        record("PASS", "A13 alerts month+store 组合（1 条 zhangsan）")

        # A14 detail oper_type + HO 组合
        r = call("GET", f"{OPERLOG_API}/detail?start={ys}&end={ys}&store_dept_id=0&oper_type=2",
                 base, token=tok)
        d = r.json()
        assert d["total"] == 1 and d["items"][0]["userid"] == "wangwu", d
        record("PASS", "A14 detail oper_type=2 + HO 组合（1 条）")

        failed = [x for x in results if x[0] == "FAIL"]
        ok = [x for x in results if x[0] == "PASS"]
        print(f"\n=== 结果：PASS {len(ok)} / FAIL {len(failed)} ===")
        REPORT_FILE.write_text(
            "\n".join(f"[{s}] {n} —— {m}" for s, n, m in results) or "(no cases)",
            encoding="utf-8")
        return 1 if failed else 0
    finally:
        stop_server(proc)


if __name__ == "__main__":
    sys.exit(main())
