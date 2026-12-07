# -*- coding: utf-8 -*-
"""流失原因一次性回填（0025，2026-12-07）。

用途：迁移 0025 只加列，存量 wecom_follow_loss_event 行的 loss_type 全为 unknown。
本脚本按 app.loss_classify 口径全量重判并回写（幂等，可重复执行）。

用法（服务器上，QA 库先跑）：
    sudo -n bash -c 'set -a && source conf/.env && set +a && venv/bin/python scripts/backfill_loss_type.py'
    # 只看分布不改库：
    ... venv/bin/python scripts/backfill_loss_type.py --dry-run
    # 指定库（测试）：
    SCRM_TEST_DATABASE_URL=... venv/bin/python scripts/backfill_loss_type.py --dry-run
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, func, select  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.loss_classify import classify_events  # noqa: E402
from app.models import WeComFollowLossEvent  # noqa: E402

BATCH = 500


def main() -> int:
    parser = argparse.ArgumentParser(description="流失原因回填")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写库")
    args = parser.parse_args()

    dsn = os.environ.get("SCRM_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        print("缺少 DATABASE_URL / SCRM_TEST_DATABASE_URL", file=sys.stderr)
        return 2

    engine = create_engine(dsn)
    Session = sessionmaker(bind=engine)
    total_stats: dict = {}
    with Session() as db:
        ids = [
            int(i)
            for i in db.execute(
                select(WeComFollowLossEvent.id).order_by(WeComFollowLossEvent.id)
            ).scalars().all()
        ]
        print(f"待判定事件 {len(ids)} 条")
        for i in range(0, len(ids), BATCH):
            chunk = ids[i:i + BATCH]
            stats = classify_events(db, chunk)
            for k, v in stats.items():
                total_stats[k] = total_stats.get(k, 0) + v
            if args.dry_run:
                db.rollback()
            else:
                db.commit()
        print("判定分布：", total_stats)
        if not args.dry_run:
            rows = db.execute(
                select(
                    WeComFollowLossEvent.loss_type,
                    WeComFollowLossEvent.match_confidence,
                    func.count(),
                ).group_by(
                    WeComFollowLossEvent.loss_type, WeComFollowLossEvent.match_confidence
                )
            ).all()
            print("落库结果（loss_type / confidence / 数量）：")
            for lt, conf, cnt in rows:
                print(f"  {lt:16s} {str(conf):8s} {cnt}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
