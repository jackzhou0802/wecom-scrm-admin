# -*- coding: utf-8 -*-
"""W8 预警「新增客户」评估切本地口径专项回归（2026-12-04 feat/alert-new-contact-local）。

背景：W8 预警规则评估此前读官方 92132 new_contact_cnt（含继承/分配，官方不可剔除），
与全站新增口径（本地 follow 表 add_way∈1..16）不一致。本次评估改为本地口径，
流失（negative_feedback）仍走官方。

覆盖点：
  A1 store/day new_contact：命中值=本地主动新增（官方虚高值不得出现），HO 成员不计门店
  A2 member/day new_contact：命中值=本地，官方虚高被排除
  A3 member/day new_contact + scope 限定成员：域外成员不评估
  A4 store/n_days 窗口 new_contact：跨窗累加本地口径
  A5 member/day negative_feedback：流失评估仍为官方口径（不变）
  A6 同统计日重复评估：去重不新增记录

运行（QA MySQL）：
  SCRM_TEST_DATABASE_URL="mysql+pymysql://wecom_admin:<pwd>@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4" \
  SCRM_KEK="$(cat /tmp/msd_qa/.kek_test)" python tests/test_alert_new_caliber_qa.py
"""
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_alert_new_caliber_report.txt"

if not os.environ.get("SCRM_KEK") and KEK_FILE.exists():
    os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("SCRM_ADMIN_PASSWORD", "AlertCal_Admin_9x")
os.environ.setdefault("SCRM_SCOPE_CACHE_TTL_SECONDS", "0")
os.environ.setdefault("SCRM_WECOM_API_BASE", "http://127.0.0.1:9")  # 不出网

results = []
DAY1 = date.today() - timedelta(days=1)   # T-1 统计日（昨日）
TODAY = date.today()

SEED_DEPTS = [
    (1, "总部", None, 0, 0),
    (10, "成都宝悦", 1, 10, 1),
    (11, "成都宝创", 1, 11, 1),
]
SEED_MEMBERS = [
    ("zhangsan", "张三", [10], 1),
    ("lisi", "李四", [11], 1),
    ("wangwu", "王五", [1], 1),   # HO：无门店归属
]
# (external_userid, userid, add_way, add_time_days_ago)
# zhangsan：昨日主动 2（C1/C2）+ 昨日 202 继承 1（C3，排除）+ 今日主动 1（C4）
#           + 昨日 add_way=24 白名单外 1（C5，排除）
# lisi：昨日 201 内部共享 1（C6，排除）→ 本地新增 0
SEED_FOLLOWS = [
    ("C1", "zhangsan", 1, 1),
    ("C2", "zhangsan", 1, 1),
    ("C3", "zhangsan", 202, 1),
    ("C4", "zhangsan", 1, 0),
    ("C5", "zhangsan", 24, 1),
    ("C6", "lisi", 201, 1),
]
# 官方 92132（新增故意虚高，流失为真）：(days_ago, userid, store_wecom_id, new, neg)
SEED_STAT = [
    (1, "zhangsan", 10, 10, 2),
    (1, "lisi", 11, 5, 1),
    (1, "wangwu", None, 3, 0),
]

# 规则：(name, metric, dimension, threshold, compare, period, period_n, scope)
SEED_RULES = [
    ("R1门店新增日", "new_contact", "store", 2, ">=", "day", None, None),
    ("R2成员新增日", "new_contact", "member", 2, ">=", "day", None, None),
    ("R3成员新增日scope", "new_contact", "member", 1, ">=", "day", None, ["lisi"]),
    # n_days=2 且 stat_date=昨日 → 窗口 [前天, 昨日]，宝悦本地=2
    ("R4门店新增近2日", "new_contact", "store", 2, ">=", "n_days", 2, None),
    ("R5成员流失日", "negative_feedback", "member", 2, ">=", "day", None, None),
]


def record(status, name, msg=""):
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def seed():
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
    for wecom_id, _name, parent, _order, _is_store in SEED_DEPTS:
        _ex("UPDATE wecom_department SET parent_id=? WHERE wecom_dept_id=?",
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
            _ex("INSERT INTO wecom_member_dept (member_id,department_id) VALUES (?,?)",
                (uid2mid[userid], wid2local[d]))

    ext_rows = []
    for i, (ext, _userid, _add_way, _days_ago) in enumerate(SEED_FOLLOWS):
        ext_full = f"woAlc{i:04d}{ext}"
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
        ts = f"{TODAY - timedelta(days=days_ago)} 10:00:00"
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,"
            "wecom_userid,add_way,add_time,status,sync_time,creator,create_time,updater,"
            "update_time,deleted) VALUES (?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (ext2cid[ext_full], ext_full, uid2mid[userid], userid, add_way, ts,
             now, now, now))

    for days_ago, userid, store_wid, new_cnt, neg_cnt in SEED_STAT:
        _ex(
            "INSERT INTO wecom_stat_daily (stat_date,member_userid,store_dept_id,"
            "new_contact_cnt,negative_feedback_cnt,chat_cnt,message_cnt,reply_percentage,"
            "avg_reply_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,?,10,5,90.5,60,'admin',?,'admin',?,0)",
            (TODAY - timedelta(days=days_ago), userid,
             wid2local.get(store_wid) if store_wid else None,
             new_cnt, neg_cnt, now, now))

    for name, metric, dim, threshold, compare, period, period_n, scope in SEED_RULES:
        _ex(
            "INSERT INTO wecom_alert_rule (rule_name,metric,dimension,threshold,compare,"
            "stat_period,stat_period_n,scope,notify_targets,status,creator,create_time,"
            "updater,update_time,deleted) VALUES (?,?,?,?,?,?,?,?,?,1,'admin',?,'admin',?,0)",
            (name, metric, dim, threshold, compare, period, period_n,
             json.dumps(scope, ensure_ascii=False) if scope else None,
             json.dumps(["*"]), now, now))
    return wid2local


def main():
    from tests._qa_db_hook import qa_execute, reset_mysql_qa_if_needed
    mysql_mode = (os.environ.get("DATABASE_URL", "") or os.environ.get(
        "SCRM_TEST_DATABASE_URL", "")).startswith("mysql")
    if mysql_mode and not os.environ.get("DATABASE_URL"):
        os.environ["DATABASE_URL"] = os.environ["SCRM_TEST_DATABASE_URL"]
    if mysql_mode:
        print(f"[hook] QA MySQL 回归：{os.environ['DATABASE_URL'].split('@')[-1]}")
        reset_mysql_qa_if_needed()
    wid2local = seed()
    ST_BY, ST_BC = wid2local[10], wid2local[11]

    from app.db import SessionLocal
    from app.alerts import evaluate_alerts

    db = SessionLocal()
    try:
        created = evaluate_alerts(db, stat_date=DAY1)
        print(f"  [i] 评估 stat_date={DAY1} 新生成 {created} 条")

        rows = list(qa_execute(
            "SELECT r.rule_name, rec.dimension_key, rec.hit_value, rec.hit_date "
            "FROM wecom_alert_record rec JOIN wecom_alert_rule r "
            "ON r.id = rec.alert_rule_id ORDER BY r.id, rec.dimension_key",
            (), db_url=os.environ["DATABASE_URL"], commit=False))
        by_rule: dict = {}
        for rule_name, dim_key, hit_value, hit_date in rows:
            by_rule.setdefault(rule_name, {})[str(dim_key)] = int(hit_value)

        def check(name, cond, msg=""):
            record("PASS" if cond else "FAIL", name, "" if cond else msg)

        # A1 门店/日：宝悦本地=2 命中（官方 10 不得出现）；宝创本地 0 不命中；HO 不计门店
        r1 = by_rule.get("R1门店新增日", {})
        check("A1 store/day new_contact：宝悦 hit_value=2（本地），宝创/HO 不命中",
              r1 == {str(ST_BY): 2},
              f"实际 {r1}（期望仅 {{{ST_BY}: 2}}）")

        # A2 成员/日：zhangsan 本地=2（官方 10 被排除）；lisi/wangwu 本地 0 不命中
        r2 = by_rule.get("R2成员新增日", {})
        check("A2 member/day new_contact：zhangsan hit_value=2（本地）",
              r2 == {"zhangsan": 2}, f"实际 {r2}")

        # A3 scope 限定 lisi（本地 0）→ 无记录
        r3 = by_rule.get("R3成员新增日scope", {})
        check("A3 member/day + scope=[lisi]：本地 0 → 无记录", r3 == {}, f"实际 {r3}")

        # A4 门店/近 2 日窗口（stat_date=昨日 → [前天, 昨日]）：宝悦本地=2
        r4 = by_rule.get("R4门店新增近2日", {})
        check("A4 store/n_days=2 new_contact：窗口[前天,昨日] 宝悦 hit_value=2（本地）",
              r4 == {str(ST_BY): 2}, f"实际 {r4}")

        # A5 直调 helper：跨窗 [昨日, 今日] 本地累加=3（含今日主动 C4）；成员维度同理
        from app.alerts import _new_contact_groups_local
        g_store = dict(_new_contact_groups_local(db, "store", DAY1, TODAY, None))
        g_member = dict(_new_contact_groups_local(db, "member", DAY1, TODAY, None))
        check("A5 helper 跨窗[昨日,今日]：store 宝悦=3 / member zhangsan=3（本地累加）",
              g_store == {str(ST_BY): 3} and g_member == {"zhangsan": 3},
              f"store={g_store} member={g_member}")

        # A6 流失仍官方：zhangsan negative=2 命中
        r5 = by_rule.get("R5成员流失日", {})
        check("A6 member/day negative_feedback：zhangsan hit_value=2（官方口径不变）",
              r5 == {"zhangsan": 2}, f"实际 {r5}")

        # A7 同统计日重复评估：去重，不新增
        created2 = evaluate_alerts(db, stat_date=DAY1)
        cnt_after = list(qa_execute(
            "SELECT COUNT(*) FROM wecom_alert_record", (),
            db_url=os.environ["DATABASE_URL"], commit=False))[0][0]
        check("A7 同统计日重复评估：created=0 且记录数不变",
              created2 == 0 and int(cnt_after) == len(rows),
              f"created2={created2} 记录数 {cnt_after} vs {len(rows)}")
    finally:
        db.close()

    ok = sum(1 for s, _, _ in results if s == "PASS")
    fail = sum(1 for s, _, _ in results if s == "FAIL")
    print(f"\n=== 结果: PASS {ok} / FAIL {fail} ===")
    REPORT_FILE.write_text(
        "\n".join(f"[{s}] {n} {m}" for s, n, m in results), encoding="utf-8")
    if fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
