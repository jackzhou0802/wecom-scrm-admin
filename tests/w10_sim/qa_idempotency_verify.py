# -*- coding: utf-8 -*-
"""QA 独立幂等重跑验证（严过关）：对 scrm_bench 直连，以进程内 mock 再触发一次
customer_init，确认二次全 skip（customer_skipped=450000、零 insert/update）。

不污染原压测库数据：init 引擎 upsert 幂等（skip 仅刷 sync_time），且 init 不做
快照软删，故 ext9* 增量客户（1000 对）不受影响。
"""
import asyncio
import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[2]
SIM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SIM_DIR))
sys.path.insert(0, str(PROJECT_DIR))

KEK = (PROJECT_DIR.parent / ".kek_test").read_text(encoding="utf-8").strip()
os.environ["SCRM_KEK"] = KEK

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app.models import WeComCustomerInitTask, WeComSyncTask
from seed import SimSpec, build_sim_data

DB_URL = "mysql+pymysql://scrm_app:Scrm2026!App@127.0.0.1:3306/scrm_bench?charset=utf8mb4"
BATCH_PAGE_LIMIT = 100


class InProcClient:
    """进程内 mock 企微客户端（与 mock_wecom.batch_get_by_user 同口径 cursor 分页）。"""

    def __init__(self, relations, customers):
        self.relations = relations
        self.customers = customers

    async def get_follow_user_list(self):
        return [{"userid": uid} for uid in sorted(self.relations)]

    async def batch_get_by_user(self, members, cursor=""):
        stream = []
        for uid in members:
            for euid in self.relations.get(uid, ()):
                stream.append((uid, euid))
        offset = int(cursor or 0)
        page = stream[offset:offset + BATCH_PAGE_LIMIT]
        entries = []
        for uid, euid in page:
            cu = self.customers[euid]
            entries.append({
                "external_contact": {
                    "external_userid": euid,
                    "name": cu["name"],
                    "type": cu["type"],
                    "gender": cu["gender"],
                    "unionid": cu["unionid"],
                },
                "follow_info": {
                    "userid": uid,
                    "createtime": cu["createtime"],
                    "add_way": 1,
                    "state": "sim_channel",
                    "remark": f"sim-{euid}",
                },
            })
        nxt = str(offset + BATCH_PAGE_LIMIT) if offset + BATCH_PAGE_LIMIT < len(stream) else ""
        return {"errcode": 0, "external_contact_list": entries, "next_cursor": nxt}


def main() -> int:
    spec = SimSpec(members=600, per_member=1000)
    relations, customers = build_sim_data(spec)
    client = InProcClient(relations, customers)

    engine = create_engine(DB_URL, future=True, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

    from app.sync.customer_init import run_customer_init

    # 清理上次失败运行残留（creator=qa_idem 的 dangling 任务/主任务行）
    with Session() as db:
        stale_init = db.execute(
            select(WeComCustomerInitTask).where(WeComCustomerInitTask.creator == "qa_idem")
        ).scalars().all()
        stale_task_ids = {it.sync_task_id for it in stale_init}
        for it in stale_init:
            db.delete(it)
        for tid in stale_task_ids:
            t = db.get(WeComSyncTask, tid)
            if t is not None:
                db.delete(t)
        db.commit()

    with Session() as db:
        task = WeComSyncTask(
            task_type="customer_init", trigger_type="manual", status="running",
            total=0, success=0, fail=0, creator="qa_idem", updater="qa_idem",
        )
        db.add(task)
        db.flush()
        init_task = WeComCustomerInitTask(
            sync_task_id=task.id, status="pending", creator="qa_idem", updater="qa_idem",
        )
        db.add(init_task)
        db.commit()
        task_id, init_task_id = task.id, init_task.id

    print(f"[QA] 幂等重跑：task_id={task_id} init_task_id={init_task_id}（进程内 mock，600 成员/60 万对）", flush=True)
    status = asyncio.run(run_customer_init(Session(), client, task_id, init_task_id))
    print(f"[QA] 终态 status={status}", flush=True)

    with Session() as db:
        it = db.get(WeComCustomerInitTask, init_task_id)
        print(f"[QA] init_task: status={it.status} finished={it.finished_shards}/{it.total_shards} "
              f"failed_shards={it.failed_shards}", flush=True)
        print(f"[QA] customer_inserted={it.customer_inserted} customer_updated={it.customer_updated} "
              f"customer_skipped={it.customer_skipped}", flush=True)
        print(f"[QA] follow_inserted={it.follow_inserted} follow_updated={it.follow_updated}", flush=True)

        n_customer = db.execute(text("SELECT COUNT(*) FROM wecom_customer")).scalar()
        n_follow_active = db.execute(text(
            "SELECT COUNT(*) FROM wecom_customer_follow WHERE status=1")).scalar()
        n_follow_softdel = db.execute(text(
            "SELECT COUNT(*) FROM wecom_customer_follow WHERE status=0")).scalar()
        n_customer_softdel = db.execute(text(
            "SELECT COUNT(*) FROM wecom_customer WHERE status=0")).scalar()
        print(f"[QA] 库态：customer={n_customer} follow_active={n_follow_active} "
              f"follow_status0={n_follow_softdel} customer_status0={n_customer_softdel}", flush=True)

        # 幂等重跑：customer_skipped = 450000 独立客户（每客户 1 次 skip）
        #   + 123500 跨 shard 共享客户第二成员（第 2 个 shard 再 skip 一次）= 573500。
        # 关键红线：零 insert / 零 update，且库态完全不变（无软删、无重复）。
        ok = (
            status == "success"
            and it.status == "completed"
            and it.failed_shards == 0
            and it.customer_inserted == 0
            and it.customer_updated == 0
            and it.customer_skipped == 573500
            and it.follow_inserted == 0
            and it.follow_updated == 0
            and n_customer == 451000
            and n_follow_active == 601000
            and n_follow_softdel == 0
            and n_customer_softdel == 0
        )
    engine.dispose()
    print(f"[QA] 幂等重跑判定: {'PASS' if ok else 'FAIL'}", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
