#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""QA：导出任务删除后的产物泄漏回归（P2-1）+ 越权返回码口径（P2-2）+ 死代码（P3）。

背景（docs/QA_REPORT_2026-12-08.md）：
- **P2-1**：删运行中的任务 → deleted=1；后台线程跑完仍**无条件**回写 file_path +
  status=success；而 cleanup_expired 过滤条件含 deleted==0 → **文件永不回收**，
  日志页同样过滤 deleted=0，用户看不到也删不掉。
- **P2-2**：oper_log 处置端点对「记录存在但超出可见范围」返 403（全项目唯一一处），
  与 moments/customers/exports 的 404 防探测口径不一致，可被枚举 alert_id。
- **P3**：alert_board.py 本地 ALERTED_OPER_TYPES 副本被下一行 import 覆盖（死代码）。

跑法（QA MySQL，禁止 SQLite）::

    SCRM_TEST_DATABASE_URL='mysql+pymysql://...' \
    /opt/apps/wecom-admin/venv/bin/python tests/qa_export_deleted_leak.py

注意：必须加 `if __name__ == "__main__"` 保护——engine 走 multiprocessing spawn。
"""
import inspect
import os
import sys
from datetime import datetime, timedelta

# 必须先把项目根加入 sys.path，否则 `import tests._qa_db_hook` 找不到包
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)

import tests._qa_db_hook  # noqa: F401,E402  必须在 import app 之前

from app.db import SessionLocal  # noqa: E402
from app.exports import engine  # noqa: E402
from app.models import WeComExportTask  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {extra}")


def mk(db, *, username, status="success", deleted=0, expired=True, with_file=True,
       start_min_ago=60):
    """构造一条任务记录（可选落一个真实磁盘文件）。"""
    p = f"/tmp/qa_leak_{username}.csv" if with_file else None
    if p and not os.path.exists(p):
        with open(p, "w", encoding="utf-8") as f:
            f.write("a,b\n1,2\n")
    now = datetime.now()
    t = WeComExportTask(
        user_id=1, username=username, export_type="qa_fake", params="{}",
        status=status, total=1, processed=1,
        file_path=p, file_name="qa.csv", file_size=(8 if p else 0),
        deleted=deleted,
        expire_time=(now - timedelta(hours=1)) if expired else (now + timedelta(hours=1)),
        create_time=now - timedelta(minutes=start_min_ago),
        start_time=now - timedelta(minutes=start_min_ago),
        end_time=now - timedelta(minutes=start_min_ago - 1),
        creator=username, updater=username,
    )
    db.add(t)
    db.commit()
    return t, p


def cleanup(db, username):
    db.query(WeComExportTask).filter(WeComExportTask.username == username).delete()
    db.commit()
    p = f"/tmp/qa_leak_{username}.csv"
    if os.path.exists(p):
        os.remove(p)


# ---------------------------------------------------------------------------
# A. cleanup_expired 兜底：软删任务的过期产物也必须回收
# ---------------------------------------------------------------------------
def part_a():
    print("\n=== A. cleanup_expired 对 deleted=1 产物的兜底回收 ===")
    with SessionLocal() as db:
        # 1) 已软删 + success + 已过期 + 磁盘文件存在 → 必须回收
        print("\n[1] deleted=1 + success + 已过期 + 文件存在 → 应回收（P2-1 核心）")
        t, p = mk(db, username="qa_a1", deleted=1, expired=True)
        n = engine.cleanup_expired(db)
        db.refresh(t)
        check("cleanup_expired 返回 1", n == 1, f"n={n}")
        check("磁盘文件已删除", not os.path.exists(p), "文件仍在")
        check("file_path 已清空", t.file_path is None, repr(t.file_path))
        cleanup(db, "qa_a1")

        # 2) 回归：未软删的正常过期任务仍要被清理
        print("\n[2] 回归：deleted=0 + success + 已过期 → 仍应回收")
        t, p = mk(db, username="qa_a2", deleted=0, expired=True)
        n = engine.cleanup_expired(db)
        db.refresh(t)
        check("cleanup_expired 返回 1", n == 1, f"n={n}")
        check("status=expired", t.status == "expired", t.status)
        check("磁盘文件已删除", not os.path.exists(p), "文件仍在")
        cleanup(db, "qa_a2")

        # 3) 未过期的一条都不能碰（不论是否软删）
        print("\n[3] 未过期（deleted=1）→ 不应被动")
        t, p = mk(db, username="qa_a3", deleted=1, expired=False)
        n = engine.cleanup_expired(db)
        db.refresh(t)
        check("返回 0", n == 0, f"n={n}")
        check("status 仍为 success", t.status == "success", t.status)
        check("文件仍在", os.path.exists(p), "文件被误删")
        cleanup(db, "qa_a3")

        # 4) 非 success 终态不该被动
        print("\n[4] deleted=1 + failed → 不应被动")
        t, p = mk(db, username="qa_a4", status="failed", deleted=1, expired=True)
        n = engine.cleanup_expired(db)
        db.refresh(t)
        check("返回 0", n == 0, f"n={n}")
        check("status 仍为 failed", t.status == "failed", t.status)
        cleanup(db, "qa_a4")

        # 5) 已软删 + 无产物 → 不该报错、也不计数
        print("\n[5] deleted=1 + success + 已过期 + 无文件 → 返回 1 且不报错")
        t, p = mk(db, username="qa_a5", deleted=1, expired=True, with_file=False)
        n = engine.cleanup_expired(db)
        db.refresh(t)
        check("返回 1", n == 1, f"n={n}")
        check("status=expired", t.status == "expired", t.status)
        cleanup(db, "qa_a5")


# ---------------------------------------------------------------------------
# B. _run_task：运行中被删除的任务不得回写产物
# ---------------------------------------------------------------------------
class _FakeExporter:
    """最小导出器：只走非分片路径，产 2 行。

    ``delete_midway_id``：在取数过程中把该任务置 deleted=1，
    复现「导出进行到一半、用户在页面点删除」的真实泄漏路径。
    """

    export_type = "qa_fake"
    label = "QA假导出"
    headers = ["a", "b"]
    perm = "wecom:qa:fake"
    write_shards = None
    delete_midway_id = None

    @staticmethod
    def filename(params):
        return "qa_fake.csv"

    @staticmethod
    def count(db, scope, params):
        return 2

    @staticmethod
    def iter_batches(db, scope, params, batch_size):
        yield [["1", "2"]]
        # —— 模拟「导出进行到一半，用户在页面上点了删除」 ——
        if _FakeExporter.delete_midway_id is not None:
            with SessionLocal() as side:
                row = side.get(WeComExportTask, _FakeExporter.delete_midway_id)
                if row is not None:
                    row.deleted = 1
                    row.file_path = None
                    side.commit()
            _FakeExporter.delete_midway_id = None
        yield [["3", "4"]]


class _FakeLogin:
    perms = frozenset({"wecom:qa:fake"})


def part_b():
    print("\n=== B. _run_task 对运行中已删除任务的处理 ===")
    orig_get_exporter = engine.get_exporter
    orig_resolve = engine._resolve_scope
    engine.get_exporter = lambda t: _FakeExporter() if t == "qa_fake" else None
    engine._resolve_scope = lambda db, uid: (_FakeLogin(), object())
    try:
        with SessionLocal() as db:
            # 6) 任务在执行过程中被删除 → 不得回写 file_path/success，且产物必须清掉
            print("\n[6] 执行中途被删（deleted=1）→ 不回写产物、清理文件（P2-1 核心）")
            t = WeComExportTask(
                user_id=1, username="qa_b6", export_type="qa_fake", params="{}",
                status="pending", total=0, processed=0, deleted=0,
                create_time=datetime.now() - timedelta(minutes=1),
                creator="qa_b6", updater="qa_b6",
            )
            db.add(t)
            db.commit()
            tid = t.id
            _FakeExporter.delete_midway_id = tid

        engine._run_task(tid)

        with SessionLocal() as db:
            t = db.get(WeComExportTask, tid)
            check("任务已被标记删除", t.deleted == 1, repr(t.deleted))
            check("file_path 未回写", t.file_path is None, repr(t.file_path))
            check("file_size 未回写", not t.file_size, repr(t.file_size))
            check("status 未置 success", t.status != "success", t.status)
            # 2026-12-08 口径修正：软删任务必须落终态，否则永久停在 running
            check("status 已收敛为 failed（不得停在 running/pending）",
                  t.status == "failed", t.status)
            check("error_msg 说明已被删除", "删除" in (t.error_msg or ""), t.error_msg)
            check("end_time 已回写", t.end_time is not None, str(t.end_time))
            check("result_summary 已回写", bool(t.result_summary), str(t.result_summary))
            leftovers = [
                f for f in os.listdir(engine.EXPORT_DIR)
                if f.startswith(f"export_{tid}_")
            ] if engine.EXPORT_DIR.exists() else []
            check("磁盘无残留产物", not leftovers, f"残留={leftovers}")
            db.query(WeComExportTask).filter(WeComExportTask.username == "qa_b6").delete()
            db.commit()

            # 6b) 任务在开始执行前就已软删 → 不执行，但必须落终态（不得停在 pending）
            print("\n[6b] 执行前已软删（deleted=1, pending）→ 不执行 + 落终态")
            t6b = WeComExportTask(
                user_id=1, username="qa_b6b", export_type="qa_fake", params="{}",
                status="pending", total=0, processed=0, deleted=1,
                create_time=datetime.now() - timedelta(minutes=1),
                creator="qa_b6b", updater="qa_b6b",
            )
            db.add(t6b)
            db.commit()
            tid6b = t6b.id

        engine._run_task(tid6b)

        with SessionLocal() as db:
            t6b = db.get(WeComExportTask, tid6b)
            check("status=failed（非 pending）", t6b.status == "failed", t6b.status)
            check("未产出文件", not t6b.file_path, repr(t6b.file_path))
            check("error_msg 说明已删除", "删除" in (t6b.error_msg or ""), t6b.error_msg)
            db.query(WeComExportTask).filter(WeComExportTask.username == "qa_b6b").delete()
            db.commit()

        with SessionLocal() as db:
            print("\n[7] 回归：deleted=0 的正常任务 → 照旧 success 且文件落库")
            t2 = WeComExportTask(
                user_id=1, username="qa_b7", export_type="qa_fake", params="{}",
                status="pending", total=0, processed=0, deleted=0,
                create_time=datetime.now() - timedelta(minutes=1),
                creator="qa_b7", updater="qa_b7",
            )
            db.add(t2)
            db.commit()
            tid2 = t2.id

        engine._run_task(tid2)

        with SessionLocal() as db:
            t2 = db.get(WeComExportTask, tid2)
            check("status=success", t2.status == "success", t2.status)
            check("processed=2", t2.processed == 2, repr(t2.processed))
            check("file_path 已落库", bool(t2.file_path), repr(t2.file_path))
            check("文件真实存在", bool(t2.file_path) and os.path.exists(t2.file_path))
            if t2.file_path and os.path.exists(t2.file_path):
                os.remove(t2.file_path)
            db.query(WeComExportTask).filter(WeComExportTask.username == "qa_b7").delete()
            db.commit()
    finally:
        engine.get_exporter = orig_get_exporter
        engine._resolve_scope = orig_resolve


# ---------------------------------------------------------------------------
# C. P2-2：越权必须 404（防枚举），不得 403
# ---------------------------------------------------------------------------
def part_c():
    print("\n=== C. 越权返回码口径（oper_log 处置端点） ===")
    from fastapi import HTTPException

    from app.routers import oper_log as ol

    print("\n[8] 记录存在但超出可见范围 → 应 404（不得 403 泄露存在性）")
    src = inspect.getsource(ol.oper_log_alert_set_status)
    # 静态契约：该函数体内「超出可见范围」分支不得使用 403
    bad = [
        line.strip() for line in src.splitlines()
        if "超出可见范围" in line or ("可见范围" in line and "403" in line)
    ]
    has_403_on_scope = any("403" in line for line in bad)
    check("源码中「超出可见范围」不再返 403", not has_403_on_scope, f"命中={bad}")

    # 动态契约：真调函数，断言异常码
    import app.data_scope as ds

    class _LimitedScope:
        unrestricted = False
        wecom_userids = frozenset({"someone_else"})

    orig_scope = ol.get_visible_scope
    ol.get_visible_scope = lambda login, db: _LimitedScope()

    class _Alert:
        id = 999999
        userid = "not_in_scope"
        status = "pending"

    class _DB:
        def get(self, model, pk):
            return _Alert()

    class _Login:
        username = "qa_c"

        def has_perm(self, p):
            return True

    class _Body:
        status = "resolved"
        note = "qa"

    try:
        try:
            ol.oper_log_alert_set_status(
                alert_id=999999, body=_Body(), login=_Login(), db=_DB(),
            )
            check("应抛 HTTPException", False, "未抛异常")
        except HTTPException as exc:
            check("状态码=404", exc.status_code == 404, f"实际={exc.status_code}")
            check("detail 不泄露越权语义", "可见范围" not in str(exc.detail),
                  str(exc.detail))
    finally:
        ol.get_visible_scope = orig_scope
    del ds


# ---------------------------------------------------------------------------
# D. P3：alert_board 不得保留被覆盖的本地副本
# ---------------------------------------------------------------------------
def part_d():
    print("\n=== D. alert_board 死代码清理 ===")
    print("\n[9] ALERTED_OPER_TYPES 必须只有 app.oper_types 一个来源")
    from app import oper_types
    from app.routers import alert_board as ab

    check("模块内 ALERTED_OPER_TYPES 与 oper_types 同一对象",
          ab.ALERTED_OPER_TYPES is oper_types.ALERTED_OPER_TYPES)
    src = inspect.getsource(ab)
    local_dup = [
        line.strip() for line in src.splitlines()
        if line.strip().startswith("ALERTED_OPER_TYPES") and "=" in line
        and "import" not in line
    ]
    check("源码中无本地赋值副本", not local_dup, f"残留={local_dup}")


if __name__ == "__main__":
    part_a()
    part_b()
    part_c()
    part_d()
    print(f"\n===== 结果：{PASS} PASS / {FAIL} FAIL =====")
    sys.exit(1 if FAIL else 0)
