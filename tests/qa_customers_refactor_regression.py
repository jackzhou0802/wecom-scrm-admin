#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""客户列表重构回归（feat/async-export-center）。

风险点：list_customers 的筛选逻辑被抽成 build_customer_query 供导出复用，
必须证明**行为逐条不变**（否则列表与导出同时坏）。

方法：用 git 里的改造前实现（OLD_INLINE）作为基准，与新实现逐参数组合对拍
（total + 排序后的 id 列表 + 门店不存在时的恒空语义）。
"""
import itertools
import os
import sys

# 必须指向**本项目根**，不能写死某个副本的绝对路径——否则在任何目录下跑都会加载
# 别的副本代码，测出来的 PASS 是假绿灯（2026-12-08 实证）。
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)

DSN = "mysql+pymysql://wecom_admin:f7e17aa630f6467bfd6fef4e9f307068@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4"
os.environ["DATABASE_URL"] = DSN

from datetime import date, datetime, time  # noqa: E402
from sqlalchemy import and_, exists, func, or_, select, text as sa_text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.data_scope import VisibleScope  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import (  # noqa: E402
    SystemUser, WeComCustomer, WeComCustomerFollow, WeComCustomerTag,
    WeComDepartment, WeComMemberDept,
)
from app.routers import customers as C  # noqa: E402

FAIL = []
N = 0


def check(name, ok, detail=""):
    global N
    N += 1
    if not ok:
        FAIL.append(name)
    print(("  ✅ " if ok else "  ❌ ") + name + (f" — {detail}" if detail else ""))


def old_build(db, scope, *, keyword=None, follow_userid=None, store_dept_id=None,
              tag_id=None, follow_state=None, add_way=None,
              add_time_start=None, add_time_end=None, status=None):
    """改造前 list_customers 内联的筛选逻辑（逐行照抄，仅去掉排序/分页/计数）。"""
    stmt = C._scoped_stmt(scope)
    if status is not None:
        stmt = stmt.where(WeComCustomer.status == status)
    else:
        stmt = stmt.where(WeComCustomer.status == 1)
    if keyword:
        ft_phrase = C._ngram_phrase(keyword)
        use_ft = False
        if ft_phrase is not None:
            ft_stmt = stmt.where(C._ft_keyword_cond(ft_phrase))
            try:
                ft_total = db.execute(
                    select(func.count()).select_from(ft_stmt.subquery())
                ).scalar() or 0
                if ft_total > 0:
                    stmt = ft_stmt
                    use_ft = True
            except Exception:  # noqa: BLE001
                db.rollback()
        if not use_ft:
            like = f"%{keyword}%"
            follow_remark = exists().where(and_(
                WeComCustomerFollow.customer_id == WeComCustomer.id,
                WeComCustomerFollow.status == 1,
                or_(WeComCustomerFollow.wecom_remark.like(like),),
            ))
            stmt = stmt.where(or_(
                WeComCustomer.name.like(like),
                WeComCustomer.local_remark.like(like),
                follow_remark,
            ))
    if follow_userid:
        follow_set = (
            select(WeComCustomerFollow.customer_id)
            .where(WeComCustomerFollow.status == 1,
                   WeComCustomerFollow.wecom_userid == follow_userid)
        )
        stmt = stmt.where(WeComCustomer.id.in_(follow_set))
    else:
        follow_set = None
    if follow_state:
        stmt = stmt.where(exists().where(and_(
            WeComCustomerFollow.customer_id == WeComCustomer.id,
            WeComCustomerFollow.status == 1,
            WeComCustomerFollow.follow_state == follow_state,
        )))
    if store_dept_id is not None:
        store_dept = db.get(WeComDepartment, store_dept_id)
        if store_dept is None:
            return None, None
        closure = C._store_subtree_ids(db, store_dept.id)
        store_set = (
            select(WeComCustomerFollow.customer_id)
            .where(
                WeComCustomerFollow.status == 1,
                WeComCustomerFollow.member_id.in_(
                    select(WeComMemberDept.member_id).where(
                        WeComMemberDept.department_id.in_(closure)
                    )
                ),
            )
        )
        stmt = stmt.where(WeComCustomer.id.in_(store_set))
    else:
        store_set = None
    if tag_id:
        stmt = stmt.where(exists().where(and_(
            WeComCustomerTag.customer_id == WeComCustomer.id,
            WeComCustomerTag.tag_id == tag_id,
        )))
    if add_way is not None:
        stmt = stmt.where(WeComCustomer.add_way == add_way)
    if add_time_start is not None or add_time_end is not None:
        cond = and_(WeComCustomerFollow.customer_id == WeComCustomer.id,
                    WeComCustomerFollow.status == 1)
        if add_time_start is not None:
            cond = and_(cond, WeComCustomerFollow.add_time
                        >= datetime.combine(add_time_start, time.min))
        if add_time_end is not None:
            cond = and_(cond, WeComCustomerFollow.add_time
                        <= datetime.combine(add_time_end, time.max))
        stmt = stmt.where(exists().where(cond))
    return stmt, (store_set if store_set is not None else follow_set)


def ids_of(db, stmt):
    if stmt is None:
        return None
    # 直接复用 stmt（select(WeComCustomer)），取主键即可，避免 subquery 笛卡尔积
    return sorted(r.id for r in db.execute(stmt).scalars())


def main():
    from app import role_service
    from app.data_scope import get_visible_scope
    from app.rbac import LoginUser

    print("=" * 70)
    print("客户列表重构回归：build_customer_query vs 改造前内联逻辑")
    print("=" * 70)

    with SessionLocal() as db:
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

        # 取真实存在的取值做组合（避免全空组合失去区分度）
        real_store = db.execute(
            select(WeComDepartment.id).where(WeComDepartment.is_store == 1).limit(1)
        ).scalar()
        real_follow = db.execute(
            select(WeComCustomerFollow.wecom_userid).limit(1)
        ).scalar()
        real_tag = db.execute(select(WeComCustomerTag.tag_id).limit(1)).scalar()
        real_state = db.execute(
            select(WeComCustomerFollow.follow_state).where(
                WeComCustomerFollow.follow_state.is_not(None)
            ).limit(1)
        ).scalar()
        real_way = db.execute(
            select(WeComCustomer.add_way).where(WeComCustomer.add_way.is_not(None)).limit(1)
        ).scalar()
        real_name = db.execute(
            select(WeComCustomer.name).where(WeComCustomer.name.is_not(None)).limit(1)
        ).scalar()
        print(f"    样本：store={real_store} follow={real_follow} tag={real_tag} "
              f"state={real_state} way={real_way} name={real_name}")

        combos = []
        # 单条件
        for kw in [None, real_name, "不存在的关键字xyz"]:
            combos.append({"keyword": kw})
        for fu in [None, real_follow, "no_such_user"]:
            combos.append({"follow_userid": fu})
        for sd in [None, real_store, 999999]:
            combos.append({"store_dept_id": sd})
        for tg in [None, real_tag, "no_such_tag"]:
            combos.append({"tag_id": tg})
        for fs in [None, real_state, "no_such_state"]:
            combos.append({"follow_state": fs})
        for aw in [None, real_way, 999]:
            combos.append({"add_way": aw})
        for st in [None, 1, 0]:
            combos.append({"status": st})
        combos.append({"add_time_start": date(2020, 1, 1)})
        combos.append({"add_time_end": date(2030, 12, 31)})
        combos.append({"add_time_start": date(2020, 1, 1), "add_time_end": date(2030, 12, 31)})
        # 双条件组合（覆盖 narrow_set 选择分支）
        combos.append({"store_dept_id": real_store, "follow_userid": real_follow})
        combos.append({"store_dept_id": real_store, "keyword": real_name})
        combos.append({"follow_userid": real_follow, "keyword": real_name})
        combos.append({"store_dept_id": real_store, "status": 1})
        combos.append({"keyword": real_name, "add_way": real_way})
        # 三条件
        combos.append({"store_dept_id": real_store, "follow_userid": real_follow,
                       "keyword": real_name})
        combos.append({"store_dept_id": 999999, "follow_userid": real_follow,
                       "keyword": real_name})

        mismatch = 0
        for params in combos:
            old_stmt, _ = old_build(db, scope, **params)
            new_stmt, _ = C.build_customer_query(db, scope, **params)
            old_ids = ids_of(db, old_stmt)
            new_ids = ids_of(db, new_stmt)
            ok = old_ids == new_ids
            if not ok:
                mismatch += 1
                print(f"    ❌ 参数 {params}: old={old_ids} new={new_ids}")
        check(f"{len(combos)} 组参数组合结果集完全一致", mismatch == 0,
              f"不一致 {mismatch} 组")

        # 恒空语义
        old_stmt, _ = old_build(db, scope, store_dept_id=999999)
        new_stmt, _ = C.build_customer_query(db, scope, store_dept_id=999999)
        check("门店 id 不存在 → 两者均返回 None（恒空）",
              old_stmt is None and new_stmt is None)

        # 端点级冒烟（直调路由函数，参数必须显式传全 —— Query 默认值是对象）
        from app.routers.customers import list_customers
        r = list_customers(
            page=1, page_size=10, keyword=None, follow_userid=None,
            store_dept_id=None, tag_id=None, follow_state=None, add_way=None,
            add_time_start=None, add_time_end=None, status=None,
            login=login, db=db,
        )
        check("list_customers 端点直调正常", r.total is not None and r.page == 1,
              f"total={r.total} items={len(r.items)}")
        r2 = list_customers(
            page=1, page_size=10, keyword=None, follow_userid=None,
            store_dept_id=999999, tag_id=None, follow_state=None, add_way=None,
            add_time_start=None, add_time_end=None, status=None,
            login=login, db=db,
        )
        check("list_customers 门店不存在 → total=0 空列表",
              r2.total == 0 and not r2.items)

    print("\n" + "=" * 70)
    print(f"结果：{N - len(FAIL)}/{N} PASS")
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print("  - " + f)
    print("=" * 70)
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
