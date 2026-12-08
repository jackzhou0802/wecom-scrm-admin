#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""导出规模压测（QA 库，合成数据）：验证大批量导出稳定 + 内存恒定。

在 QA 库灌 N 万合成客户 + 跟进关系，跑一次完整导出任务，观测：
- 总耗时 / 吞吐
- 进程内存峰值（应与总量无关，只与 batch 成正比）
- 进度推进是否单调
- 文件行数与 total 是否一致（无漏行/重行）

不触碰生产库。
"""
import os
import resource
import sys
import time
from datetime import datetime, timedelta

# 必须指向**本项目根**，不能写死某个副本的绝对路径——否则在任何目录下跑都会加载
# 别的副本代码，测出来的 PASS 是假绿灯（2026-12-08 实证）。
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)

DSN = "mysql+pymysql://wecom_admin:f7e17aa630f6467bfd6fef4e9f307068@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4"
os.environ["DATABASE_URL"] = DSN

N_CUSTOMERS = int(os.environ.get("SCALE_N", "50000"))
BATCH = int(os.environ.get("SCALE_BATCH", "2000"))


def rss_mb():
    # ru_maxrss：Linux 下单位 KB
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def main():
    from sqlalchemy import func, select

    from app.db import SessionLocal
    from app.exports import engine
    from app.models import (
        SystemUser, WeComCustomer, WeComCustomerFollow, WeComCustomerTag,
        WeComMember, WeComMemberDept, WeComDepartment,
    )
    from app import role_service
    from app.data_scope import get_visible_scope
    from app.rbac import LoginUser

    print("=" * 72)
    print(f"导出规模压测  N={N_CUSTOMERS:,}  batch={BATCH}")
    print("=" * 72)

    with SessionLocal() as db:
        # ---- 自清理：上次压测残留会让本次插入撞 uk_external_userid 主键冲突 ----
        # （2026-12-08 实证：不清理时第二次跑必报 IntegrityError 1062，
        #   根因是测试不幂等，不是导出功能缺陷）
        stale_follow = db.execute(
            WeComCustomerFollow.__table__.delete().where(
                WeComCustomerFollow.external_userid.like("wm_scale_%")
            )
        ).rowcount
        stale_cust = db.execute(
            WeComCustomer.__table__.delete().where(
                WeComCustomer.external_userid.like("wm_scale_%")
            )
        ).rowcount
        db.commit()
        if stale_follow or stale_cust:
            print(f"[准备] 清理上次压测残留：follow={stale_follow:,} "
                  f"customer={stale_cust:,}")

        # ---- 灌数据 ----
        base = db.execute(
            select(func.count()).select_from(WeComCustomer)
        ).scalar()
        print(f"\n[准备] QA 现有客户 {base:,}，灌入 {N_CUSTOMERS:,} 合成客户…")

        dept = db.execute(
            select(WeComDepartment).where(WeComDepartment.is_store == 1).limit(1)
        ).scalars().first()
        if dept is None:
            dept = WeComDepartment(wecom_dept_id=900001, name="压测门店",
                                   is_store=1, store_name="压测门店")
            db.add(dept)
            db.commit()
            db.refresh(dept)
        member = db.execute(select(WeComMember).limit(1)).scalars().first()
        if member is None:
            member = WeComMember(wecom_userid="U_SCALE", name="压测成员")
            db.add(member)
            db.commit()
            db.refresh(member)
            db.add(WeComMemberDept(member_id=member.id, department_id=dept.id))
            db.commit()

        t0 = time.perf_counter()
        now = datetime.now()
        inserted = 0
        for start in range(0, N_CUSTOMERS, 5000):
            rows = []
            for i in range(start, min(start + 5000, N_CUSTOMERS)):
                rows.append(WeComCustomer(
                    external_userid=f"wm_scale_{i:08d}",
                    name=f"压测客户{i:08d}",
                    add_way=1 + (i % 6),
                    status=1,
                    sync_time=now,
                ))
            db.add_all(rows)
            db.commit()
            inserted += len(rows)
            print(f"    客户 {inserted:,}/{N_CUSTOMERS:,}  "
                  f"RSS={rss_mb():.0f}MB  {(time.perf_counter()-t0):.0f}s")

        # 跟进关系（每客户 1 条）
        print("\n[准备] 灌跟进关系…")
        t0 = time.perf_counter()
        cids = db.execute(
            select(WeComCustomer.id).where(
                WeComCustomer.external_userid.like("wm_scale_%")
            )
        ).scalars().all()
        for start in range(0, len(cids), 5000):
            chunk = cids[start:start + 5000]
            db.add_all([
                WeComCustomerFollow(
                    customer_id=cid,
                    external_userid=f"wm_scale_{cid:08d}",
                    member_id=member.id,
                    wecom_userid=member.wecom_userid,
                    follow_state="0",
                    add_way=1,
                    add_time=now - timedelta(days=cid % 300),
                    wecom_remark=f"备注{cid % 100}",
                    status=1,
                    sync_time=now,
                ) for cid in chunk
            ])
            db.commit()
        print(f"    {len(cids):,} 条跟进  {(time.perf_counter()-t0):.0f}s  "
              f"RSS={rss_mb():.0f}MB")

        # ---- 提交导出 ----
        admin = db.execute(
            select(SystemUser).where(SystemUser.username == "qa_admin")
        ).scalars().first()
        bundle, level = role_service.resolve_login_grants(db, admin)
        login = LoginUser(
            user_id=admin.id, username=admin.username, role=admin.role,
            role_name=bundle.name, data_scope=level,
            data_scope_override=(admin.data_scope_override or "ROLE"),
            perms=bundle.perms if bundle.active else frozenset(),
            wecom_userid=admin.wecom_userid, dept_scope=admin.dept_scope,
        )
        scope = get_visible_scope(login, db)

        exporter = engine.EXPORTERS["customers"]
        params = {"keyword": "压测客户"}
        t_cnt = time.perf_counter()
        total = exporter.count(db, scope, params)
        print(f"\n[提交] count={total:,}  耗时 {(time.perf_counter()-t_cnt)*1000:.0f} ms")
        task = engine.create_task(
            db, user_id=admin.id, username=admin.username,
            export_type="customers", params=params, total=total,
        )
        db.commit()
        task_id = task.id

    engine._ensure_dir()
    rss_before = rss_mb()
    print(f"[执行] task_id={task_id}  起始 RSS={rss_before:.0f}MB")
    t_start = time.perf_counter()
    engine.submit(task_id)

    from app.models import WeComExportTask
    last_processed = -1
    monotonic = True
    peak_rss = rss_before
    while True:
        with SessionLocal() as db:
            t = db.get(WeComExportTask, task_id)
            if t.status in ("success", "failed", "expired"):
                break
            if t.processed < last_processed:
                monotonic = False
            last_processed = t.processed
        peak_rss = max(peak_rss, rss_mb())
        if time.perf_counter() - t_start > 900:
            print("    ⚠️ 超时 900s")
            break
        time.sleep(0.5)

    elapsed = time.perf_counter() - t_start
    with SessionLocal() as db:
        t = db.get(WeComExportTask, task_id)
        print(f"\n[结果] status={t.status}  err={t.error_msg}")
        print(f"    total={t.total:,}  processed={t.processed:,}  "
              f"file_size={t.file_size/1024/1024:.1f} MB")
        print(f"    耗时 {elapsed:.1f}s  吞吐 {t.processed/max(elapsed,0.001):,.0f} 行/秒")
        print(f"    内存峰值 {peak_rss:.0f}MB（起始 {rss_before:.0f}MB，"
              f"增量 {peak_rss-rss_before:.0f}MB）")
        print(f"    进度单调递增：{monotonic}")
        ok = (t.status == "success" and t.processed == t.total
              and monotonic and peak_rss - rss_before < 500)
        if t.status == "success":
            from pathlib import Path
            p = Path(t.file_path)
            lines = sum(1 for _ in p.open(encoding="utf-8-sig")) - 1
            print(f"    文件实际行数 {lines:,}（应为 {t.processed:,}）")
            ok = ok and lines == t.processed
        print(f"\n    {'✅ 通过' if ok else '❌ 未通过'}")

    print("\n" + "=" * 72)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
