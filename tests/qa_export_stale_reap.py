#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""QA：导出任务运行期僵死回收（reap_stale_tasks）功能冒烟。

背景：recover_crashed 只在服务启动时跑一次，运行期卡住的任务会永久显示「生成中」。
本测试验证 reap_stale_tasks 的判定边界——**该收的收、不该收的一条都不能碰**。

跑法（QA MySQL，禁止 SQLite）::

    SCRM_TEST_DATABASE_URL='mysql+pymysql://...' \
    /opt/apps/wecom-admin/venv/bin/python tests/qa_export_stale_reap.py

注意：必须加 `if __name__ == "__main__"` 保护——engine 走 multiprocessing spawn，
缺保护会报 "An attempt has been made to start a new process before ..."。
"""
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
FAILED_NAMES = []


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}  {detail}")
    else:
        FAIL += 1
        FAILED_NAMES.append(name)
        print(f"  [FAIL] {name}  {detail}")


def mk(db, *, status, start_min_ago=None, create_min_ago=0, deleted=0,
       file_path=None, file_size=0):
    """造一条任务。start_min_ago=None 表示 start_time 为 NULL（pending 未开始）。"""
    now = datetime.now()
    t = WeComExportTask(
        user_id=1,
        username="qa_stale",
        export_type="customers",
        params="{}",
        status=status,
        total=65244,
        processed=0,
        file_path=file_path,
        file_name="qa.csv" if file_path else None,
        file_size=file_size,
        deleted=deleted,
        create_time=now - timedelta(minutes=create_min_ago),
        start_time=(now - timedelta(minutes=start_min_ago)) if start_min_ago is not None else None,
        creator="qa_stale",
        updater="qa_stale",
    )
    db.add(t)
    db.flush()
    return t


def cleanup(db):
    db.query(WeComExportTask).filter(WeComExportTask.username == "qa_stale").delete()
    db.commit()


def main():
    print("=" * 74)
    print("导出任务僵死回收 QA 冒烟")
    print("=" * 74)
    print(f"STALE_MINUTES 默认阈值 = {engine.STALE_MINUTES}")

    with SessionLocal() as db:
        cleanup(db)

        # ---------- 1. 该收的：running 超时 ----------
        print("\n[1] running 超过阈值 → 应置 failed")
        t = mk(db, status="running", start_min_ago=40, create_min_ago=40)
        db.commit()
        n = engine.reap_stale_tasks(db)
        db.refresh(t)
        check("返回回收条数=1", n == 1, f"n={n}")
        check("status=failed", t.status == "failed", t.status)
        check("error_msg 含「超时」", "超时" in (t.error_msg or ""), t.error_msg)
        check("end_time 已回写", t.end_time is not None, str(t.end_time))
        check("duration_ms 已回写", t.duration_ms is not None, str(t.duration_ms))
        check("result_summary 已回写", "超时" in (t.result_summary or ""), t.result_summary)
        check("deleted 未被动", t.deleted == 0, str(t.deleted))

        # ---------- 2. 不该收：在途 running ----------
        print("\n[2] running 未超阈值（2 分钟）→ 必须原样保留")
        t2 = mk(db, status="running", start_min_ago=2, create_min_ago=2)
        db.commit()
        n = engine.reap_stale_tasks(db)
        db.refresh(t2)
        check("返回 0 条", n == 0, f"n={n}")
        check("status 仍 running", t2.status == "running", t2.status)
        check("error_msg 仍为空", t2.error_msg is None, str(t2.error_msg))
        check("end_time 仍为空", t2.end_time is None, str(t2.end_time))

        # ---------- 3. 该收的：pending 超时（start_time 为 NULL） ----------
        print("\n[3] pending 且 start_time=NULL 超时 → 按 create_time 判，应置 failed")
        t3 = mk(db, status="pending", start_min_ago=None, create_min_ago=45)
        db.commit()
        n = engine.reap_stale_tasks(db)
        db.refresh(t3)
        check("返回 1 条", n == 1, f"n={n}")
        check("status=failed", t3.status == "failed", t3.status)
        check("duration_ms 按 create_time 算", t3.duration_ms is not None, str(t3.duration_ms))

        # ---------- 4. 不该收：pending 未超时 ----------
        print("\n[4] pending 未超阈值 → 必须保留")
        t4 = mk(db, status="pending", start_min_ago=None, create_min_ago=1)
        db.commit()
        n = engine.reap_stale_tasks(db)
        db.refresh(t4)
        check("返回 0 条", n == 0, f"n={n}")
        check("status 仍 pending", t4.status == "pending", t4.status)

        # ---------- 5. 该收的：已软删的超时任务（2026-12-08 口径修正） ----------
        print("\n[5] 已软删（deleted=1）的超时任务 → 同样必须回收（状态收敛）")
        # 口径修正：软删只代表用户不想再看到这条记录，不代表任务还在跑。原先按
        # deleted==0 过滤，导致软删的僵死记录永久停在 running（线上 id=1/6/11 实证
        # 存活 6 小时以上）。可见性由列表/日志页的 deleted==0 过滤负责，与回收无关。
        tmp5 = "/tmp/qa_stale_reap_deleted.csv"
        with open(tmp5, "w", encoding="utf-8") as f:
            f.write("a,b\n1,2\n")
        t5 = mk(db, status="running", start_min_ago=60, create_min_ago=60, deleted=1,
                file_path=tmp5, file_size=8)
        db.commit()
        n = engine.reap_stale_tasks(db)
        db.refresh(t5)
        check("返回 1 条", n == 1, f"n={n}")
        check("status=failed", t5.status == "failed", t5.status)
        check("deleted 标记保留（不因回收而复活）", t5.deleted == 1, str(t5.deleted))
        check("end_time 已回写", t5.end_time is not None, str(t5.end_time))
        check("半成品文件已清", not os.path.exists(tmp5), str(os.path.exists(tmp5)))
        check("file_size 已置 0", t5.file_size == 0, str(t5.file_size))

        # ---------- 5b. recover_crashed 同样不得放过软删僵死记录 ----------
        print("\n[5b] recover_crashed 对 deleted=1 的 running 任务 → 应置 failed")
        t5b = mk(db, status="running", start_min_ago=5, create_min_ago=5, deleted=1)
        db.commit()
        n = engine.recover_crashed(db)
        db.refresh(t5b)
        # 用 >=1：recover_crashed 不按 username 过滤，QA 库若残留其他 running 记录也会被收
        check("返回条数>=1（含本条）", n >= 1, f"n={n}")
        check("status=failed", t5b.status == "failed", t5b.status)
        check("error_msg 提示重启中断", "重启" in (t5b.error_msg or ""), t5b.error_msg)

        # ---------- 6. 不该收：终态任务 ----------
        print("\n[6] success / failed / expired 终态任务 → 不得触碰")
        ts = mk(db, status="success", start_min_ago=120, create_min_ago=120)
        tf = mk(db, status="failed", start_min_ago=120, create_min_ago=120)
        te = mk(db, status="expired", start_min_ago=120, create_min_ago=120)
        db.commit()
        n = engine.reap_stale_tasks(db)
        db.refresh(ts); db.refresh(tf); db.refresh(te)
        check("返回 0 条", n == 0, f"n={n}")
        check("success 未变", ts.status == "success", ts.status)
        check("failed 未变", tf.status == "failed", tf.status)
        check("expired 未变", te.status == "expired", te.status)

        # ---------- 7. 半成品文件清理 ----------
        print("\n[7] 僵死任务带 file_path → 应清文件并置空")
        tmp = "/tmp/qa_stale_reap_dummy.csv"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("a,b\n1,2\n")
        t7 = mk(db, status="running", start_min_ago=50, create_min_ago=50,
                file_path=tmp, file_size=8)
        db.commit()
        n = engine.reap_stale_tasks(db)
        db.refresh(t7)
        check("返回 1 条", n == 1, f"n={n}")
        check("file_path 已置空", t7.file_path is None, str(t7.file_path))
        check("file_size 已置 0", t7.file_size == 0, str(t7.file_size))
        check("磁盘文件已删除", not os.path.exists(tmp), str(os.path.exists(tmp)))

        # ---------- 8. 幂等 ----------
        print("\n[8] 幂等：再跑一次不应重复回收")
        n = engine.reap_stale_tasks(db)
        check("返回 0 条", n == 0, f"n={n}")

        # ---------- 9. 自定义阈值 ----------
        print("\n[9] 自定义 stale_minutes=5 → 10 分钟前的应被收")
        t9 = mk(db, status="running", start_min_ago=10, create_min_ago=10)
        db.commit()
        n = engine.reap_stale_tasks(db, stale_minutes=5)
        db.refresh(t9)
        check("返回 1 条", n == 1, f"n={n}")
        check("status=failed", t9.status == "failed", t9.status)
        check("error_msg 写明 5 分钟", "5 分钟" in (t9.error_msg or ""), t9.error_msg)

        # ---------- 10. 边界：恰好等于阈值 ----------
        print("\n[10] 边界：start_time 略早于 deadline（30 分钟 + 1 秒）→ 应被收（<=）")
        t10 = mk(db, status="running", start_min_ago=30, create_min_ago=30)
        # 显式再往前推 1 秒，消除「创建时刻与回收时刻的微秒差」带来的不确定性，
        # 让本用例真正落在边界内侧而不是恰好压线（压线受时钟抖动影响，会偶发失败）
        t10.start_time = t10.start_time - timedelta(seconds=1)
        db.commit()
        _before = t10.start_time
        n = engine.reap_stale_tasks(db)
        db.refresh(t10)
        print(f"       诊断：start_time={_before}  reaped={n}")
        check("返回 1 条", n == 1, f"n={n}")
        check("status=failed", t10.status == "failed", t10.status)

        # ---------- 11. 定时任务注册 ----------
        print("\n[11] register_stale_reap_job 能正常注册")
        try:
            from apscheduler.schedulers.background import BackgroundScheduler
            sch = BackgroundScheduler(timezone="Asia/Shanghai")
            engine.register_stale_reap_job(sch)
            job = sch.get_job("export_stale_reap")
            check("job 已注册", job is not None, str(job))
            if job is not None:
                # 重复注册不应抛异常
                engine.register_stale_reap_job(sch)
                check("重复注册幂等", sch.get_job("export_stale_reap") is not None, "ok")
        except Exception as exc:  # noqa: BLE001
            check("job 注册", False, f"{type(exc).__name__}: {exc}")

        cleanup(db)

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
