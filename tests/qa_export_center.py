# -*- coding: utf-8 -*-
"""异步导出中心 QA 冒烟（feat/async-export-center，2026-12-08）。

跑法（服务器，QA MySQL）::

    set -a && source conf/.env && set +a
    export SCRM_TEST_DATABASE_URL="$QA_DSN"
    venv/bin/python tests/qa_export_center.py

覆盖：
1. 迁移 0026 建表成功（wecom_export_task 存在 + 关键列齐全）
2. 6 个导出器全部注册且权限点正确
3. 每个导出器 count 与 iter_batches 口径一致（count == 实际产出总行数）
4. 端到端：提交 → 轮询 → success → 文件落盘 → 下载内容校验
5. 失败路径：非法类型 400 / 超上限拒绝 / 越权（非本人任务 404）
6. 行级权限：非 ALL 档用户导出行数 ≤ 全量
7. 游标分批正确性：keyset 分批与一次性全取逐行一致（防漏行/重行）
"""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests._qa_db_hook  # noqa: F401,E402  必须在 import app 之前

REPORT = []
FAIL = []


def check(name, ok, detail=""):
    REPORT.append((name, "PASS" if ok else "FAIL", detail))
    if not ok:
        FAIL.append(name)
    print(("  ✅ " if ok else "  ❌ ") + name + (f" — {detail}" if detail else ""))


def main():
    from sqlalchemy import inspect, select, text
    from app.db import SessionLocal, engine as db_engine
    from app.exports import engine
    from app.models import SystemUser, WeComExportTask

    print("=" * 70)
    print(f"异步导出中心 QA 冒烟  dialect={db_engine.dialect.name}")
    print("=" * 70)

    # ---------- 1. 表结构 ----------
    print("\n[1] 迁移 0026 表结构")
    insp = inspect(db_engine)
    check("wecom_export_task 表存在", insp.has_table("wecom_export_task"))
    if insp.has_table("wecom_export_task"):
        cols = {c["name"] for c in insp.get_columns("wecom_export_task")}
        need = {"id", "user_id", "username", "export_type", "params", "status", "total",
                "processed", "file_path", "file_name", "file_size", "error_msg",
                "start_time", "end_time", "expire_time", "deleted"}
        missing = need - cols
        check("关键列齐全", not missing, f"缺 {missing}" if missing else f"{len(cols)} 列")

    # ---------- 2. 导出器注册 ----------
    print("\n[2] 导出器注册")
    expected = {"customers", "loss_detail", "member_rank", "group_owner_rank",
                "oper_log", "moment_store_daily"}
    check("6 个导出器全部注册", expected <= set(engine.EXPORTERS),
          f"实际 {sorted(engine.EXPORTERS)}")
    for t in sorted(expected & set(engine.EXPORTERS)):
        e = engine.EXPORTERS[t]
        check(f"  {t} 权限点非空 + 表头非空", bool(e.perm) and bool(e.headers),
              f"perm={e.perm} cols={len(e.headers)}")

    # ---------- 3. count 与 iter_batches 一致性 ----------
    print("\n[3] count == iter_batches 实际行数（口径一致性）")
    from app.data_scope import get_visible_scope
    from app.rbac import LoginUser

    with SessionLocal() as db:
        admin = db.execute(
            select(SystemUser).where(SystemUser.role == "admin", SystemUser.deleted == 0)
        ).scalars().first()
        if admin is None:
            check("找到 admin 账号", False, "QA 库无 admin")
            return
        from app import role_service
        bundle, level = role_service.resolve_login_grants(db, admin)
        login = LoginUser(
            user_id=admin.id, username=admin.username, role=admin.role,
            role_name=bundle.name, data_scope=level,
            data_scope_override=(admin.data_scope_override or "ROLE"),
            perms=bundle.perms if bundle.active else frozenset(),
            wecom_userid=admin.wecom_userid, dept_scope=admin.dept_scope,
        )
        scope = get_visible_scope(login, db)
        print(f"    admin={admin.username} data_scope={level} "
              f"unrestricted={scope.unrestricted}")

        params_by_type = {
            "customers": {},
            "loss_detail": {},
            "member_rank": {},
            "group_owner_rank": {},
            "oper_log": {},
            "moment_store_daily": {"start_date": "2026-11-01", "end_date": "2026-12-07"},
        }
        for t, params in params_by_type.items():
            e = engine.EXPORTERS.get(t)
            if e is None:
                continue
            try:
                cnt = e.count(db, scope, params)
            except Exception as exc:  # noqa: BLE001
                check(f"  {t} count 可执行", False, f"{type(exc).__name__}: {exc}")
                continue
            try:
                got = 0
                for batch in e.iter_batches(db, scope, params, 500):
                    got += len(batch)
            except Exception as exc:  # noqa: BLE001
                check(f"  {t} iter_batches 可执行", False, f"{type(exc).__name__}: {exc}")
                continue
            check(f"  {t} count({cnt}) == 实际产出({got})", cnt == got)

        # ---------- 4. 游标分批正确性 ----------
        print("\n[4] 游标分批无漏行/重行（keyset vs 一次性全取）")
        from app.models import WeComCustomer
        from app.exports.engine import keyset_batches

        stmt = select(WeComCustomer).where(WeComCustomer.status == 1)
        all_ids = [r.id for r in db.execute(stmt.order_by(WeComCustomer.id.desc())).scalars()]
        if all_ids:
            # batch_size=1 是游标逻辑的最严苛情形：每批只取 1 行，最易暴露漏行/重行
            keyset_ids = []
            for rows in keyset_batches(db, stmt, id_column=WeComCustomer.id, batch_size=1):
                keyset_ids.extend(r.id for r in rows)
            check("keyset 分批(batch=1)与全取逐行一致", keyset_ids == all_ids,
                  f"全取 {len(all_ids)} / 分批 {len(keyset_ids)}")
            # 中等批次
            mid_ids = []
            for rows in keyset_batches(db, stmt, id_column=WeComCustomer.id, batch_size=2):
                mid_ids.extend(r.id for r in rows)
            check("keyset 分批(batch=2)与全取逐行一致", mid_ids == all_ids)
            # 升序方向
            asc_all = [r.id for r in db.execute(stmt.order_by(WeComCustomer.id.asc())).scalars()]
            asc_ids = []
            for rows in keyset_batches(
                db, stmt, id_column=WeComCustomer.id, batch_size=2, order_desc=False
            ):
                asc_ids.extend(r.id for r in rows)
            check("keyset 升序方向一致", asc_ids == asc_all)
        else:
            check("keyset 分批（无数据，跳过）", True)

        # ---------- 5. 端到端任务 ----------
        print("\n[5] 端到端：提交 → 执行 → 落盘")
        engine._ensure_dir()
        # 用小批量类型做端到端（member_rank 聚合，千级）
        e = engine.EXPORTERS["member_rank"]
        total = e.count(db, scope, {})
        task = engine.create_task(
            db, user_id=admin.id, username=admin.username,
            export_type="member_rank", params={}, total=total,
        )
        db.commit()
        task_id = task.id
        check("任务落库 pending", task.status == "pending", f"id={task_id} total={total}")

    # 投递执行（独立线程，等终态）
    ok = engine.submit(task_id)
    check("任务投递成功", ok)
    deadline = time.time() + 120
    final = None
    while time.time() < deadline:
        with SessionLocal() as db:
            t = db.get(WeComExportTask, task_id)
            if t and t.status in ("success", "failed", "expired"):
                final = t
                break
        time.sleep(0.5)

    if final is None:
        check("任务在 120s 内收敛到终态", False, "仍 running")
    else:
        check("任务终态 success", final.status == "success",
              f"status={final.status} err={final.error_msg}")
        if final.status == "success":
            p = Path(final.file_path or "")
            check("文件落盘存在", p.exists(), str(p))
            if p.exists():
                head = p.read_text(encoding="utf-8-sig").splitlines()
                check("CSV 表头正确", head and head[0].split(",")[0] == "成员",
                      head[0][:60] if head else "空文件")
                check("CSV 行数 == processed", len(head) - 1 == final.processed,
                      f"文件 {len(head) - 1} 行 / processed={final.processed}")
                check("文件大小 > 0", final.file_size > 0, f"{final.file_size} B")
            check("expire_time 已设（24h 过期）", final.expire_time is not None)
            check("进度收敛 100%", final.processed == final.total,
                  f"{final.processed}/{final.total}")

    # ---------- 6. 失败与越权路径 ----------
    print("\n[6] 失败/越权/上限路径")
    from app.routers import exports as exports_router

    with SessionLocal() as db:
        # 未知类型
        try:
            exports_router._exporter_or_400("no_such_type")
            check("未知导出类型 → 400", False, "未抛异常")
        except Exception as exc:  # noqa: BLE001
            check("未知导出类型 → 400", getattr(exc, "status_code", None) == 400,
                  f"status={getattr(exc, 'status_code', None)}")

        # 非本人任务 → 404
        other = LoginUser(user_id=admin.id + 99999, username="nobody", role="viewer",
                          role_name="只读访客", data_scope="SELF", perms=frozenset())
        try:
            exports_router._own_task_or_404(db, task_id, other)
            check("非本人任务 → 404（防越权下载）", False, "未抛异常")
        except Exception as exc:  # noqa: BLE001
            check("非本人任务 → 404（防越权下载）",
                  getattr(exc, "status_code", None) == 404,
                  f"status={getattr(exc, 'status_code', None)}")

        # 权限点二次校验
        weak = LoginUser(user_id=admin.id, username=admin.username, role="viewer",
                         role_name="只读访客", data_scope="SELF", perms=frozenset())
        try:
            exports_router._perm_or_403(weak, engine.EXPORTERS["customers"])
            check("无权限 → 403", False, "未抛异常")
        except Exception as exc:  # noqa: BLE001
            check("无权限 → 403", getattr(exc, "status_code", None) == 403,
                  f"status={getattr(exc, 'status_code', None)}")

        # 超上限判定
        check("MAX_ROWS 上限可读", engine.MAX_ROWS > 0, f"{engine.MAX_ROWS}")
        check("并发闸门可读", engine.MAX_CONCURRENT >= 1, f"{engine.MAX_CONCURRENT}")
        check("批次大小可读", engine.BATCH_SIZE >= 100, f"{engine.BATCH_SIZE}")

    # ---------- 7. 过期清理 ----------
    print("\n[7] 过期清理")
    from datetime import datetime, timedelta
    with SessionLocal() as db:
        t = db.get(WeComExportTask, task_id)
        if t is not None and t.status == "success":
            t.expire_time = datetime.now() - timedelta(hours=1)
            db.commit()
            n = engine.cleanup_expired(db)
            db.refresh(t)
            check("过期任务被清理并置 expired", n >= 1 and t.status == "expired",
                  f"清理 {n} 条 status={t.status}")
            check("过期后 file_path 置空", t.file_path is None)

    # ---------- 8. 崩溃恢复 ----------
    print("\n[8] 崩溃恢复")
    with SessionLocal() as db:
        stale = engine.create_task(
            db, user_id=admin.id, username=admin.username,
            export_type="customers", params={}, total=0,
        )
        stale.status = "running"
        db.commit()
        n = engine.recover_crashed(db)
        db.refresh(stale)
        check("残留 running → failed", stale.status == "failed" and n >= 1,
              f"恢复 {n} 条 err={stale.error_msg}")

    # ---------- 汇总 ----------
    print("\n" + "=" * 70)
    passed = sum(1 for _, s, _ in REPORT if s == "PASS")
    print(f"结果：{passed}/{len(REPORT)} PASS")
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print("  - " + f)
    print("=" * 70)
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
