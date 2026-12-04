# -*- coding: utf-8 -*-
"""「新增客户」口径修正专项回归（2026-12-04 feat/new-contact-local-caliber）。

背景：企微 92132 new_contact_cnt 把离职/在职继承与管理员分配（add_way=201/202）
也计入「新增」且官方无法剔除。本次把所有「新增」展示口径切到本地 follow 表
（add_time + add_way∈1..16 主动添加白名单），流失保持官方 negative_feedback_cnt。

覆盖点：
  B1 /overview：昨日新增=本地主动新增（排除 202/201/24），流失仍读官方
  B2 /overview：今日新增=本地实时主动新增
  B3 /trend：逐日 new 走本地口径、negative 走官方
  B4 /member-rank order_by=new_contact：本地口径排序（官方虚高 10 被排除）
  B5 /member-rank order_by=negative_feedback：流失口径不变（官方）
  B6 /member-rank 门店下钻：新增收敛到该店成员
  B7 /store-loss：yesterday_new=本地、yesterday_loss=官方
  B8 /store-bench：new_contact_cnt=本地（含今日跨窗）、loss_cnt=官方
  B9 /store-daily 区间模式：逐日趋势点 new 走本地
  B10 /store-daily 单日模式：new_contact=本地、negative_feedback=官方

运行（QA MySQL）：
  SCRM_TEST_DATABASE_URL="mysql+pymysql://wecom_admin:<pwd>@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4" \
  SCRM_KEK="$(cat /tmp/msd_qa/.kek_test)" python tests/test_stats_new_caliber_qa.py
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
REPORT_FILE = PROJECT_DIR / "tests" / "qa_stats_new_caliber_report.txt"

if not os.environ.get("SCRM_KEK") and KEK_FILE.exists():
    os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("SCRM_ADMIN_PASSWORD", "StatsCal_Admin_9x")
os.environ.setdefault("SCRM_SCOPE_CACHE_TTL_SECONDS", "0")
os.environ.setdefault("SCRM_WECOM_API_BASE", "http://127.0.0.1:9")  # 不出网

import httpx  # noqa: E402

results = []
AUTH_BASE = "/api/v1/auth"
STAT_API = "/api/v1/wecom/stats"
ADMIN_PASSWORD = os.environ["SCRM_ADMIN_PASSWORD"]

DAY1 = date.today() - timedelta(days=1)   # T-1 统计日（昨日）

# 部门（本地 id=企微 id；总部非门店）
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

# 跟进关系：(external_userid, userid, add_way, add_time_days_ago)
# zhangsan：昨日主动 2 条（C1/C2）+ 昨日继承 202 1 条（C3，排除）+ 今日主动 1 条（C4）
#           + 昨日 add_way=24 非枚举扩展 1 条（C5，白名单外排除）
# lisi：昨日 201 内部共享 1 条（C6，排除）→ lisi 本地新增 0
SEED_FOLLOWS = [
    ("C1", "zhangsan", 1, 1),
    ("C2", "zhangsan", 1, 1),
    ("C3", "zhangsan", 202, 1),
    ("C4", "zhangsan", 1, 0),
    ("C5", "zhangsan", 24, 1),
    ("C6", "lisi", 201, 1),
]

# 官方 92132 落库（故意虚高：混入继承/分配）：(stat_date_ago, userid, store_wecom_id,
#   new_contact_cnt, negative_feedback_cnt, chat_cnt, message_cnt)
SEED_STAT = [
    (1, "zhangsan", 10, 10, 2, 100, 50),   # 官方 new=10（含 202/24），真实主动=2
    (1, "lisi", 11, 5, 1, 10, 5),          # 官方 new=5（含 201），真实主动=0
    (1, "wangwu", None, 3, 0, 8, 4),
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

    # 客户主表 + 跟进关系（add_way/add_time 是本次口径的判定依据）
    ext_rows = []
    for i, (ext, userid, add_way, days_ago) in enumerate(SEED_FOLLOWS):
        ext_full = f"woCal{i:04d}{ext}"
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,?,'admin',?,'admin',?,0)",
            (ext_full, f"客户{ext}", now, now, now))
        ext_rows.append(ext_full)
    cust_rows = qa_execute(
        "SELECT id, external_userid FROM wecom_customer", (), db_url=db_url, commit=False)
    ext2cid = {r[1]: r[0] for r in cust_rows}
    for (ext, userid, add_way, days_ago), ext_full in zip(SEED_FOLLOWS, ext_rows):
        ts = f"{date.today() - timedelta(days=days_ago)} 10:00:00"
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,"
            "wecom_userid,add_way,add_time,status,sync_time,creator,create_time,updater,"
            "update_time,deleted) VALUES (?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (ext2cid[ext_full], ext_full, uid2mid[userid], userid, add_way, ts, now, now, now))

    # 官方 92132 落库（new_contact_cnt 故意虚高，验证展示层不再读它）
    for days_ago, userid, store_wid, new_cnt, neg_cnt, chat, msg in SEED_STAT:
        _ex(
            "INSERT INTO wecom_stat_daily (stat_date,member_userid,store_dept_id,"
            "new_contact_cnt,negative_feedback_cnt,chat_cnt,message_cnt,reply_percentage,"
            "avg_reply_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,?,?,?,90.5,60,'admin',?,'admin',?,0)",
            (date.today() - timedelta(days=days_ago), userid,
             wid2local.get(store_wid) if store_wid else None,
             new_cnt, neg_cnt, chat, msg, now, now))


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
        env.setdefault("DATABASE_URL", f"sqlite:///{(PROJECT_DIR / 'data' / 'qa_stats_cal.db').as_posix()}")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "stats_cal_server.log"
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

        from tests._qa_db_hook import qa_execute
        _rows = qa_execute(
            "SELECT wecom_dept_id, id FROM wecom_department", (),
            db_url=os.environ["DATABASE_URL"], commit=False)
        local = {wid: lid for wid, lid in _rows}
        ST_BY = local[10]
        ST_BC = local[11]
        ys = DAY1.isoformat()
        td = date.today().isoformat()

        # B1 /overview 昨日新增=本地主动（2），官方虚高（10+5+3=18）不得出现；流失仍官方=3
        r = call("GET", f"{STAT_API}/overview", base, token=tok)
        assert r.status_code == 200, r.text[:300]
        o = r.json()
        assert o["yesterday_new"] == 2, f"昨日新增应为 2（本地主动），实际 {o['yesterday_new']}"
        assert o["yesterday_loss"] == 3, f"昨日流失应保持官方口径 3，实际 {o['yesterday_loss']}"
        record("PASS", "B1 overview 昨日新增=2（本地），昨日流失=3（官方不变）")

        # B2 今日新增=本地实时主动（zhangsan C4 add_way=1）
        assert o["today_new_local"] == 1, f"今日新增应为 1，实际 {o['today_new_local']}"
        assert o["today_new"] == 1, f"today_new 应与本地一致=1，实际 {o['today_new']}"
        record("PASS", "B2 overview 今日新增=1（本地实时主动）")

        # B3 /trend：昨日点 new=2 negative=3；今日点 new=1 negative=0
        r = call("GET", f"{STAT_API}/trend?days=7", base, token=tok)
        t = r.json()
        pmap = {p["stat_date"]: p for p in t["points"]}
        assert pmap[ys]["new_contact_cnt"] == 2, pmap[ys]
        assert pmap[ys]["negative_feedback_cnt"] == 3, pmap[ys]
        assert pmap[td]["new_contact_cnt"] == 1, pmap[td]
        assert pmap[td]["negative_feedback_cnt"] == 0, pmap[td]
        record("PASS", "B3 trend 昨日(new=2,neg=3) 今日(new=1,neg=0) 口径正确")

        # B4 member-rank 按新增排序：zhangsan=3（C1/C2/C4），lisi=0，官方虚高被排除
        r = call("GET", f"{STAT_API}/member-rank?order_by=new_contact&order_dir=desc",
                 base, token=tok)
        mr = r.json()
        assert mr["items"][0]["member_userid"] == "zhangsan", mr["items"][:2]
        assert mr["items"][0]["new_contact_cnt"] == 3, mr["items"][0]
        amap = {i["member_userid"]: i["new_contact_cnt"] for i in mr["items"]}
        assert amap.get("lisi") == 0, amap
        assert amap.get("wangwu") == 0, amap
        record("PASS", f"B4 member-rank new_contact：zhangsan=3 lisi=0 wangwu=0（total={mr['total']}）")

        # B5 member-rank 按流失排序：官方口径不变（zhangsan=2 最高）
        r = call("GET", f"{STAT_API}/member-rank?order_by=negative_feedback&order_dir=desc",
                 base, token=tok)
        mr2 = r.json()
        assert mr2["items"][0]["member_userid"] == "zhangsan", mr2["items"][:2]
        assert mr2["items"][0]["negative_feedback_cnt"] == 2, mr2["items"][0]
        record("PASS", "B5 member-rank negative_feedback：流失官方口径不变（zhangsan=2）")

        # B6 member-rank 门店下钻：宝悦仅 zhangsan，new=3
        r = call("GET",
                 f"{STAT_API}/member-rank?order_by=new_contact&order_dir=desc&store_dept_id={ST_BY}",
                 base, token=tok)
        mr3 = r.json()
        assert mr3["total"] == 1 and mr3["items"][0]["member_userid"] == "zhangsan", mr3
        assert mr3["items"][0]["new_contact_cnt"] == 3, mr3["items"][0]
        record("PASS", "B6 member-rank store=宝悦：仅 zhangsan new=3")

        # B7 /store-loss：宝悦 yesterday_new=2（本地）、yesterday_loss=2（官方）
        r = call("GET", f"{STAT_API}/store-loss", base, token=tok)
        sl = r.json()
        imap = {i["store_dept_id"]: i for i in sl["items"]}
        by = imap[ST_BY]
        assert by["yesterday_new"] == 2, by
        assert by["yesterday_loss"] == 2, by
        assert by["today_new"] == 1, by          # 本地实时
        assert by["total_loss"] == 2, by          # 官方全期
        bc = imap[ST_BC]
        assert bc["yesterday_new"] == 0, bc       # lisi 只有 201 → 0
        assert bc["yesterday_loss"] == 1, bc      # 官方不变
        record("PASS", "B7 store-loss 宝悦(new=2/loss=2) 宝创(new=0/loss=1) 口径正确")

        # B8 /store-bench：显式窗口 [昨日, 今日]（跨窗含今日主动）
        r = call("GET",
                 f"{STAT_API}/store-bench?start_date={ys}&end_date={td}&order_by=new_contact&order_dir=desc",
                 base, token=tok)
        sb = r.json()
        bmap = {i["store_dept_id"]: i for i in sb["items"]}
        assert bmap[ST_BY]["new_contact_cnt"] == 3, bmap[ST_BY]
        assert bmap[ST_BY]["loss_cnt"] == 2, bmap[ST_BY]
        assert bmap[ST_BC]["new_contact_cnt"] == 0, bmap[ST_BC]
        record("PASS", "B8 store-bench 宝悦 new=3 loss=2 宝创 new=0")

        # B9 /store-daily 区间模式（start+end 同时给定触发）：趋势点昨日 new=2、今日 new=1
        r = call("GET", f"{STAT_API}/store-daily?start_date={ys}&end_date={td}",
                 base, token=tok)
        sd = r.json()
        items = sd["items"] if isinstance(sd, dict) else sd
        dmap = {i["store_dept_id"]: i for i in items}
        assert dmap[ST_BY]["new_contact"] == 3, dmap[ST_BY]
        assert dmap[ST_BY]["negative_feedback"] == 2, dmap[ST_BY]
        pt_by = {p["stat_date"]: p for p in dmap[ST_BY]["trend"]}
        assert pt_by[ys]["new_contact"] == 2, pt_by[ys]
        assert pt_by[td]["new_contact"] == 1, pt_by[td]
        assert pt_by[ys]["negative_feedback"] == 2, pt_by[ys]
        record("PASS", "B9 store-daily 区间：区间 new=3 neg=2；趋势点 昨2/今1")

        # B10 /store-daily 单日模式：昨日 new_contact=2（本地）、negative=2（官方）
        r = call("GET", f"{STAT_API}/store-daily?stat_date={ys}", base, token=tok)
        sd2 = r.json()
        items2 = sd2["items"] if isinstance(sd2, dict) else sd2
        dmap2 = {i["store_dept_id"]: i for i in items2}
        assert dmap2[ST_BY]["new_contact"] == 2, dmap2[ST_BY]
        assert dmap2[ST_BY]["negative_feedback"] == 2, dmap2[ST_BY]
        assert dmap2[ST_BC]["new_contact"] == 0, dmap2[ST_BC]
        record("PASS", "B10 store-daily 单日：宝悦 new=2 neg=2 宝创 new=0")

    finally:
        stop_server(proc)

    ok = sum(1 for s, _, _ in results if s == "PASS")
    fail = sum(1 for s, _, _ in results if s == "FAIL")
    print(f"\n=== 结果: PASS {ok} / FAIL {fail} ===")
    REPORT_FILE.write_text(
        "\n".join(f"[{s}] {n} {m}" for s, n, m in results), encoding="utf-8")
    if fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
