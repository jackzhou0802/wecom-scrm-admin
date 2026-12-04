# -*- coding: utf-8 -*-
"""统一预警看板 · 操作域 4 条规则 + 交接剔除专项回归（2026-12-04 feat/alert-board-v2）。

契约：docs/ALERT_BOARD_CONTRACT.md 第一节/第二节

覆盖点：
  B1 R_DEL_MEMBER 单员工真实删除 >10 命中（high）
  B2 R_DEL_MEMBER 交接导致的大批量删除不命中（剔除交接）
  B3 R_DEL_MEMBER 边界：real_cnt=10 不命中，=11 命中（>10 语义）
  B4 R_DEL_COMPANY 全司真实删除 >50 命中（high）
  B5 R_NEW_DEVICE 单员工新设备登录 >3 命中（low）
  B6 R_DEVICE_LOCK 全司锁定设备涉及员工 >10 人命中（low）；按去重成员数而非次数
  B7 添加客户 type=1 不产生任何预警（旧 R2 缺陷回归）
  B8 原 R3 全公司总量规则已取消（不产生 R3 记录）
  B9 detail 阈值字段正确（不再出现 max() 混阈值的 3）
  B10 detail.items 只含本规则对应 oper_type，且带中文名（不出现「类型 N」）
  B11 同日重复评估去重
  B12 detail 含 oplog_cnt / transfer_cnt / real_cnt 三字段

运行（QA MySQL）：
  SCRM_TEST_DATABASE_URL="mysql+pymysql://wecom_admin:<pwd>@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4" \
  SCRM_KEK="$(cat /tmp/msd_qa/.kek_test)" python tests/test_alert_board_oper_rules_qa.py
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
REPORT_FILE = PROJECT_DIR / "tests" / "qa_alert_board_oper_rules_report.txt"

if not os.environ.get("SCRM_KEK") and KEK_FILE.exists():
    os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("SCRM_ADMIN_PASSWORD", "AlertBoard_Admin_9x")
os.environ.setdefault("SCRM_SCOPE_CACHE_TTL_SECONDS", "0")
os.environ.setdefault("SCRM_WECOM_API_BASE", "http://127.0.0.1:9")  # 不出网

# 契约阈值（与 docs/ALERT_BOARD_CONTRACT.md 一致）
T_DEL_MEMBER = 10
T_DEL_COMPANY = 50
T_NEW_DEVICE = 3
T_DEVICE_LOCK = 10

results = []
DAY1 = date.today() - timedelta(days=1)      # T-1：loss_event 有数据 → 精确路径
DAY_OLD = date.today() - timedelta(days=200)  # 历史日：loss_event 无数据 → 兜底路径
TODAY = date.today()
NOW = "2026-12-04 09:00:00"

SEED_DEPTS = [
    (1, "总部", None, 0, 0),
    (10, "成都宝悦", 1, 10, 1),
    (11, "成都宝创", 1, 11, 1),
]
SEED_MEMBERS = [
    ("del_real", "真删员工", [10], 1),       # 精确路径：oplog 14 / loss 14 / 交接 0 → real 14 命中
    ("del_handover", "交接员工", [10], 1),   # 精确路径：oplog 60 / loss 60 / 全交接 → real 0 不命中
    ("del_edge", "边界员工", [11], 1),       # 精确路径：real=10 → 不命中（>10 语义）
    ("del_edge2", "边界员工二", [11], 1),    # 精确路径：real=11 → 命中
    ("del_old", "历史交接员工", [10], 1),    # 兜底路径：oplog 4003 / 无 loss_event / 全司202接手4000
    ("dev_user", "登录员工", [10], 1),       # 新设备登录 5 → 命中
    ("dev_edge", "登录边界", [11], 1),       # 新设备登录 3 → 不命中
    ("add_user", "添加员工", [10], 1),       # 添加客户 99 → 不预警
]
# 12 个成员用于锁定设备（>10 人去重）
LOCK_USERS = [f"lock{i:02d}" for i in range(1, 12)]   # 11 人 → 命中
LOCK_EXTRA = "lock_extra"                              # 同一人多次 → 不增加人数

for i, u in enumerate(LOCK_USERS + [LOCK_EXTRA]):
    SEED_MEMBERS.append((u, f"锁定员工{i:02d}", [11], 1))


def record(status, name, msg=""):
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def seed():
    from tests._qa_db_hook import qa_execute
    db_url = os.environ["DATABASE_URL"]

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=db_url)

    # 部门
    for wecom_id, name, parent, order, is_store in SEED_DEPTS:
        _ex(
            "INSERT INTO wecom_department (wecom_dept_id,name,wecom_parent_id,"
            "order_no,is_store,store_name,status,sync_time,creator,create_time,"
            "updater,update_time,deleted) VALUES (?,?,?,?,?,?,1,?,'admin',?,'admin',?,0)",
            (wecom_id, name, wecom_id, order, is_store, name, NOW, NOW, NOW))
    dept_rows = list(qa_execute(
        "SELECT id, wecom_dept_id FROM wecom_department", (), db_url=db_url, commit=False))
    wid2local = {r[1]: r[0] for r in dept_rows}
    for wecom_id, _n, parent, _o, _s in SEED_DEPTS:
        _ex("UPDATE wecom_department SET parent_id=? WHERE wecom_dept_id=?",
            (wid2local[parent] if parent is not None else None, wecom_id))

    # 成员
    for userid, name, dept_list, status in SEED_MEMBERS:
        _ex(
            "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,"
            "is_leader,status,sync_time,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,NULL,?,NULL,0,?,?,'admin',?,'admin',?,0)",
            (userid, name, wid2local[dept_list[0]], status, NOW, NOW, NOW))
    id_rows = list(qa_execute(
        "SELECT id, wecom_userid FROM wecom_member", (), db_url=db_url, commit=False))
    uid2mid = {r[1]: r[0] for r in id_rows}
    for userid, _n, dept_list, _s in SEED_MEMBERS:
        for d in dept_list:
            _ex("INSERT INTO wecom_member_dept (member_id,department_id) VALUES (?,?)",
                (uid2mid[userid], wid2local[d]))

    # ---- 操作日志日汇总 ----
    # DAY1（精确路径，loss_event 有数据）：(userid, oper_type, cnt)
    oper_rows = [
        ("del_real", 2, 14),          # loss 14 全真实 → real=14 命中
        ("del_handover", 2, 60),      # loss 60 全交接 → real=0 不命中
        ("del_edge", 2, 10),          # real=10 → 不命中
        ("del_edge2", 2, 11),         # real=11 → 命中
        ("dev_user", 4, 5),           # 新设备登录 5 → 命中
        ("dev_edge", 4, 3),           # 新设备登录 3 → 不命中
        ("add_user", 1, 99),          # 添加客户 → 不预警
    ]
    for u in LOCK_USERS:
        oper_rows.append((u, 21, 2))          # 11 人各 2 次
    oper_rows.append((LOCK_EXTRA, 21, 50))    # 1 人 50 次（不增加去重人数）

    for userid, otype, cnt in oper_rows:
        _ex(
            "INSERT INTO wecom_member_oper_log_daily (oper_date,userid,oper_type,cnt,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,'admin',?,'admin',?,0)",
            (DAY1, userid, otype, cnt, NOW, NOW))

    # DAY_OLD（兜底路径，该日 loss_event 无数据）
    _ex(
        "INSERT INTO wecom_member_oper_log_daily (oper_date,userid,oper_type,cnt,"
        "creator,create_time,updater,update_time,deleted)"
        " VALUES (?,?,?,?,'admin',?,'admin',?,0)",
        (DAY_OLD, "del_old", 2, 4003, NOW, NOW))

    # ---- 客户 + follow + loss_event ----
    cust_seq = 0

    def _mk_customer(ext):
        _ex(
            "INSERT INTO wecom_customer (external_userid,name,status,sync_time,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,1,?,'admin',?,'admin',?,0)",
            (ext, f"客户{ext}", NOW, NOW, NOW))
        return list(qa_execute(
            "SELECT id FROM wecom_customer WHERE external_userid=?", (ext,),
            db_url=db_url, commit=False))[0][0]

    # del_handover（DAY1 精确路径）：60 条删除，loss_event 60 条，全部被他人 202 持有
    for i in range(60):
        cust_seq += 1
        ext = f"woAbHo{cust_seq:05d}"
        cid = _mk_customer(ext)
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,"
            "wecom_userid,add_way,add_time,status,sync_time,creator,create_time,"
            "updater,update_time,deleted) VALUES (?,?,?,?,1,?,0,?,'admin',?,'admin',?,0)",
            (cid, ext, uid2mid["del_handover"], "del_handover",
             f"{DAY1} 08:00:00", NOW, NOW, NOW))
        _ex(
            "INSERT INTO wecom_follow_loss_event (customer_id,external_userid,member_id,"
            "wecom_userid,follow_state,add_way,add_time,loss_time,sync_task_id,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,'normal',1,?,?,NULL,'admin',?,'admin',?,0)",
            (cid, ext, uid2mid["del_handover"], "del_handover",
             f"{DAY1} 08:00:00", f"{DAY1} 02:00:00", NOW, NOW))
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,"
            "wecom_userid,add_way,add_time,status,sync_time,creator,create_time,"
            "updater,update_time,deleted) VALUES (?,?,?,?,202,?,1,?,'admin',?,'admin',?,0)",
            (cid, ext, uid2mid["dev_user"], "dev_user",
             f"{DAY1} 10:00:00", NOW, NOW, NOW))

    # del_real（DAY1 精确路径）：14 条删除，loss_event 14 条，无他人 201/202 持有 → 真实
    for i in range(14):
        cust_seq += 1
        ext = f"woAbReal{cust_seq:05d}"
        cid = _mk_customer(ext)
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,"
            "wecom_userid,add_way,add_time,status,sync_time,creator,create_time,"
            "updater,update_time,deleted) VALUES (?,?,?,?,1,?,0,?,'admin',?,'admin',?,0)",
            (cid, ext, uid2mid["del_real"], "del_real",
             f"{DAY1 - timedelta(days=30)} 08:00:00", NOW, NOW, NOW))
        _ex(
            "INSERT INTO wecom_follow_loss_event (customer_id,external_userid,member_id,"
            "wecom_userid,follow_state,add_way,add_time,loss_time,sync_task_id,"
            "creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,'normal',1,?,?,NULL,'admin',?,'admin',?,0)",
            (cid, ext, uid2mid["del_real"], "del_real",
             f"{DAY1 - timedelta(days=30)} 08:00:00", f"{DAY1} 02:00:00", NOW, NOW))

    # del_edge / del_edge2：loss_event 各 10/11 条，无他人持有 → 真实 10/11
    for uid, n in (("del_edge", 10), ("del_edge2", 11)):
        for i in range(n):
            cust_seq += 1
            ext = f"woAbEd{cust_seq:05d}"
            cid = _mk_customer(ext)
            _ex(
                "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,"
                "wecom_userid,add_way,add_time,status,sync_time,creator,create_time,"
                "updater,update_time,deleted) VALUES (?,?,?,?,1,?,0,?,'admin',?,'admin',?,0)",
                (cid, ext, uid2mid[uid], uid,
                 f"{DAY1 - timedelta(days=30)} 08:00:00", NOW, NOW, NOW))
            _ex(
                "INSERT INTO wecom_follow_loss_event (customer_id,external_userid,member_id,"
                "wecom_userid,follow_state,add_way,add_time,loss_time,sync_task_id,"
                "creator,create_time,updater,update_time,deleted)"
                " VALUES (?,?,?,?,'normal',1,?,?,NULL,'admin',?,'admin',?,0)",
                (cid, ext, uid2mid[uid], uid,
                 f"{DAY1 - timedelta(days=30)} 08:00:00", f"{DAY1} 02:00:00", NOW, NOW))

    # DAY_OLD 兜底路径：当日全司 202 接手 4000 条（无 loss_event），del_old oplog=4003
    # 4000 >= 4003 * 0.8 = 3202 → suspect_transfer=true → 不落预警记录
    for i in range(4000):
        cust_seq += 1
        ext = f"woAbTr{cust_seq:05d}"
        cid = _mk_customer(ext)
        _ex(
            "INSERT INTO wecom_customer_follow (customer_id,external_userid,member_id,"
            "wecom_userid,add_way,add_time,status,sync_time,creator,create_time,"
            "updater,update_time,deleted) VALUES (?,?,?,?,202,?,1,?,'admin',?,'admin',?,0)",
            (cid, ext, uid2mid["dev_user"], "dev_user",
             f"{DAY_OLD} 10:00:00", NOW, NOW, NOW))

    return wid2local, uid2mid


def main():
    from tests._qa_db_hook import qa_execute, reset_mysql_qa_if_needed
    mysql_mode = (os.environ.get("DATABASE_URL", "") or os.environ.get(
        "SCRM_TEST_DATABASE_URL", "")).startswith("mysql")
    if mysql_mode and not os.environ.get("DATABASE_URL"):
        os.environ["DATABASE_URL"] = os.environ["SCRM_TEST_DATABASE_URL"]
    if mysql_mode:
        print(f"[hook] QA MySQL 回归：{os.environ['DATABASE_URL'].split('@')[-1]}")
        reset_mysql_qa_if_needed()

    wid2local, uid2mid = seed()

    from app.db import SessionLocal
    from app.sync.member_oper_log import _evaluate_oper_log_alerts

    db = SessionLocal()
    try:
        note = _evaluate_oper_log_alerts(db, DAY1)
        print(f"  [i] 评估 {DAY1} → {note}")

        rows = list(qa_execute(
            "SELECT rule_code, userid, level, detail FROM wecom_oper_log_alert "
            "WHERE oper_date=? AND deleted=0 ORDER BY rule_code, userid",
            (DAY1,), db_url=os.environ["DATABASE_URL"], commit=False))
        by_rule: dict = {}
        detail_by_key: dict = {}
        for rule_code, userid, level, detail in rows:
            by_rule.setdefault(rule_code, {})[userid] = level
            try:
                detail_by_key[(rule_code, userid)] = json.loads(detail)
            except Exception:
                detail_by_key[(rule_code, userid)] = {}

        def check(name, cond, msg=""):
            record("PASS" if cond else "FAIL", name, "" if cond else msg)

        # B1 单员工真实删除 14 > 10 → high
        r = by_rule.get("R_DEL_MEMBER", {})
        check("B1 R_DEL_MEMBER：del_real 真实删除 14 > 10 → 命中 high",
              r.get("del_real") == "high", f"实际 {r}")

        # B2 精确路径：oplog 60 / loss 60 / 全交接 → real=0 不命中
        check("B2 R_DEL_MEMBER 精确路径：del_handover oplog 60 全为交接 → real=0 不命中",
              "del_handover" not in r, f"实际 {r}")

        # B3 边界：10 不命中 / 11 命中
        check("B3 R_DEL_MEMBER 边界：real=10 不命中、real=11 命中（>10 语义）",
              "del_edge" not in r and "del_edge2" in r, f"实际 {r}")

        # B4 全司真实删除 = 14 + 0 + 10 + 11 = 35 ≤ 50 → 不命中
        rc = by_rule.get("R_DEL_COMPANY", {})
        check("B4 R_DEL_COMPANY：全司真实删除 35 ≤ 50 → 不命中（交接已剔除）",
              "__company__" not in rc, f"实际 {rc}")

        # B5 新设备登录 5 > 3 → low；3 不命中
        rn = by_rule.get("R_NEW_DEVICE", {})
        check("B5 R_NEW_DEVICE：dev_user 5 > 3 命中 low；dev_edge 3 不命中",
              rn.get("dev_user") == "low" and "dev_edge" not in rn, f"实际 {rn}")

        # B6 锁定设备：11 人去重 > 10 → low；lock_extra 50 次不增加人数
        rl = by_rule.get("R_DEVICE_LOCK", {})
        check("B6 R_DEVICE_LOCK：11 人去重 > 10 → 命中 low（按成员数非次数）",
              rl.get("__company__") == "low", f"实际 {rl}")
        d_lock = detail_by_key.get(("R_DEVICE_LOCK", "__company__"), {})
        lock_cnt = d_lock.get("hit_value") or d_lock.get("real_cnt") or d_lock.get("user_cnt")
        check("B6b R_DEVICE_LOCK 命中值=去重成员数 11（非操作次数 72）",
              int(lock_cnt or 0) == 11, f"detail={d_lock}")

        # B7 添加客户 type=1 不预警
        check("B7 添加客户 type=1（99 次）不产生任何预警",
              not any("add_user" == u for m in by_rule.values() for u in m),
              f"实际 {by_rule}")

        # B8 原 R3 全公司总量规则已取消
        check("B8 原 R3 全公司总量规则已取消（无 R3 记录）",
              "R3" not in by_rule and "R2" not in by_rule, f"实际规则集 {list(by_rule)}")

        # B9 detail 阈值字段正确（不再出现 max() 混阈值的 3）
        d_real = detail_by_key.get(("R_DEL_MEMBER", "del_real"), {})
        thr = d_real.get("threshold")
        check("B9 detail.threshold=10（不再因 max() 混入通用阈值 3）",
              int(thr or 0) == T_DEL_MEMBER, f"detail={d_real}")

        # B10 items 只含本规则 oper_type 且带中文名
        items = d_real.get("items") or []
        types = {int(it.get("oper_type", -1)) for it in items} if items else set()
        names = {it.get("oper_type_name") for it in items} if items else set()
        check("B10 detail.items 只含 oper_type=2 且带中文名「删除客户」",
              types == {2} and names == {"删除客户"},
              f"types={types} names={names}")

        # B12 detail 含三字段
        has3 = all(k in d_real for k in ("oplog_cnt", "transfer_cnt", "real_cnt"))
        check("B12 detail 含 oplog_cnt / transfer_cnt / real_cnt",
              has3 and int(d_real.get("real_cnt", -1)) == 14, f"detail={d_real}")

        # B11 同日重复评估去重
        cnt_before = len(rows)
        _evaluate_oper_log_alerts(db, DAY1)
        rows2 = list(qa_execute(
            "SELECT COUNT(*) FROM wecom_oper_log_alert WHERE oper_date=? AND deleted=0",
            (DAY1,), db_url=os.environ["DATABASE_URL"], commit=False))
        check("B11 同日重复评估：记录数不变（去重）",
              int(rows2[0][0]) == cnt_before,
              f"前 {cnt_before} 后 {rows2[0][0]}")

        # B13 兜底路径（DAY_OLD：该日 loss_event 无数据）
        note_old = _evaluate_oper_log_alerts(db, DAY_OLD)
        print(f"  [i] 评估 {DAY_OLD}（兜底） → {note_old}")
        old_rows = list(qa_execute(
            "SELECT rule_code, userid FROM wecom_oper_log_alert "
            "WHERE oper_date=? AND deleted=0", (DAY_OLD,),
            db_url=os.environ["DATABASE_URL"], commit=False))
        old_keys = {(rc_, u) for rc_, u in old_rows}
        check("B13 兜底路径：oplog 4003 + 全司202接手4000 ≥ 4003×0.8 → suspect 不落预警记录",
              ("R_DEL_MEMBER", "del_old") not in old_keys
              and ("R_DEL_COMPANY", "__company__") not in old_keys,
              f"实际落库 {old_keys}；note={note_old}")
        check("B13b 兜底 note 含「疑似交接」标记",
              "疑似交接" in str(note_old), f"note={note_old}")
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
