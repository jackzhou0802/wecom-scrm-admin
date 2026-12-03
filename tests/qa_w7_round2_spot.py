# -*- coding: utf-8 -*-
"""W7 Round 2 定点终验：S1 修复矩阵验证（复用 test_w7_qa 的组件，独立库/端口）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import test_w7_qa as qa  # 复用 MockWeCom7 / start_server / _create / login / call / MSG_BASE


def main() -> int:
    import os
    (qa.PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    if os.environ.get("DATABASE_URL", os.environ.get("SCRM_TEST_DATABASE_URL", "")).startswith("mysql"):
        from tests._qa_db_hook import reset_mysql_qa_if_needed
        reset_mysql_qa_if_needed()  # MySQL 回归模式：清空 scrm_qa 全表
        print("[mode] MySQL 回归（scrm_qa）")
    elif qa.TEST_DB.exists():
        try:
            qa.TEST_DB.unlink()
        except OSError:
            pass  # sandbox safe-delete 噪音（trash 失败）；sqlite 模式下服务会重建

    mock = qa.MockWeCom7().start()
    proc, base, _log = qa.start_server(mock.base)
    n_fail = 0
    try:
        qa.seed_all()
        admin = qa.login(base, "admin", qa.ADMIN_PASSWORD).json()["token"]
        # 保存企微接入配置（主套件步骤；漏掉会 400「尚未配置 Secret」）
        r = qa.call("POST", f"{qa.CONFIG_BASE}/", base, token=admin, json={
            "corp_id": "qa_corp_w7", "contact_secret": qa.SECRET_CONTACT,
            "app_secret": qa.SECRET_APP, "agent_id": "1000002",
        })
        assert r.status_code == 200, f"配置保存失败: {r.text[:150]}"

        def check(desc, cond, detail=""):
            nonlocal n_fail
            mark = "✓" if cond else "✗"
            print(f"  [{mark}] {desc}" + ("" if cond else f"  —— {detail}"))
            if not cond:
                n_fail += 1

        # ---- ① S1 本体：single+tag+external_userids → 422 无 input/ctx 回显 ----
        r = qa.call("POST", qa.MSG_BASE, base, token=admin, json={
            "task_name": "S1复现", "chat_type": "single", "target_type": "tag",
            "tag_filter": [["tA"]], "external_userids": ["wm7A"], "sender_userids": ["qa7_a"],
            "text": "S1 复现请求",
        })
        check("S1 本体 single+tag+external_userids → 422", r.status_code == 422,
              f"实际 {r.status_code} {r.text[:150]}")
        body = r.json()
        if r.status_code == 422:
            # 422 回显面：detail 列表只允许 type/loc/msg（无 input/ctx/请求体回显）
            clean = all(
                set(err.keys()) <= {"type", "loc", "msg"}
                for err in (body.get("detail") if isinstance(body.get("detail"), list) else [])
            ) or isinstance(body.get("detail"), str)
            check("S1 422 无 input/ctx 回显", clean, str(body)[:150])
            check("S1 422 不回显 external_userids 值", "wm7A" not in r.text)

        # ---- ② 4 组漏网拦截各一 ----
        r = qa._create(base, admin, task_name="漏网1", chat_type="group", target_type="tag",
                       chat_ids=["wr7A"], external_userids=[], sender_userids=["qa7_a"],
                       tag_filter=[["tA"]])
        check("漏网 group+tag+chat_ids → 422", r.status_code == 422,
              f"实际 {r.status_code} {r.text[:120]}")
        r = qa._create(base, admin, task_name="漏网2", target_type="all",
                       tag_filter=[["tA"]], external_userids=[])
        check("漏网 all+tag_filter → 422", r.status_code == 422, f"实际 {r.status_code}")
        r = qa._create(base, admin, task_name="漏网3", target_type="all",
                       external_userids=["wm7A"])
        check("漏网 all+external_userids → 422", r.status_code == 422, f"实际 {r.status_code}")
        r = qa._create(base, admin, task_name="漏网4", target_type="specify",
                       external_userids=["wm7A"], tag_filter=[["tA"]])
        check("漏网 specify+tag_filter → 422", r.status_code == 422, f"实际 {r.status_code}")

        # ---- ③ 正路三态 → 201 ----
        r = qa._create(base, admin, task_name="正路tag", target_type="tag",
                       tag_filter=[["tA"]], external_userids=[])
        check("正路 纯 tag → 201", r.status_code == 201, f"实际 {r.status_code} {r.text[:120]}")
        r = qa._create(base, admin, task_name="正路specify", external_userids=["wm7A"])
        check("正路 纯 specify → 201", r.status_code == 201, f"实际 {r.status_code}")
        r = qa._create(base, admin, task_name="正路all", target_type="all",
                       external_userids=[])
        check("正路 纯 all → 201", r.status_code == 201,
              f"实际 {r.status_code} {r.text[:150]}")
        if r.status_code == 201:
            check("正路 all 落库 target_type=all",
                  qa._q("SELECT target_type FROM wecom_msg_task WHERE task_name='正路all'")[0][0] == "all")

        # ---- ④ 防腐层双保险：groupmsg 前置不出站（直调 client 层）----
        client, stub = qa._gmsg_client()
        try:
            qa.run_async(client.add_msg_template(
                chat_type="single", text="双保险", tag_filter=[["tA"]],
                external_userid=["wm1"]))
            raised = False
        except Exception:
            raised = True
        check("防腐层 tag_filter+external_userid 并存 → 本地抛错不出站",
              raised and not stub.requests,
              f"raised={raised} requests={len(stub.requests)}")
    finally:
        qa.stop_server(proc)
        mock.stop()

    print(f"\n定点终验: {'全部通过' if n_fail == 0 else f'失败 {n_fail} 项'}")
    if (n_fail == 0 and qa.TEST_DB.exists()
            and not os.environ.get("DATABASE_URL", "").startswith("mysql")):
        try:
            qa.TEST_DB.unlink()
        except OSError:
            pass  # sandbox safe-delete 噪音（trash 失败），不影响判定
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
