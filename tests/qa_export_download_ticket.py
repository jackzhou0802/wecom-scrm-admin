#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""QA：导出文件下载票据（2026-12-14 线上缺陷回归）。

缺陷：导出中心/日志页的「下载」是浏览器原生导航（<a href target=_blank>），
会话 token 存在 sessionStorage、只经 Authorization 头发送，而**导航请求不带自定义头**
→ 直接点下载必然 401 `{"detail":"未登录或凭证缺失，请先登录"}`。
任务与文件本身是健康的（status=success、文件在盘、未过期）。

修法：POST /{id}/download-ticket（带 Bearer）换一次性短效票据 →
GET /{id}/download?ticket=... 走浏览器原生流式下载。

跑法（QA MySQL，禁止 SQLite）::

    SCRM_TEST_DATABASE_URL='mysql+pymysql://...' \
    /opt/apps/wecom-admin/venv/bin/python tests/qa_export_download_ticket.py

注意：必须加 `if __name__ == "__main__"` 保护——engine 走 multiprocessing spawn。
"""
import base64
import os
import sys
import time
from datetime import datetime, timedelta

# 必须先把项目根加入 sys.path，否则 `import tests._qa_db_hook` 找不到包
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)

# 票据签名走 KEK 派生；QA 环境若未注入则临时生成一把（仅本进程，不落盘）
if not os.getenv("SCRM_KEK"):
    os.environ["SCRM_KEK"] = base64.b64encode(os.urandom(32)).decode("ascii")

import tests._qa_db_hook  # noqa: F401,E402  必须在 import app 之前

from fastapi import HTTPException  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.exports import ticket as ticket_mod  # noqa: E402
from app.models import SystemUser, WeComExportTask  # noqa: E402
from app.rbac import LoginUser  # noqa: E402
from app.routers import exports as ex  # noqa: E402

PASS = 0
FAIL = 0
FAILED_NAMES = []

CSV_PATH = "/tmp/qa_dl_ticket.csv"
CSV_BODY = "客户昵称,流失日期\n张三,2026-12-07\n"


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}  {detail}")
    else:
        FAIL += 1
        FAILED_NAMES.append(name)
        print(f"  [FAIL] {name}  {detail}")


def mk_task(db, *, user_id, username, status="success", file_path=CSV_PATH, deleted=0):
    now = datetime.now()
    t = WeComExportTask(
        user_id=user_id, username=username, export_type="loss_detail", params="{}",
        status=status, total=1, processed=1,
        file_path=file_path, file_name="客户流失明细_2026-12-07~2026-12-13.csv",
        file_size=len(CSV_BODY.encode("utf-8")),
        deleted=deleted,
        create_time=now - timedelta(minutes=5),
        start_time=now - timedelta(minutes=5),
        end_time=now - timedelta(minutes=4),
        expire_time=now + timedelta(hours=24),
        creator=username, updater=username,
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    return t


def cleanup(db):
    db.query(WeComExportTask).filter(
        WeComExportTask.username.in_(("qa_dl_a", "qa_dl_b"))
    ).delete(synchronize_session=False)
    db.query(SystemUser).filter(
        SystemUser.username.in_(("qa_dl_a", "qa_dl_b"))
    ).delete(synchronize_session=False)
    db.commit()
    if os.path.exists(CSV_PATH):
        os.remove(CSV_PATH)


def ensure_user(db, username, uid_hint):
    """取（或造）一个 QA 用户，返回 id。"""
    from sqlalchemy import select

    u = db.execute(select(SystemUser).where(SystemUser.username == username)).scalar_one_or_none()
    if u is None:
        from app.security import hash_password

        u = SystemUser(
            username=username, password_hash=hash_password("Qa@20261214"),
            role="admin", status=1, deleted=0, remark="QA 下载票据",
        )
        db.add(u)
        db.commit()
        db.refresh(u)
    return u.id


def login_of(uid, username, perms=frozenset()):
    return LoginUser(
        user_id=uid, username=username, role="admin", role_name="QA",
        data_scope="ALL", perms=perms,
    )


def part_ticket_unit():
    print("\n=== A. 票据模块（纯逻辑） ===")
    ticket_mod.reset_used_for_test()

    t = ticket_mod.issue(user_id=7, task_id=18)
    check("票据仅含 URL 安全字符", all(c.isalnum() or c == "." for c in t), t[:40] + "…")
    check("正常校验返回 user_id", ticket_mod.verify(t, 18) == 7)

    try:
        ticket_mod.verify(t, 18)
        check("一次性：同一票据第二次使用应失败", False, "竟然通过了")
    except ticket_mod.TicketError as exc:
        check("一次性：同一票据第二次使用被拒", True, str(exc))

    t2 = ticket_mod.issue(user_id=7, task_id=18)
    check("新票据仍可用（一次性只作废旧票据）", ticket_mod.verify(t2, 18) == 7)

    t3 = ticket_mod.issue(user_id=7, task_id=18)
    try:
        ticket_mod.verify(t3, 19)
        check("任务不匹配应失败", False, "竟然通过了")
    except ticket_mod.TicketError as exc:
        check("任务不匹配被拒（且不消费票据）", True, str(exc))
    check("任务不匹配后原票据仍可用", ticket_mod.verify(t3, 18) == 7)

    t4 = ticket_mod.issue(user_id=7, task_id=18)
    tampered = t4[:-1] + ("0" if t4[-1] != "0" else "1")
    try:
        ticket_mod.verify(tampered, 18)
        check("签名篡改应失败", False, "竟然通过了")
    except ticket_mod.TicketError as exc:
        check("签名篡改被拒", True, str(exc))

    t5 = ticket_mod.issue(user_id=7, task_id=18, ttl=1)
    time.sleep(1.3)
    try:
        ticket_mod.verify(t5, 18)
        check("过期票据应失败", False, "竟然通过了")
    except ticket_mod.TicketError as exc:
        check("过期票据被拒", True, str(exc))

    for bad in ("", "abc", "1.2.3.4", "1.2.3.4.5.6"):
        try:
            ticket_mod.verify(bad, 18)
            check(f"非法票据应失败：{bad!r}", False, "竟然通过了")
        except ticket_mod.TicketError:
            check(f"非法票据被拒：{bad!r}", True)


def part_route():
    print("\n=== B. 下载端点（直调路由函数） ===")
    with SessionLocal() as db:
        cleanup(db)
    with open(CSV_PATH, "w", encoding="utf-8") as f:
        f.write(CSV_BODY)

    with SessionLocal() as db:
        uid_a = ensure_user(db, "qa_dl_a", 1)
        uid_b = ensure_user(db, "qa_dl_b", 2)
        task = mk_task(db, user_id=uid_a, username="qa_dl_a")
        tid = task.id
        login_a = login_of(uid_a, "qa_dl_a", perms=frozenset({"wecom:export:log"}))

        # 1) 无票据 + 无 Authorization → 必须 401（这就是线上缺陷的原始表现）
        print("\n[1] 无凭证 → 401（回归：原行为不变）")
        try:
            ex.download_export(task_id=tid, ticket=None, authorization=None, db=db)
            check("应抛 401", False, "竟然返回了响应")
        except HTTPException as exc:
            check("状态码=401", exc.status_code == 401, f"实际={exc.status_code}")

        # 2) 换票
        print("\n[2] POST /download-ticket → 票据 + url")
        r = ex.create_download_ticket(task_id=tid, login=login_a, db=db)
        check("返回 ticket", bool(r.get("ticket")), str(r.get("ticket"))[:24] + "…")
        check("url 指向 download?ticket=", "/download?ticket=" in (r.get("url") or ""), r.get("url"))
        check("expires_in 为正", int(r.get("expires_in") or 0) > 0, str(r.get("expires_in")))

        # 3) 用票据下载
        print("\n[3] GET /download?ticket= → 200 + 文件流")
        resp = ex.download_export(task_id=tid, ticket=r["ticket"], authorization=None, db=db)
        check("返回 FileResponse", resp.__class__.__name__ == "FileResponse",
              resp.__class__.__name__)
        check("path 指向真实文件", os.path.exists(resp.path), resp.path)
        cd = resp.headers.get("content-disposition", "")
        check("Content-Disposition 为 attachment + RFC5987", "attachment" in cd and "filename*=UTF-8''" in cd, cd[:80])
        check("Cache-Control: no-store", resp.headers.get("cache-control") == "no-store")

        # 4) 重放
        print("\n[4] 同一票据重放 → 403")
        try:
            ex.download_export(task_id=tid, ticket=r["ticket"], authorization=None, db=db)
            check("重放应 403", False, "竟然通过了")
        except HTTPException as exc:
            check("状态码=403", exc.status_code == 403, f"实际={exc.status_code}")
            check("文案不泄露票据细节", "签名" not in str(exc.detail) and "nonce" not in str(exc.detail),
                  str(exc.detail))

        # 5) 票据换任务号
        print("\n[5] 票据用于别的任务 → 403")
        task2 = mk_task(db, user_id=uid_a, username="qa_dl_a")
        r2 = ex.create_download_ticket(task_id=task2.id, login=login_a, db=db)
        try:
            ex.download_export(task_id=tid, ticket=r2["ticket"], authorization=None, db=db)
            check("跨任务应 403", False, "竟然通过了")
        except HTTPException as exc:
            check("状态码=403", exc.status_code == 403, f"实际={exc.status_code}")

        # 6) 越权：他人票据下载本人任务 → 404（不泄露存在性）
        print("\n[6] 他人票据下载我的任务 → 404（防枚举）")
        # 正常路径下 B 根本换不到 A 的票（换票端点已 404）；这里直接用签名器伪造一张
        # 「签名合法但归属他人」的票据，验证第二道归属校验仍然拦住（纵深防御）。
        # 注：票据只还原身份，权限仍按库内角色现算——admin 角色自带 wecom:export:log，
        # 管理员下载他人任务属既有设计；此处把「是否可看全员」强制为 False，
        # 专测「无日志权限者 + 合法票据」仍被归属校验拦下。
        orig_can_see_all = ex._can_see_all
        ex._can_see_all = lambda login: False
        try:
            r3 = ticket_mod.issue(uid_b, tid)
            try:
                ex.download_export(task_id=tid, ticket=r3, authorization=None, db=db)
                check("越权应 404", False, "竟然通过了")
            except HTTPException as exc:
                check("状态码=404", exc.status_code == 404, f"实际={exc.status_code}")
                check("文案不泄露归属语义", "权限" not in str(exc.detail), str(exc.detail))
        finally:
            ex._can_see_all = orig_can_see_all

        # 6a) 同一张票据在「有导出日志权限」时放行（管理员既有设计，回归不变）
        print("\n[6a] 管理员（有 wecom:export:log）下载他人任务 → 放行（既有设计）")
        r3b = ticket_mod.issue(uid_b, tid)
        resp_admin = ex.download_export(task_id=tid, ticket=r3b, authorization=None, db=db)
        check("管理员票据下载成功", os.path.exists(resp_admin.path), resp_admin.path)

        # 6b) B 给自己的任务换票 → 200（回归：换票端点本身正常）
        print("\n[6b] 任务归属者换票 → 正常")
        login_b = login_of(uid_b, "qa_dl_b", perms=frozenset())
        task_b = mk_task(db, user_id=uid_b, username="qa_dl_b")
        rb = ex.create_download_ticket(task_id=task_b.id, login=login_b, db=db)
        resp_b = ex.download_export(task_id=task_b.id, ticket=rb["ticket"],
                                    authorization=None, db=db)
        check("B 下载自己的任务成功", os.path.exists(resp_b.path), resp_b.path)

        # 7) 票据用户已停用 → 401
        print("\n[7] 票据对应账号被停用 → 401")
        r4 = ticket_mod.issue(uid_b, task2.id)
        ub = db.get(SystemUser, uid_b)
        ub.status = 0
        db.commit()
        try:
            ex.download_export(task_id=task2.id, ticket=r4, authorization=None, db=db)
            check("停用账号应 401", False, "竟然通过了")
        except HTTPException as exc:
            check("状态码=401", exc.status_code == 401, f"实际={exc.status_code}")
        ub.status = 1
        db.commit()

        # 8) 非 success 状态不得换票
        print("\n[8] 非 success 任务换票 → 409/410")
        t_fail = mk_task(db, user_id=uid_a, username="qa_dl_a", status="failed", file_path=None)
        try:
            ex.create_download_ticket(task_id=t_fail.id, login=login_a, db=db)
            check("failed 应 409", False, "竟然通过了")
        except HTTPException as exc:
            check("状态码=409", exc.status_code == 409, f"实际={exc.status_code}")
        t_exp = mk_task(db, user_id=uid_a, username="qa_dl_a", status="expired", file_path=None)
        try:
            ex.create_download_ticket(task_id=t_exp.id, login=login_a, db=db)
            check("expired 应 410", False, "竟然通过了")
        except HTTPException as exc:
            check("状态码=410", exc.status_code == 410, f"实际={exc.status_code}")

        # 9) 软删任务 → 404
        print("\n[9] 软删任务换票 → 404")
        t_del = mk_task(db, user_id=uid_a, username="qa_dl_a", deleted=1)
        try:
            ex.create_download_ticket(task_id=t_del.id, login=login_a, db=db)
            check("软删应 404", False, "竟然通过了")
        except HTTPException as exc:
            check("状态码=404", exc.status_code == 404, f"实际={exc.status_code}")

        cleanup(db)


def part_frontend():
    print("\n=== C. 前端不得再出现裸下载链接 ===")
    for name in ("export-center.js", "export-log.js"):
        p = os.path.join(_PROJECT_DIR, "static", "js", name)
        src = open(p, encoding="utf-8").read()
        check(f"{name} 无裸 /download 链接",
              '/download" target="_blank"' not in src and "'/download'" not in src)
        check(f"{name} 有换票下载函数",
              ("exportDownload(" in src) or ("exlogDownload(" in src))
        check(f"{name} 调用 download-ticket",
              "download-ticket" in src)


def main():
    print("=" * 74)
    print("导出下载票据 QA 冒烟")
    print("=" * 74)
    print(f"票据 TTL 默认 = {ticket_mod.TICKET_TTL_SECONDS}s")
    part_ticket_unit()
    part_route()
    part_frontend()
    print("\n" + "=" * 74)
    print(f"结果：PASS={PASS}  FAIL={FAIL}")
    if FAILED_NAMES:
        print("失败项：")
        for nm in FAILED_NAMES:
            print("  -", nm)
    print("=" * 74)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
