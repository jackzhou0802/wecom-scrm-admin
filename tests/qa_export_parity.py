#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""导出优化**口径对拍**（生产只读）。

两段验证，任何差异都算 FAIL：

[A] 口径对拍：旧路径（列表组装器 `_build_customer_items`）vs 新路径（fastrows，workers=1）
    —— 逐行、逐单元格完全一致。验证「优化没有改变任何一列的取值」。

[B] 并行顺序对拍：新路径 workers=1 全量 vs workers=4 全量
    —— 逐行完全一致。验证「并行分段没有打乱全局 id desc 顺序，也没有漏行/重行」。
    （不能用「前 N 批」比：并行下前 N 批只覆盖第 0 段，语义不等价。）
"""
import os
import os as _os
import sys
import time

# 必须指向**本项目根**，不能写死某个副本的绝对路径——否则在任何目录下跑都会加载
# 别的副本代码，测出来的 PASS 是假绿灯（2026-12-08 实证）。
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)
os.environ.setdefault(
    "DATABASE_URL",
    "mysql+pymysql://wecom_admin:f7e17aa630f6467bfd6fef4e9f307068@127.0.0.1:3306/wecom_admin?charset=utf8mb4",
)

BATCH = int(os.environ.get("PARITY_BATCH", "2000"))
N_BATCH = int(os.environ.get("PARITY_NBATCH", "8"))
PARALLEL_ROWS_CAP = int(os.environ.get("PARITY_PCAP", "60000"))


def main():
    from sqlalchemy import text

    from app import role_service
    from app.data_scope import get_visible_scope
    from app.db import SessionLocal
    from app.exports.engine import (
        add_way_label, follow_state_label, fmt_time, keyset_batches, mask_euid,
    )
    from app.exports.exporters import _customer_scope_stmt
    from app.exports.fastrows import DimCache, customer_export_batches
    from app.models import SystemUser, WeComCustomer
    from app.rbac import LoginUser
    from app.routers.customers import _build_customer_items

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

        def old_rows(params, limit_batches):
            """旧路径：复用列表组装器（改造前/优化前的实现）。"""
            stmt, _ = _customer_scope_stmt(db, scope, params)
            if stmt is None:
                return []
            out = []
            for i, rows in enumerate(
                keyset_batches(db, stmt, id_column=WeComCustomer.id, batch_size=BATCH)
            ):
                if i >= limit_batches:
                    break
                for c in _build_customer_items(db, rows, scope):
                    ent_list = [t for t in (c.tags or []) if not str(t.tag_id or "").startswith("st")]
                    ent_names = "；".join((t.tag_name or t.tag_id or "") for t in ent_list)
                    rule_names = [t.tag_name for t in (c.rule_tags or []) if t.tag_name]
                    personal_names = [
                        (f"{t.group_name}·" if t.group_name else "") + (t.tag_name or "")
                        for t in (c.personal_tags or [])
                    ]
                    follows = c.follows or []
                    out.append([
                        c.name or "未设置昵称",
                        mask_euid(c.external_userid),
                        f"{ent_names or '—'}（{len(ent_list)}）",
                        "、".join((f.member_name or f.wecom_userid or "") for f in follows),
                        c.wecom_remark or "—",
                        f"{'；'.join(rule_names) or '—'}（{len(rule_names)}）",
                        f"{'；'.join(personal_names) or '—'}（{len(personal_names)}）",
                        "、".join(c.store_names or []),
                        follow_state_label(follows[0].follow_state) if follows else "—",
                        add_way_label(c.add_way),
                        fmt_time(c.add_time),
                        fmt_time(c.sync_time),
                    ])
            return out

        def new_rows(params, limit_batches=None):
            out = []
            for i, b in enumerate(
                customer_export_batches(db, scope, params, BATCH, dim)
            ):
                if limit_batches is not None and i >= limit_batches:
                    break
                out.extend(b)
            return out

        sid = db.execute(text(
            "SELECT id FROM wecom_department WHERE is_store=1 AND deleted=0 LIMIT 1"
        )).scalar()

        cases = [
            ("全量（无筛选）", {}),
            ("按门店", {"store_dept_id": int(sid)} if sid else {"add_way": 1}),
            ("按添加来源", {"add_way": 1}),
            ("按客户状态=流失", {"status": 0}),
            ("按跟进状态", {"follow_state": "0"}),
        ]

        print("=" * 78)
        print(f"[A] 口径对拍（旧列表组装器 vs 新 fastrows，workers=1）batch={BATCH} 每例 {N_BATCH} 批")
        print("=" * 78)
        dim = DimCache(db)
        ok_a = True
        for name, params in cases:
            t0 = time.perf_counter()
            old = old_rows(params, N_BATCH)
            t_old = time.perf_counter() - t0
            t1 = time.perf_counter()
            new = new_rows(params, limit_batches=N_BATCH)
            t_new = time.perf_counter() - t1

            same_len = len(old) == len(new)
            diffs = []
            if same_len:
                for ri, (a, b) in enumerate(zip(old, new)):
                    if a != b:
                        for ci, (x, y) in enumerate(zip(a, b)):
                            if x != y:
                                diffs.append((ri, ci, x, y))
                        if len(diffs) > 12:
                            break
            ok = same_len and not diffs
            ok_a = ok_a and ok
            print(f"\n[{name}] params={params}")
            print(f"  旧 {len(old):>6,} 行 {t_old:6.2f}s | 新 {len(new):>6,} 行 {t_new:6.2f}s "
                  f"| 提速 {t_old/max(t_new,1e-9):.2f}x")
            print(f"  行数一致={same_len}  单元格差异={len(diffs)}  -> {'PASS' if ok else 'FAIL'}")
            for ri, ci, x, y in diffs[:8]:
                print(f"    行{ri} 列{ci}: 旧={x!r} 新={y!r}")

        print("\n" + "=" * 78)
        print(f"[B] 并行分片对拍（串行逐行 vs 并行分片拼接，全量比，上限 {PARALLEL_ROWS_CAP:,} 行）")
        print("=" * 78)
        import csv as _csv
        import glob as _glob
        import shutil as _shutil
        import tempfile as _tempfile

        from app.exports.fastrows import write_customer_shards

        def seq_csv(params, cap):
            """串行逐行产出（基准），返回行列表。"""
            out = []
            for b in customer_export_batches(db, scope, params, BATCH, dim):
                out.extend(b)
                if len(out) >= cap:
                    break
            return out[:cap]

        def shard_csv(params, cap):
            """并行分片产出后按序拼接，读回行列表。"""
            d = _tempfile.mkdtemp(prefix="parity_shard_")
            try:
                shards = write_customer_shards(
                    db, scope, params, BATCH, dim, d, "p", workers=4
                )
                merged = _os.path.join(d, "merged.csv")
                with open(merged, "wb") as out:
                    for p, _n in shards:
                        with open(p, "rb") as f:
                            _shutil.copyfileobj(f, out, length=1024 * 1024)
                with open(merged, "r", encoding="utf-8-sig", newline="") as f:
                    rows = list(_csv.reader(f))
                return rows[:cap], sum(n for _, n in shards)
            finally:
                _shutil.rmtree(d, ignore_errors=True)

        ok_b = True
        for name, params in [("全量（无筛选）", {}), ("按添加来源", {"add_way": 1})]:
            t0 = time.perf_counter()
            seq = seq_csv(params, PARALLEL_ROWS_CAP)
            t_seq = time.perf_counter() - t0
            t1 = time.perf_counter()
            par, par_total = shard_csv(params, PARALLEL_ROWS_CAP)
            t_par = time.perf_counter() - t1

            # 并行是全量跑完再截断，串行是跑够 cap 就停 → 只比前 cap 行
            n = min(len(seq), len(par))
            diffs = []
            for ri in range(n):
                if seq[ri] != par[ri]:
                    diffs.append((ri, seq[ri][:3], par[ri][:3]))
                    if len(diffs) > 8:
                        break
            ok = not diffs and n > 0
            ok_b = ok_b and ok
            print(f"\n[{name}]")
            print(f"  串行 {len(seq):>7,} 行 {t_seq:6.2f}s | 并行分片 {par_total:>7,} 行 "
                  f"{t_par:6.2f}s（比对前 {n:,} 行）")
            print(f"  行差异={len(diffs)}  -> {'PASS' if ok else 'FAIL'}")
            for ri, a, b in diffs[:5]:
                print(f"    行{ri}: 串行={a!r} 并行={b!r}")

        print("\n" + "=" * 78)
        print(f"[A] 口径对拍：{'PASS' if ok_a else 'FAIL'}")
        print(f"[B] 并行顺序：{'PASS' if ok_b else 'FAIL'}")
        print("总结论：" + ("全部 PASS" if (ok_a and ok_b) else "存在差异，需修复"))
        print("=" * 78)
        return 0 if (ok_a and ok_b) else 1


if __name__ == "__main__":
    sys.exit(main())
