# -*- coding: utf-8 -*-
"""W43 个人标签一次性回填脚本（用户裁决 2026-12-03）。

对 wecom_customer_rule_tag_state 里的全部客户逐个打 92114 客户详情，
提取 type∈{2,3}（个人+规则组）标签名称落库（persist_rule_tag_names 整客户替换），
errcode!=0 / 异常 → mark_rule_tag_failed（state.tag_count=-1）后跳过。

运行（svc-wecom，release 目录内，env 已 source）::

    venv/bin/python scripts/backfill_personal_tags.py

- 并发 4（asyncio.Semaphore；client 自带共享限流器与 token 重放）
- 断点续跑：checkpoint JSONL（每成功一个追加一行），重启脚本自动跳过已完成
- 进度：每 500 个打一行日志
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

CHECKPOINT = Path("/tmp/w43_backfill_done.jsonl")
CONCURRENCY = 4
BATCH = 200
LOG_EVERY = 500

# errcode 白名单：客户侧数据问题，标记失败后跳过（不再重试本批）
SKIP_ERRCODES = {81013, 60111}


def load_done() -> set:
    if not CHECKPOINT.exists():
        return set()
    done = set()
    for line in CHECKPOINT.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                done.add(json.loads(line)["euid"])
            except (ValueError, KeyError):
                continue
    return done


def save_done(euid: str, ok: bool) -> None:
    with CHECKPOINT.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"euid": euid, "ok": ok, "ts": time.time()}) + "\n")


async def main() -> int:
    from wecom_client.contacts import WeComApiError
    from app.db import SessionLocal
    from app.models import WeComCustomerRuleTagState
    from app.routers.tags import build_corptag_client
    from app.sync.rule_tags import mark_rule_tag_failed, persist_rule_tag_names, tag_names_by_user

    db = SessionLocal()
    try:
        client = build_corptag_client(db)
        db.commit()  # 归还连接（同路由口径）
    except Exception as exc:  # noqa: BLE001
        print(f"FATAL build client: {exc}", flush=True)
        return 2

    euids_all = [
        r[0] for r in db.query(WeComCustomerRuleTagState.external_userid).all()
    ]
    done = load_done()
    todo = [e for e in euids_all if e not in done]
    print(f"total={len(euids_all)} done={len(done)} todo={len(todo)}", flush=True)
    if not todo:
        print("ALL_DONE", flush=True)
        return 0

    sem = asyncio.Semaphore(CONCURRENCY)
    stats = {"ok": 0, "fail": 0, "empty": 0}
    t0 = time.time()

    async def worker(euid: str) -> None:
        async with sem:
            try:
                data = await client.get_contact(euid)
            except WeComApiError as exc:
                mark_rule_tag_failed(db, euid)
                stats["fail"] += 1
                save_done(euid, False)
                if exc.errcode not in SKIP_ERRCODES:
                    print(f"WARN euid={euid} errcode={exc.errcode}", flush=True)
                return
            except Exception:  # noqa: BLE001
                mark_rule_tag_failed(db, euid)
                stats["fail"] += 1
                save_done(euid, False)
                return
            if data.get("errcode") != 0:
                mark_rule_tag_failed(db, euid)
                stats["fail"] += 1
                save_done(euid, False)
                if data.get("errcode") not in SKIP_ERRCODES:
                    print(f"WARN euid={euid} errcode={data.get('errcode')}", flush=True)
                return
            items = tag_names_by_user(data)
            persist_rule_tag_names(db, euid, items)
            stats["ok"] += 1
            if not items:
                stats["empty"] += 1
            save_done(euid, True)

    processed = 0
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        await asyncio.gather(*(worker(e) for e in chunk))
        processed += len(chunk)
        rate = processed / max(time.time() - t0, 1)
        eta_min = (len(todo) - processed) / max(rate, 0.01) / 60
        print(
            f"progress {processed}/{len(todo)} ok={stats['ok']} "
            f"(empty={stats['empty']}) fail={stats['fail']} "
            f"rate={rate:.1f}/s eta={eta_min:.0f}min",
            flush=True,
        )

    print(f"ALL_DONE ok={stats['ok']} fail={stats['fail']} elapsed={(time.time()-t0)/60:.0f}min", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
