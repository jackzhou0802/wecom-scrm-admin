# -*- coding: utf-8 -*-
"""统一预警看板 · 聚合 API 三端点专项回归（2026-12-04 feat/alert-board-v2）。

契约：docs/ALERT_BOARD_CONTRACT.md 第三节/第四节

覆盖点：
  C1 /cards 返回 9 张卡（无数据的卡也返回，pending_count=0）
  C2 /cards 只统计未处置（pending + claimed），resolved/ignored 不计
  C3 /cards 排序：level 权重降序 → pending_count 降序 → rule_key 升序
  C4 /cards 默认只统计近 30 天；include_history=true 才含历史积压
  C5 /cards summary 汇总数与 cards 明细自洽
  C6 /cards 卡片字段完整（rule_key/rule_name/domain/level/threshold_text/drill）
  C7 /cards drill 映射正确（操作域→operlog，客户域→stats，朋友圈→moments）
  C8 /records 三表归一化：source/status 统一态、detail 解析
  C9 /records alertcenter detail_text 含「操作日志 N − 交接 M = 真实 K」
  C10 /records status 过滤生效（pending/claimed/resolved/ignored/all）
  C11 /records 分页正确
  C12 /oper-types 返回 18 种类型且 alerted 仅 2/4/21
  C13 处置后卡片数字实时减（pending → resolved 后不再计数）

运行（QA MySQL）：
  SCRM_TEST_DATABASE_URL="mysql+pymysql://wecom_admin:<pwd>@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4" \
  SCRM_KEK="$(cat /tmp/msd_qa/.kek_test)" python tests/test_alert_board_api_qa.py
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
REPORT_FILE = PROJECT_DIR / "tests" / "qa_alert_board_api_report.txt"

if not os.environ.get("SCRM_KEK") and KEK_FILE.exists():
    os.environ.setdefault("SCRM_KEK", KEK_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("SCRM_ADMIN_PASSWORD", "AlertBoard_Admin_9x")
os.environ.setdefault("SCRM_SCOPE_CACHE_TTL_SECONDS", "0")
os.environ.setdefault("SCRM_WECOM_API_BASE", "http://127.0.0.1:9")

results = []
TODAY = date.today()
DAY1 = TODAY - timedelta(days=1)      # 昨天（正常命中日）
DAY_OLD = TODAY - timedelta(days=200)  # 历史积压（超 30 天窗）
NOW = "2026-12-04 09:00:00"

EXPECTED_RULE_KEYS = {
    "staff_del_customer_member", "staff_del_customer_company", "customer_block_store",
    "new_device_login", "device_lock_company",
    "moment_deliver_rate_low", "moment_reach_drop", "moment_reach_spike",
    "moment_no_publish",
}
LEVEL_WEIGHT = {"high": 3, "mid": 2, "low": 1}


def record(status, name, msg=""):
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


def seed():
    """造三张表的预警记录 + 必要的名称字典。"""
    from tests._qa_db_hook import qa_execute
    db_url = os.environ["DATABASE_URL"]

    def _ex(sql, params=()):
        qa_execute(sql, params, db_url=db_url)

    # 部门 / 成员（名称解析用）
    _ex("INSERT INTO wecom_department (wecom_dept_id,name,wecom_parent_id,order_no,"
        "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,"
        "deleted) VALUES (10,'成都宝悦',10,10,1,'成都宝悦',1,?,'admin',?,'admin',?,0)",
        (NOW, NOW, NOW))
    did = list(qa_execute("SELECT id FROM wecom_department WHERE wecom_dept_id=10",
                          (), db_url=db_url, commit=False))[0][0]
    _ex("INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,"
        "is_leader,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES ('u_real','张三',NULL,?,NULL,0,1,?,'admin',?,'admin',?,0)",
        (did, NOW, NOW, NOW))
    _ex("INSERT INTO wecom_member_dept (member_id,department_id) VALUES "
        "((SELECT id FROM wecom_member WHERE wecom_userid='u_real'), ?)", (did,))

    # ---- alertcenter（操作预警）----
    def _op(rule_code, userid, level, oper_date, detail_obj, status="pending"):
        _ex("INSERT INTO wecom_oper_log_alert (oper_date,rule_code,userid,level,detail,"
            "status,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,?,?,'admin',?,'admin',?,0)",
            (oper_date, rule_code, userid, level,
             json.dumps(detail_obj, ensure_ascii=False), status, NOW, NOW))

    del_detail = {"oplog_cnt": 16, "transfer_cnt": 2, "real_cnt": 14,
                  "suspect_transfer": False, "threshold": 10,
                  "items": [{"oper_type": 2, "oper_type_name": "删除客户", "cnt": 16}]}
    # 待处置 2 条（昨天）
    _op("R_DEL_MEMBER", "u_real", "high", DAY1, del_detail)
    _op("R_DEL_MEMBER", "u_real2", "high", DAY1, del_detail)
    # 已认领 1 条
    _op("R_DEL_MEMBER", "u_real3", "high", DAY1, del_detail, status="claimed")
    # 已处理 1 条（不应计数）
    _op("R_DEL_MEMBER", "u_done", "high", DAY1, del_detail, status="done")
    # 已忽略 1 条（不应计数）
    _op("R_DEL_MEMBER", "u_ign", "high", DAY1, del_detail, status="ignored")
    # 历史积压 1 条（200 天前，默认不计入）
    _op("R_DEL_MEMBER", "u_old", "high", DAY_OLD, del_detail)
    # 低级别规则
    _op("R_NEW_DEVICE", "u_dev", "low", DAY1,
        {"oplog_cnt": 5, "transfer_cnt": 0, "real_cnt": 5, "threshold": 3, "items": []})
    _op("R_DEVICE_LOCK", "__company__", "low", DAY1,
        {"oplog_cnt": 72, "user_cnt": 11, "real_cnt": 11, "threshold": 10, "items": []})

    # ---- moment（朋友圈预警）----
    def _mo(rule_code, rule_name, store_id, store_name, alert_date, hit, base,
            detail_text, status=0):
        # moment_task_id NOT NULL → 门店级规则用哨兵 0（与 moment_alerts 一致）
        _ex("INSERT INTO wecom_moment_alert (rule_code,rule_name,alert_date,"
            "store_dept_id,store_name,moment_task_id,task_name,hit_value,baseline_value,"
            "detail,status,creator,create_time,updater,update_time,deleted)"
            " VALUES (?,?,?,?,?,0,'',?,?,?,?,'admin',?,'admin',?,0)",
            (rule_code, rule_name, alert_date, store_id, store_name, hit, base,
             detail_text, status, NOW, NOW))

    _mo("deliver_rate_low", "送达率偏低", did, "成都宝悦", DAY1, 78, 100,
        "送达率 78% 低于阈值 80%", status=0)
    _mo("reach_drop", "触达骤降", did, "成都宝悦", DAY1, 3000, 12000,
        "触达 3000 仅为前 7 日均值 12000 的 25%", status=0)
    _mo("no_publish", "企业朋友圈断更", did, "成都宝悦", DAY1, 5, None,
        "连续 5 天无企业朋友圈任务", status=0)
    _mo("reach_spike", "触达大增", did, "成都宝悦", DAY1, 50000, 10000,
        "触达 50000 为均值 10000 的 500%", status=1)   # 已处理，不计数

    # ---- w8（客户拉黑/删除 · 单门店）----
    _ex("INSERT INTO wecom_alert_rule (rule_name,metric,dimension,threshold,compare,"
        "stat_period,stat_period_n,scope,notify_targets,status,creator,create_time,"
        "updater,update_time,deleted) VALUES ('客户拉黑门店','negative_feedback','store',"
        "50,'>=','day',NULL,NULL,?,1,'admin',?,'admin',?,0)",
        (json.dumps(["*"]), NOW, NOW))
    rid = list(qa_execute("SELECT id FROM wecom_alert_rule WHERE rule_name='客户拉黑门店'",
                          (), db_url=db_url, commit=False))[0][0]
    _ex("INSERT INTO wecom_alert_record (alert_rule_id,rule_name,rule_snapshot,hit_value,"
        "hit_date,dimension_key,period_key,status,creator,create_time,updater,"
        "update_time,deleted) VALUES (?,'客户拉黑门店',?,120,?,?,'day',0,'admin',?,"
        "'admin',?,0)",
        (rid, json.dumps({"metric": "negative_feedback", "dimension": "store",
                          "threshold": 50}, ensure_ascii=False),
         DAY1, str(did), NOW, NOW))
    return did


def main():
    from tests._qa_db_hook import qa_execute, reset_mysql_qa_if_needed
    mysql_mode = (os.environ.get("DATABASE_URL", "") or os.environ.get(
        "SCRM_TEST_DATABASE_URL", "")).startswith("mysql")
    if mysql_mode and not os.environ.get("DATABASE_URL"):
        os.environ["DATABASE_URL"] = os.environ["SCRM_TEST_DATABASE_URL"]
    if mysql_mode:
        print(f"[hook] QA MySQL 回归：{os.environ['DATABASE_URL'].split('@')[-1]}")
        reset_mysql_qa_if_needed()

    did = seed()

    from fastapi.testclient import TestClient
    from app.main import app

    client = TestClient(app)
    # 登录拿 token（沿用现有测试的登录方式）
    token = None
    try:
        r = client.post("/api/v1/auth/login",
                        json={"username": "admin", "password": os.environ["SCRM_ADMIN_PASSWORD"]})
        if r.status_code == 200:
            token = (r.json().get("data") or r.json()).get("token")
    except Exception as e:
        print(f"  [i] 登录失败：{e}")
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    def get(path, **kw):
        return client.get(path, headers=headers, **kw)

    def check(name, cond, msg=""):
        record("PASS" if cond else "FAIL", name, "" if cond else msg)

    # ---------- /cards ----------
    resp = get("/api/v1/wecom/alert-board/cards")
    check("C0 /cards 端点可达（200）", resp.status_code == 200,
          f"status={resp.status_code} body={resp.text[:300]}")
    if resp.status_code != 200:
        _finish()
        return
    body = resp.json()
    data = body.get("data") if isinstance(body, dict) and "data" in body else body
    cards = data.get("cards") or []
    summary = data.get("summary") or {}

    keys = {c.get("rule_key") for c in cards}
    check("C1 /cards 返回全部 9 张卡（含无数据的卡）",
          keys == EXPECTED_RULE_KEYS, f"实际 {sorted(keys)} 缺 {sorted(EXPECTED_RULE_KEYS - keys)}")

    by_key = {c["rule_key"]: c for c in cards}

    # C2 只统计未处置
    delm = by_key.get("staff_del_customer_member", {})
    check("C2 pending_count 只计未处置：R_DEL_MEMBER pending=2、claimed=1，done/ignored 不计",
          int(delm.get("pending_count", -1)) == 2
          and int(delm.get("claimed_count", -1)) == 1,
          f"pending={delm.get('pending_count')} claimed={delm.get('claimed_count')}")

    # C4 默认不含历史积压
    check("C4 默认只统计近 30 天（200 天前的历史积压不计入）",
          int(delm.get("pending_count", -1)) == 2,
          f"pending_count={delm.get('pending_count')}（含历史应为 3）")
    resp_h = get("/api/v1/wecom/alert-board/cards?include_history=true")
    if resp_h.status_code == 200:
        bh = resp_h.json()
        dh = bh.get("data") if isinstance(bh, dict) and "data" in bh else bh
        delm_h = {c["rule_key"]: c for c in (dh.get("cards") or [])}.get(
            "staff_del_customer_member", {})
        check("C4b include_history=true 时含历史积压（pending=3）",
              int(delm_h.get("pending_count", -1)) == 3,
              f"pending_count={delm_h.get('pending_count')}")
    else:
        record("SKIP", "C4b include_history 参数", f"status={resp_h.status_code}")

    # C3 排序
    order = [(LEVEL_WEIGHT.get(c.get("level"), 0), int(c.get("pending_count", 0)),
              c.get("rule_key")) for c in cards]
    expect = sorted(order, key=lambda t: (-t[0], -t[1], t[2]))
    check("C3 cards 排序：level 权重降序 → pending_count 降序 → rule_key 升序",
          order == expect, f"实际 {order}\n期望 {expect}")

    # C5 summary 自洽
    total_pending = sum(int(c.get("pending_count", 0)) for c in cards)
    check("C5 summary.total_pending == 各卡 pending_count 之和",
          int(summary.get("total_pending", -1)) == total_pending,
          f"summary={summary.get('total_pending')} cards 合计={total_pending}")

    # C6 字段完整
    need = {"rule_key", "rule_name", "domain", "domain_label", "dimension",
            "dimension_label", "threshold", "compare", "threshold_text", "level",
            "level_label", "pending_count", "claimed_count", "today_new",
            "latest_hit_date", "max_hit_value", "description", "drill"}
    miss = need - set(delm.keys())
    check("C6 卡片字段完整（契约 3.1 全部字段）", not miss, f"缺 {sorted(miss)}")

    # C7 drill 映射
    drill_ok = (
        by_key.get("staff_del_customer_member", {}).get("drill", {}).get("page") == "operlog"
        and by_key.get("customer_block_store", {}).get("drill", {}).get("page") == "stats"
        and by_key.get("moment_reach_drop", {}).get("drill", {}).get("page") == "moments"
    )
    check("C7 drill.page 映射：操作域→operlog / 客户域→stats / 朋友圈→moments",
          drill_ok, str({k: v.get("drill") for k, v in by_key.items()}))

    # 已处理的卡 pending=0 但仍返回
    spike = by_key.get("moment_reach_spike", {})
    check("C1b 已全部处置的卡 pending_count=0 但仍返回",
          int(spike.get("pending_count", -1)) == 0, f"{spike}")

    # ---------- /records ----------
    rr = get("/api/v1/wecom/alert-board/records",
             params={"rule_key": "staff_del_customer_member", "status": "pending"})
    check("C8a /records 端点可达（200）", rr.status_code == 200,
          f"status={rr.status_code} body={rr.text[:300]}")
    if rr.status_code == 200:
        rb = rr.json()
        rd = rb.get("data") if isinstance(rb, dict) and "data" in rb else rb
        items = rd.get("items") or []
        check("C8b /records pending 过滤：只返回 2 条待处置",
              len(items) == 2 and int(rd.get("total", -1)) == 2,
              f"items={len(items)} total={rd.get('total')}")
        if items:
            it0 = items[0]
            check("C8c 归一化：source=alertcenter 且 status 为统一态 pending",
                  it0.get("source") == "alertcenter" and it0.get("status") == "pending",
                  f"{it0}")
            check("C8d detail 解析为对象（非 JSON 字符串）",
                  isinstance(it0.get("detail"), dict), f"detail={it0.get('detail')}")
            check("C9 detail_text 含「操作日志 16 − 交接 2 = 真实 14」",
                  "16" in str(it0.get("detail_text", ""))
                  and "2" in str(it0.get("detail_text", ""))
                  and "14" in str(it0.get("detail_text", "")),
                  f"detail_text={it0.get('detail_text')}")
            check("C8e 维度名已解析（不是裸 userid）",
                  bool(it0.get("dimension_name")) and it0.get("dimension_name") != "u_real",
                  f"dimension_name={it0.get('dimension_name')}")

        # C10 status=all 返回更多
        ra = get("/api/v1/wecom/alert-board/records",
                 params={"rule_key": "staff_del_customer_member", "status": "all",
                         "include_history": "true"})
        if ra.status_code == 200:
            ab = ra.json()
            ad = ab.get("data") if isinstance(ab, dict) and "data" in ab else ab
            check("C10 status=all + include_history 返回全部 6 条",
                  int(ad.get("total", -1)) == 6, f"total={ad.get('total')}")

        # C11 分页
        rp = get("/api/v1/wecom/alert-board/records",
                 params={"rule_key": "staff_del_customer_member", "status": "all",
                         "include_history": "true", "page": 1, "page_size": 2})
        if rp.status_code == 200:
            pb = rp.json()
            pd = pb.get("data") if isinstance(pb, dict) and "data" in pb else pb
            check("C11 分页：page_size=2 时 items=2 且 total 仍为 6",
                  len(pd.get("items") or []) == 2 and int(pd.get("total", -1)) == 6,
                  f"items={len(pd.get('items') or [])} total={pd.get('total')}")

        # moment 源归一化（detail 是纯文本）
        rm = get("/api/v1/wecom/alert-board/records",
                 params={"rule_key": "moment_reach_drop", "status": "pending"})
        if rm.status_code == 200:
            mb = rm.json()
            md = mb.get("data") if isinstance(mb, dict) and "data" in mb else mb
            mitems = md.get("items") or []
            if mitems:
                check("C8f moment 源：source=moment、detail_text 保留原文、store_name 有值",
                      mitems[0].get("source") == "moment"
                      and bool(mitems[0].get("detail_text"))
                      and bool(mitems[0].get("store_name")),
                      f"{mitems[0]}")

    # ---------- /oper-types ----------
    ro = get("/api/v1/wecom/alert-board/oper-types")
    check("C12a /oper-types 端点可达（200）", ro.status_code == 200,
          f"status={ro.status_code}")
    if ro.status_code == 200:
        ob = ro.json()
        od = ob.get("data") if isinstance(ob, dict) and "data" in ob else ob
        oitems = od.get("items") or []
        codes = {int(i["code"]) for i in oitems}
        alerted = {int(i["code"]) for i in oitems if i.get("alerted")}
        check("C12b 返回 18 种操作类型（企微 100178 官方枚举全量）",
              len(oitems) == 18 and codes >= {1, 2, 4, 21, 22},
              f"count={len(oitems)} codes={sorted(codes)}")
        check("C12c alerted 仅 2/4/21 为 true",
              alerted == {2, 4, 21}, f"alerted={sorted(alerted)}")
        names = {int(i["code"]): i.get("name") for i in oitems}
        check("C12d 中文名正确（payload 实证校正：2=删除外部联系人 / 5=更换手机号 / "
              "9=封禁登录 / 11=修改昵称 / 21=锁定设备）",
              names.get(2) == "删除外部联系人" and names.get(4) == "新设备登录"
              and names.get(5) == "更换手机号" and names.get(9) == "封禁登录"
              and names.get(11) == "修改昵称" and names.get(21) == "锁定设备", f"{names}")

    # ---------- C13 处置后不再计数 ----------
    _ex = lambda sql, p=(): qa_execute(sql, p, db_url=os.environ["DATABASE_URL"])
    _ex("UPDATE wecom_oper_log_alert SET status='done' WHERE rule_code='R_DEL_MEMBER' "
        "AND userid IN ('u_real','u_real2') AND oper_date=?", (DAY1,))
    resp2 = get("/api/v1/wecom/alert-board/cards")
    if resp2.status_code == 200:
        b2 = resp2.json()
        d2 = b2.get("data") if isinstance(b2, dict) and "data" in b2 else b2
        delm2 = {c["rule_key"]: c for c in (d2.get("cards") or [])}.get(
            "staff_del_customer_member", {})
        check("C13 处置后不再计数：2 条 pending → done 后 pending_count=0",
              int(delm2.get("pending_count", -1)) == 0,
              f"pending_count={delm2.get('pending_count')}")

    _finish()


def _finish():
    ok = sum(1 for s, _, _ in results if s == "PASS")
    fail = sum(1 for s, _, _ in results if s == "FAIL")
    print(f"\n=== 结果: PASS {ok} / FAIL {fail} ===")
    REPORT_FILE.write_text(
        "\n".join(f"[{s}] {n} {m}" for s, n, m in results), encoding="utf-8")
    if fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
