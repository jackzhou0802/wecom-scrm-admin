# -*- coding: utf-8 -*-
"""竞态兜底验证（W7 小修）：并发双路 refresh 撞 uk 时 IntegrityError 兜底生效。

构造时序（复现 `_upsert_receipt` 无兜底时的 500 噪音）：
  s2 开事务并同键 select（返回 None，快照建立在 A 提交前）
  → s1 插入同键行并 commit
  → s2 走 _upsert_receipt：函数内快照 select 仍为 None → 走插入路径
  → begin_nested 内 flush 撞 uk（MySQL：唯一索引冲突为当前读检测；
    SQLite：写锁串行，flush 时 A 已提交可见）
  → 兜底捕获 IntegrityError，with_for_update 当前读重查转 update
  → s2 commit 成功，行数仍为 1，且状态为 s2 更新后的值（幂等收敛）

双 dialect：sqlite 文件库 + MySQL scrm_qa（SCRM_TEST_DATABASE_URL 注入）。
"""
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

RESULTS = []


def record(ok: bool, name: str, detail: str = "") -> None:
    RESULTS.append((ok, name))
    print(f"  [{'✓' if ok else '✗'}] {name}" + (f" —— {detail}" if detail else ""))


def _make_task(db, msgid):
    from app.models import WeComMsgTask

    t = WeComMsgTask(task_name="race-verify", msgid=msgid, chat_type="single",
                     target_type="specify", sender_userids='["zhangsan"]',
                     text_content="t", status="confirming", target_count=2,
                     creator="admin", updater="admin")
    db.add(t)
    db.commit()
    db.refresh(t)
    return t


def verify(engine_label, session_factory):
    """单 dialect 验证 receipt / send_detail 两个兜底路径。"""
    from sqlalchemy import select

    from app.models import WeComMsgReceipt, WeComMsgSendDetail
    from app.sync.msg_receipt import _upsert_receipt, _upsert_send_detail

    now = datetime.now()

    # ---- receipt：s1 先建任务与同键占位（未提交前 s2 建快照） ----
    s1 = session_factory()
    s2 = session_factory()
    task = _make_task(s1, "MSG_RACE_R1")
    s2.commit()  # 确保任务行 s2 可见（FK 语义由应用层保证）

    # s2 建立快照（此时 A 未插入）
    pre = s2.execute(select(WeComMsgReceipt).where(
        WeComMsgReceipt.msg_task_id == task.id,
        WeComMsgReceipt.member_userid == "zhangsan")).scalar_one_or_none()
    assert pre is None, "前置快照应为空"

    # s1 插入同键行并提交
    s1.add(WeComMsgReceipt(msg_task_id=task.id, msgid="MSG_RACE_R1",
                           member_userid="zhangsan", send_status=0,
                           sync_time=now, creator="admin", updater="admin"))
    s1.commit()

    # s2 upsert：快照 select 为 None → 插入路径 → flush 撞 uk → 兜底转 update
    try:
        _upsert_receipt(s2, task, {"sender_userid": "zhangsan", "status": 1,
                                   "send_time": int(now.timestamp())}, now)
        s2.commit()
        ok = True
        detail = ""
    except Exception as exc:  # noqa: BLE001
        s2.rollback()
        ok = False
        detail = f"{type(exc).__name__}: {exc}"
    record(ok, f"[{engine_label}] receipt 并发撞 uk 兜底（flush 撞 → update 收敛）", detail)

    n = s2.execute(select(WeComMsgReceipt).where(
        WeComMsgReceipt.msg_task_id == task.id)).scalars().all()
    record(len(n) == 1 and n[0].send_status == 1,
           f"[{engine_label}] receipt 行数=1 且状态被 s2 更新（send_status=1）",
           f"rows={len(n)} status={n[0].send_status if n else None}")

    # ---- send_detail：同构验证 ----
    s3 = session_factory()
    pre = s3.execute(select(WeComMsgSendDetail).where(
        WeComMsgSendDetail.msg_task_id == task.id,
        WeComMsgSendDetail.member_userid == "zhangsan",
        WeComMsgSendDetail.target_key == "wmRace1")).scalar_one_or_none()
    assert pre is None

    s1.add(WeComMsgSendDetail(msg_task_id=task.id, msgid="MSG_RACE_R1",
                              member_userid="zhangsan", target_key="wmRace1",
                              external_userid="wmRace1", send_state=0,
                              sync_time=now, creator="admin", updater="admin"))
    s1.commit()
    try:
        _upsert_send_detail(s3, task, "zhangsan",
                            {"external_userid": "wmRace1", "status": 1,
                             "send_time": int(now.timestamp())}, now)
        s3.commit()
        ok = True
        detail = ""
    except Exception as exc:  # noqa: BLE001
        s3.rollback()
        ok = False
        detail = f"{type(exc).__name__}: {exc}"
    record(ok, f"[{engine_label}] send_detail 并发撞 uk 兜底（同构路径）", detail)

    # 断言前结束 s2 旧事务（MySQL REPEATABLE READ 快照需刷新才能看到 s3 提交）
    s2.commit()
    nd = s2.execute(select(WeComMsgSendDetail).where(
        WeComMsgSendDetail.msg_task_id == task.id)).scalars().all()
    record(len(nd) == 1 and nd[0].send_state == 1,
           f"[{engine_label}] send_detail 行数=1 且状态被更新（send_state=1）",
           f"rows={len(nd)}")

    for s in (s1, s2, s3):
        s.close()


def main():
    print("== W7 receipt 竞态兜底验证（先查后插 + SAVEPOINT + FOR UPDATE）==")

    # ---- sqlite 文件库（两连接并发，写锁串行在 flush/commit 时暴露冲突） ----
    db_file = Path(__file__).resolve().parent.parent / "data" / "qa_receipt_race.db"
    if db_file.exists():
        try:
            db_file.unlink()
        except OSError:
            pass
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db import Base
    import app.models  # noqa: F401

    eng = create_engine(f"sqlite:///{db_file.as_posix()}", future=True,
                        connect_args={"timeout": 15})
    Base.metadata.create_all(eng)
    verify("sqlite", sessionmaker(bind=eng, autoflush=False, future=True))
    eng.dispose()

    # ---- MySQL scrm_qa（REPEATABLE READ 快照读 + 当前读兜底） ----
    url = os.environ.get("SCRM_TEST_DATABASE_URL", "")
    if url and url.startswith("mysql"):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
        from _qa_db_hook import reset_mysql_qa_if_needed  # noqa: PLC0415

        reset_mysql_qa_if_needed()
        meng = create_engine(url, future=True, pool_pre_ping=True)
        Base.metadata.create_all(meng)
        verify("mysql", sessionmaker(bind=meng, autoflush=False, future=True))
        meng.dispose()
    else:
        record(True, "[mysql] 未注入 SCRM_TEST_DATABASE_URL，跳过（按需注入复跑）")

    fails = [n for ok, n in RESULTS if not ok]
    print("=" * 72)
    print(f"结果：{len(RESULTS) - len(fails)} PASS / {len(fails)} FAIL")
    if fails:
        for n in fails:
            print(f"  [FAIL] {n}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
