#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""QA 库迁移 + 导出中心/日志功能冒烟（feat/export-log-and-perf）。"""
import os
import subprocess
import sys
import time

QA_DSN = "mysql+pymysql://wecom_admin:f7e17aa630f6467bfd6fef4e9f307068@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4"
os.environ["DATABASE_URL"] = QA_DSN
# 必须指向**本项目根**，不能写死某个副本的绝对路径——否则在任何目录下跑都会加载
# 别的副本代码，测出来的 PASS 是假绿灯（2026-12-08 实证：原写死
# /tmp/msd_qa/wecom-admin-export，导致 QA 回归根本没测到当前代码）。
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}  {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def main():
    print("=" * 74)
    print("导出日志 + 性能改造 QA 冒烟")
    print("=" * 74)

    # ---------- 1. 迁移 ----------
    print("\n[1] alembic upgrade head")
    r = subprocess.run(
        ["/opt/apps/wecom-admin/venv/bin/python", "-m", "alembic", "upgrade", "head"],
        cwd=_PROJECT_DIR, capture_output=True, text=True,
    )
    print("  " + (r.stdout or r.stderr).strip().replace("\n", "\n  ")[-400:])
    check("迁移执行成功", r.returncode == 0, f"rc={r.returncode}")

    from sqlalchemy import create_engine, text

    e = create_engine(QA_DSN)
    with e.connect() as c:
        ver = c.execute(text("SELECT version_num FROM alembic_version")).scalar()
        cols = [x[0] for x in c.execute(text("SHOW COLUMNS FROM wecom_export_task")).all()]
        idx = sorted({x[2] for x in c.execute(text("SHOW INDEX FROM wecom_export_task")).all()})
    check("alembic 版本 = 0027", ver == "0027", f"实际 {ver}")
    for col in ("duration_ms", "result_summary", "client_ip"):
        check(f"新列 {col} 存在", col in cols)
    for ix in ("idx_export_create_time", "idx_export_username"):
        check(f"新索引 {ix} 存在", ix in idx)

    # ---------- 2. 权限点 ----------
    print("\n[2] 权限点注册")
    from app.rbac import ALL_PERMS, PERM_EXPORT_LOG_READ, PERM_GROUPS, ROLE_ADMIN, ROLE_OPS_MANAGER
    check("PERM_EXPORT_LOG_READ 在 ALL_PERMS", PERM_EXPORT_LOG_READ in ALL_PERMS)
    cat = [p for g, ps in PERM_GROUPS for p, _ in ps]
    check("PERM_EXPORT_LOG_READ 在权限目录", PERM_EXPORT_LOG_READ in cat)
    from app.rbac import ROLE_PERMS
    check("admin 拥有该权限", PERM_EXPORT_LOG_READ in ROLE_PERMS[ROLE_ADMIN])
    check("ops_manager 拥有该权限", PERM_EXPORT_LOG_READ in ROLE_PERMS[ROLE_OPS_MANAGER])
    from app.rbac import ROLE_STORE_LEADER
    check("store_leader 无该权限（仅看本人）", PERM_EXPORT_LOG_READ not in ROLE_PERMS[ROLE_STORE_LEADER])

    # ---------- 3. 引擎/导出器 ----------
    print("\n[3] 引擎与导出器")
    from app.exports import engine
    from app.exports import exporters  # noqa: F401  触发注册
    check("6 个导出器已注册", len(engine.EXPORTERS) == 6, str(sorted(engine.EXPORTERS)))
    cust = engine.get_exporter("customers")
    check("customers 已挂 write_shards", cust.write_shards is not None)
    check("BATCH_SIZE 默认 5000", engine.BATCH_SIZE == 5000, str(engine.BATCH_SIZE))
    check("PROGRESS_MIN_INTERVAL 默认 1.0", abs(engine.PROGRESS_MIN_INTERVAL - 1.0) < 1e-6)

    from app.exports.fastrows import WORKERS
    check("WORKERS 默认 4", WORKERS == 4, str(WORKERS))

    # ---------- 4. 端到端：提交 → 分片导出 → 下载 ----------
    print("\n[4] 端到端导出（QA 库）")
    from app import role_service
    from app.data_scope import get_visible_scope
    from app.db import SessionLocal
    from app.models import SystemUser, WeComExportTask
    from app.rbac import LoginUser

    with SessionLocal() as db:
        user = db.get(SystemUser, 1)
        bundle, lvl = role_service.resolve_login_grants(db, user)
        login = LoginUser(
            user_id=user.id, username=user.username, role=user.role,
            role_name=bundle.name, data_scope=lvl,
            data_scope_override=(user.data_scope_override or "ROLE"),
            perms=bundle.perms if bundle.active else frozenset(),
            wecom_userid=user.wecom_userid, dept_scope=user.dept_scope,
        )
        scope = get_visible_scope(login, db)
        total = int(cust.count(db, scope, {}) or 0)
        check("QA 客户数 > 0", total > 0, f"{total:,}")
        task = engine.create_task(
            db, user_id=user.id, username=user.username,
            export_type="customers", params={}, total=total, client_ip="127.0.0.1",
        )
        db.commit()
        tid = task.id

    ok = engine.submit(tid)
    check("任务投递成功", ok)
    deadline = time.time() + 300
    while time.time() < deadline:
        with SessionLocal() as db:
            t = db.get(WeComExportTask, tid)
            if t.status in ("success", "failed", "expired"):
                break
        time.sleep(1)
    with SessionLocal() as db:
        t = db.get(WeComExportTask, tid)
        status, err = t.status, t.error_msg
        dur, summ, rows = t.duration_ms, t.result_summary, t.processed
        fpath, fsize, ip = t.file_path, t.file_size, t.client_ip
        st, et = t.start_time, t.end_time
    check("任务终态 success", status == "success", f"status={status} err={err}")
    check("落盘行数 = total", rows == total, f"{rows:,} vs {total:,}")
    check("duration_ms 已记录", dur is not None and dur > 0, f"{dur} ms")
    check("result_summary 已记录", bool(summ), str(summ))
    check("client_ip 已记录", ip == "127.0.0.1", str(ip))
    check("start/end_time 已记录", st is not None and et is not None)
    check("file_size > 0", fsize > 0, f"{fsize:,} B")

    # 文件内容校验：BOM 只有一次、表头正确、行数正确
    if fpath and os.path.exists(fpath):
        import csv as _csv
        raw = open(fpath, "rb").read(4)
        check("文件以 BOM 开头", raw.startswith(b"\xef\xbb\xbf"), repr(raw))
        with open(fpath, "r", encoding="utf-8-sig", newline="") as f:
            allrows = list(_csv.reader(f))
        check("表头正确", allrows[0] == cust.headers, str(allrows[0][:3]))
        check("数据行数 = total", len(allrows) - 1 == total, f"{len(allrows)-1:,} vs {total:,}")
        bom_in_data = sum(1 for r in allrows[1:] if r and r[0].startswith("\ufeff"))
        check("数据行无残留 BOM", bom_in_data == 0, f"{bom_in_data} 行带 BOM")
        ncol = len(cust.headers)
        bad = [i for i, r in enumerate(allrows[1:2000]) if len(r) != ncol]
        check("列数一致（抽查 2000 行）", not bad, f"异常行 {bad[:5]}")
    else:
        check("文件存在", False, str(fpath))

    # ---------- 5. 日志 API（直接调函数，绕过 HTTP） ----------
    print("\n[5] 导出日志 API")
    from app.routers import exports as ex
    from app.models import SystemUser as SU

    with SessionLocal() as db:
        u = db.get(SU, 1)
        b, lv = role_service.resolve_login_grants(db, u)
        admin = LoginUser(
            user_id=u.id, username=u.username, role=u.role, role_name=b.name,
            data_scope=lv, data_scope_override=(u.data_scope_override or "ROLE"),
            perms=b.perms if b.active else frozenset(),
            wecom_userid=u.wecom_userid, dept_scope=u.dept_scope,
        )
        # 非管理员：perms 去掉导出日志权限
        limited = LoginUser(
            user_id=u.id, username=u.username, role=u.role, role_name=b.name,
            data_scope=lv, data_scope_override=(u.data_scope_override or "ROLE"),
            perms=frozenset(p for p in admin.perms if p != ex.PERM_EXPORT_LOG_READ),
            wecom_userid=u.wecom_userid, dept_scope=u.dept_scope,
        )

        r = ex.list_export_logs(page=1, page_size=20, start=None, end=None,
                                status=None, username=None, export_type=None,
                                login=admin, db=db)
        check("日志列表返回", r.total >= 1, f"total={r.total}")
        check("管理员 scoped_all=True", r.scoped_all is True)
        it = r.items[0]
        check("item 含操作人", bool(it.username), it.username)
        check("item 含耗时", it.duration_ms is not None, str(it.duration_ms))
        check("item 含结果摘要", bool(it.result_summary), str(it.result_summary))
        check("item 含参数", isinstance(it.params, dict))

        r2 = ex.list_export_logs(page=1, page_size=20, start=None, end=None,
                                 status="success", username=None, export_type=None,
                                 login=admin, db=db)
        check("按状态筛选 success", all(i.status == "success" for i in r2.items))

        r3 = ex.list_export_logs(page=1, page_size=20, start=None, end=None,
                                 status=None, username=u.username, export_type=None,
                                 login=admin, db=db)
        check("按操作人筛选", all(u.username in i.username for i in r3.items), f"{r3.total} 条")

        # 越权断言：建一条「他人」任务，验证无日志权限者看不到（即使传其 username）
        other = engine.create_task(
            db, user_id=9999, username="other_user_xyz",
            export_type="customers", params={}, total=0,
        )
        db.commit()
        other_id = other.id

        r4 = ex.list_export_logs(page=1, page_size=100, start=None, end=None,
                                 status=None, username="other_user_xyz",
                                 export_type=None, login=limited, db=db)
        leaked = [i.id for i in r4.items if i.id == other_id]
        check("无权限者传他人 username 看不到他人任务",
              r4.scoped_all is False and not leaked,
              f"total={r4.total} leaked={leaked}")

        r5 = ex.list_export_logs(page=1, page_size=100, start=None, end=None,
                                 status=None, username="other_user_xyz",
                                 export_type=None, login=admin, db=db)
        check("管理员按操作人可查到他人任务",
              any(i.id == other_id for i in r5.items), f"total={r5.total}")

        s = ex.export_log_summary(start=None, end=None, status=None,
                                  username=None, export_type=None, login=admin, db=db)
        check("统计卡片 total>=1", s.total >= 1, f"total={s.total}")
        check("统计 success>=1", s.success >= 1, f"success={s.success}")
        check("统计 avg_duration 有值", s.avg_duration_ms is not None, str(s.avg_duration_ms))

        # 越权：limited 用户按 task_id 访问他人任务 → 404
        try:
            ex._own_task_or_404(db, other_id, limited)
            check("越权访问他人任务被拒", False, "未抛异常")
        except Exception as exc:
            check("越权访问他人任务被拒", getattr(exc, "status_code", 0) == 404,
                  f"status={getattr(exc, 'status_code', None)}")
        # 管理员可访问他人任务
        try:
            got = ex._own_task_or_404(db, other_id, admin)
            check("管理员可访问他人任务", got.id == other_id)
        except Exception as exc:
            check("管理员可访问他人任务", False, f"{type(exc).__name__}")

    # ---------- 6. 失败留痕 ----------
    print("\n[6] 失败留痕（未知导出类型）")
    with SessionLocal() as db:
        t2 = engine.create_task(
            db, user_id=1, username="qa", export_type="customers",
            params={"store_dept_id": 99999999}, total=0,
        )
        db.commit()
        tid2 = t2.id
    engine.submit(tid2)
    deadline = time.time() + 120
    while time.time() < deadline:
        with SessionLocal() as db:
            t = db.get(WeComExportTask, tid2)
            if t.status in ("success", "failed"):
                break
        time.sleep(1)
    with SessionLocal() as db:
        t = db.get(WeComExportTask, tid2)
        st2, err2, summ2, dur2 = t.status, t.error_msg, t.result_summary, t.duration_ms
    check("恒空条件任务成功（0 行）", st2 == "success", f"status={st2} err={err2}")

    # 构造一个真失败：直接调 _fail
    with SessionLocal() as db:
        t3 = engine.create_task(db, user_id=1, username="qa",
                                export_type="customers", params={}, total=0)
        db.commit()
        engine._fail(db, t3, "模拟失败：测试错误信息落库")
        st3, err3, summ3, dur3 = t3.status, t3.error_msg, t3.result_summary, t3.duration_ms
    check("失败态 status=failed", st3 == "failed")
    check("失败态 error_msg 落库", "模拟失败" in (err3 or ""), str(err3))
    check("失败态 result_summary 落库", "失败" in (summ3 or ""), str(summ3))

    print("\n" + "=" * 74)
    print(f"结果：PASS {PASS} / FAIL {FAIL}")
    print("=" * 74)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
