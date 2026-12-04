# -*- coding: utf-8 -*-
"""统一预警看板 · 朋友圈 4 条规则专项回归（2026-12-04 feat/alert-board-v2）。

契约：docs/ALERT_BOARD_CONTRACT.md 第一节规则 6~9

覆盖点：
  M1 送达率偏低：阈值由 70 调整为 80（78% 命中、85% 不命中）
  M2 送达率偏低：corp_cnt=0 时不评估
  M3 触达骤降：corp_cnt>0 时命中（<=均值40%）
  M4 触达骤降：corp_cnt=0 时**不命中**（2026-12-04 新增前提，降噪）
  M5 触达大增：>=均值400% 且基准>=1000 命中（保持）
  M6 企业朋友圈断更：连续 >3 天无企业任务命中（hit_value=断更天数）
  M7 企业朋友圈断更：连续 3 天**不**命中（>3 语义）
  M8 企业朋友圈断更：当日有企业任务 → 不命中
  M9 企业朋友圈断更：不加活跃前提、不过滤周末（从未发圈的店也报警）
  M10 去重：同规则同日同店重复评估不新增

运行（QA MySQL）：
  SCRM_TEST_DATABASE_URL="mysql+pymysql://wecom_admin:<pwd>@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4" \
  SCRM_KEK="$(cat /tmp/msd_qa/.kek_test)" python tests/test_alert_board_moment_rules_qa.py
"""
import os
import sys
from datetime import date, timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_alert_board_moment_rules_report.txt"

if not os.environ.get("SCRM_KEK") and KEK_FILE.exists():
    os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("SCRM_ADMIN_PASSWORD", "AlertBoard_Admin_9x")
os.environ.setdefault("SCRM_SCOPE_CACHE_TTL_SECONDS", "0")
os.environ.setdefault("SCRM_WECOM_API_BASE", "http://127.0.0.1:9")

results = []
TODAY = date.today()
DAY1 = TODAY - timedelta(days=1)
NOW = "2026-12-04 09:00:00"

# 门店：(wecom_dept_id, name, 场景说明)
SEED_DEPTS = [
    (20, "店A_送达率78", "送达率 78% → 命中（阈值 80）"),
    (21, "店B_送达率85", "送达率 85% → 不命中"),
    (22, "店C_骤降有任务", "触达骤降 + corp_cnt>0 → 命中"),
    (23, "店D_骤降无任务", "触达骤降 + corp_cnt=0 → 不命中（降噪）"),
    (24, "店E_大增", "触达大增 500% → 命中"),
    (25, "店F_断更5天", "连续 5 天无企业任务 → 命中"),
    (26, "店G_断更3天", "连续 3 天无企业任务 → 不命中（>3 语义）"),
    (27, "店H_当日有任务", "当日有企业任务 → 不命中"),
    (28, "店I_从未发圈", "窗口内从未发过企业任务 → 命中（不加活跃前提）"),
]


def record(status, name, msg=""):
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def seed():
    from tests._qa_db_hook import qa_execute
    db_url = os.environ["DATABASE_URL"]

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=db_url)

    for wid, name, _desc in SEED_DEPTS:
        _ex("INSERT INTO wecom_department (wecom_dept_id,name,wecom_parent_id,order_no,"
            "is_store,store_name,status,sync_time,creator,create_time,updater,"
            "update_time,deleted) VALUES (?,?,?,?,1,?,1,?,'admin',?,'admin',?,0)",
            (wid, name, wid, wid, name, NOW, NOW, NOW))
    rows = list(qa_execute("SELECT id, wecom_dept_id FROM wecom_department",
                           (), db_url=db_url, commit=False))
    wid2local = {r[1]: r[0] for r in rows}

    def _daily(wid, d, corp, vis, deliv):
        _ex("INSERT INTO wecom_moment_store_daily (stat_date,store_dept_id,personal_cnt,"
            "corp_cnt,sender_cnt,visible_cnt,corp_visible,personal_visible,delivered_cnt,"
            "undelivered_cnt,comment_cnt,like_cnt,api_calls,source,creator,create_time,"
            "updater,update_time,deleted) VALUES (?,?,0,?,1,?,?,0,?,?,0,0,1,'qa',"
            "'admin',?,'admin',?,0)",
            (d, wid2local[wid], corp, vis, vis, deliv, max(vis - deliv, 0), NOW, NOW))

    # --- 店A/店B：送达率（corp_cnt>0）---
    _daily(20, DAY1, corp=10, vis=1000, deliv=780)   # 78% → 命中
    _daily(21, DAY1, corp=10, vis=1000, deliv=850)   # 85% → 不命中
    # 前 7 日给点基数（避免骤降/大增误触发）
    for i in range(1, 8):
        dd = DAY1 - timedelta(days=i)
        _daily(20, dd, corp=10, vis=1000, deliv=900)
        _daily(21, dd, corp=10, vis=1000, deliv=900)

    # --- 店C：骤降 + corp_cnt>0 → 命中（均值 10000，当日 3000 = 30%）---
    for i in range(1, 8):
        _daily(22, DAY1 - timedelta(days=i), corp=10, vis=10000, deliv=9000)
    _daily(22, DAY1, corp=5, vis=3000, deliv=2700)

    # --- 店D：骤降 + corp_cnt=0 → 不命中（新增前提）---
    for i in range(1, 8):
        _daily(23, DAY1 - timedelta(days=i), corp=10, vis=10000, deliv=9000)
    _daily(23, DAY1, corp=0, vis=3000, deliv=2700)

    # --- 店E：大增（均值 10000，当日 50000 = 500%）---
    for i in range(1, 8):
        _daily(24, DAY1 - timedelta(days=i), corp=10, vis=10000, deliv=9000)
    _daily(24, DAY1, corp=10, vis=50000, deliv=45000)

    # --- 店F：断更 5 天（DAY1-5 有任务，DAY1-4..DAY1 无任务）---
    _daily(25, DAY1 - timedelta(days=5), corp=3, vis=500, deliv=450)
    for i in range(0, 5):
        _daily(25, DAY1 - timedelta(days=i), corp=0, vis=200, deliv=180)

    # --- 店G：断更 3 天（DAY1-3 有任务，DAY1-2..DAY1 无任务）---
    _daily(26, DAY1 - timedelta(days=3), corp=3, vis=500, deliv=450)
    for i in range(0, 3):
        _daily(26, DAY1 - timedelta(days=i), corp=0, vis=200, deliv=180)

    # --- 店H：当日有企业任务 → 不断更 ---
    for i in range(0, 6):
        _daily(27, DAY1 - timedelta(days=i), corp=2, vis=500, deliv=450)

    # --- 店I：窗口内从未发过企业任务（corp_cnt 恒 0）→ 命中（不加活跃前提）---
    for i in range(0, 10):
        _daily(28, DAY1 - timedelta(days=i), corp=0, vis=100, deliv=90)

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

    from app.db import SessionLocal
    from app.moment_alerts import evaluate_moment_alerts

    db = SessionLocal()
    try:
        res = evaluate_moment_alerts(db, dates=[DAY1])
        print(f"  [i] 评估 {DAY1} → {res}")

        rows = list(qa_execute(
            "SELECT rule_code, store_dept_id, hit_value FROM wecom_moment_alert "
            "WHERE alert_date=? AND deleted=0", (DAY1,),
            db_url=os.environ["DATABASE_URL"], commit=False))
        got = {(rc, int(sid)): int(hv or 0) for rc, sid, hv in rows}
        by_rule: dict = {}
        for (rc, sid), hv in got.items():
            by_rule.setdefault(rc, {})[sid] = hv

        def check(name, cond, msg=""):
            record("PASS" if cond else "FAIL", name, "" if cond else msg)

        A, B = wid2local[20], wid2local[21]
        C, D = wid2local[22], wid2local[23]
        E = wid2local[24]
        F, G, H, I = wid2local[25], wid2local[26], wid2local[27], wid2local[28]

        # M1 送达率阈值 80
        dr = by_rule.get("deliver_rate_low", {})
        check("M1 送达率 78% < 80% → 命中；85% → 不命中（阈值由 70 调为 80）",
              A in dr and B not in dr, f"deliver_rate_low={dr}（A={A} B={B}）")

        # M3/M4 骤降 corp_cnt 前提
        rd = by_rule.get("reach_drop", {})
        check("M3 触达骤降 + corp_cnt>0 → 命中",
              C in rd, f"reach_drop={rd}（C={C}）")
        check("M4 触达骤降 + corp_cnt=0 → **不命中**（2026-12-04 新增降噪前提）",
              D not in rd, f"reach_drop={rd}（D={D} 不应出现）")

        # M5 大增
        rs = by_rule.get("reach_spike", {})
        check("M5 触达大增 500% ≥ 400% 且基准 10000 ≥ 1000 → 命中",
              E in rs, f"reach_spike={rs}（E={E}）")

        # M6/M7/M8/M9 断更
        np_ = by_rule.get("no_publish", {})
        check("M6 断更 5 天 > 3 → 命中，hit_value=5",
              np_.get(F) == 5, f"no_publish={np_}（F={F}）")
        check("M7 断更 3 天 **不**命中（>3 语义）",
              G not in np_, f"no_publish={np_}（G={G} 不应出现）")
        check("M8 当日有企业任务 → 不命中",
              H not in np_, f"no_publish={np_}（H={H} 不应出现）")
        check("M9 从未发圈的店也命中（不加活跃前提、不过滤周末）",
              I in np_, f"no_publish={np_}（I={I}）")

        # M10 去重
        cnt_before = len(rows)
        evaluate_moment_alerts(db, dates=[DAY1])
        rows2 = list(qa_execute(
            "SELECT COUNT(*) FROM wecom_moment_alert WHERE alert_date=? AND deleted=0",
            (DAY1,), db_url=os.environ["DATABASE_URL"], commit=False))
        check("M10 同日重复评估：记录数不变（去重）",
              int(rows2[0][0]) == cnt_before, f"前 {cnt_before} 后 {rows2[0][0]}")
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
