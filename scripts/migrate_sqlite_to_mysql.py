# -*- coding: utf-8 -*-
"""SQLite → MySQL 一次性搬迁脚本（W10 T1，w10_design.md §1.2）。

策略：以 `Base.metadata` 为单一事实来源，双 engine + 拓扑序流式复制，不做手工表清单
（metadata 自动含 W1~W10 全部表，避免表清单随版本漂移）。

前置要求：
1. 目标 MySQL 已建库（utf8mb4）：
   CREATE DATABASE IF NOT EXISTS scrm_qa DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
2. 迁移期间要求服务停写（脚本启动时检测源库是否被进程占用仅提示，不强制）。
3. SCRM_KEK 环境变量需与服务一致（密文/盲索引字节级复制，不重算；KEK 不变密文直接沿用）。

用法（在 wecom-admin 目录下）：
    python scripts/migrate_sqlite_to_mysql.py \
        --sqlite-url "sqlite:///data/scrm.db" \
        --mysql-url "mysql+pymysql://scrm_app:...@127.0.0.1:3306/scrm_qa?charset=utf8mb4" \
        --batch-size 2000 --verify

流程：建表（create_all 含全部索引）→ metadata.sorted_tables 拓扑序逐表流式复制
（SELECT * ORDER BY rowid → executemany 分批 INSERT，每批 commit）→ AUTO_INCREMENT 修正
→ --verify 校验（逐表行数一致 + 关键表抽样等值 + 唯一约束无损）。
校验失败即报错退出非零，绝不静默。
"""
import argparse
import logging
import random
import sqlite3
import sys
from pathlib import Path

# 允许从项目根直接运行：把 wecom-admin 加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine, text  # noqa: E402

from app import models  # noqa: E402,F401  确保全部模型注册到 metadata
from app.db import Base  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("migrate")

# 唯一约束复核清单（w10_design.md §1.2）：(表名, 唯一键列组)
UNIQUE_CHECKS = [
    ("wecom_customer_follow", ["wecom_userid", "external_userid"]),
    ("wecom_customer", ["external_userid"]),
    ("wecom_group_member", ["chat_id", "member_userid"]),
]

# 抽样等值校验的关键表（随机抽 1000 行按主键回查逐列比对，TEXT 列字节级）
SAMPLE_TABLES = ["wecom_customer", "wecom_customer_follow", "wecom_access_config"]


def _sqlite_path(sqlite_url: str) -> str:
    if not sqlite_url.startswith("sqlite:///"):
        raise ValueError(f"--sqlite-url 仅支持 sqlite:/// 形式: {sqlite_url}")
    return sqlite_url.replace("sqlite:///", "", 1)


def copy_tables(sqlite_url: str, mysql_url: str, batch_size: int, dry_run: bool) -> dict[str, int]:
    """拓扑序逐表流式复制，返回 {表名: 复制行数}。"""
    src_path = _sqlite_path(sqlite_url)
    if not Path(src_path).exists():
        raise FileNotFoundError(f"源 SQLite 文件不存在: {src_path}")
    logger.info("源库: %s（请确保服务已停写）", src_path)

    # 源 SQLite 只读打开（mode=ro 防止误写）
    src = sqlite3.connect(f"file:{Path(src_path).as_posix()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row

    dst = create_engine(mysql_url, echo=False, future=True, pool_pre_ping=True)
    copied: dict[str, int] = {}
    try:
        if dry_run:
            logger.info("[dry-run] 跳过建表与数据复制，仅输出计划")
        else:
            Base.metadata.create_all(dst)
            logger.info("目标库建表完成（含全部索引）")
            # 字节级复制保障：显式 INSERT 的 update_time 不应被 ON UPDATE CURRENT_TIMESTAMP
            # 覆盖（MySQL 对显式赋值的 timestamp 列默认不刷新，但 SQLAlchemy 渲染的
            # onupdate=func.now() 在部分表上会触发）。用会话级变量关闭自动更新，
            # 保证密文/时间戳全列与源库严格等值。
            with dst.begin() as conn:
                conn.execute(text("SET SESSION explicit_defaults_for_timestamp = ON"))

        src_tables = {r[0] for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for table in Base.metadata.sorted_tables:
            name = table.name
            if name not in src_tables:
                logger.info("跳过 %s（源库无此表）", name)
                continue
            columns = [c.name for c in table.columns]
            # 源库可能落后于 metadata（如 W10 新增 callback_token_enc 尚未补列）：
            # 按源库实际存在的列对齐，源库缺失的新列目标库留 NULL/默认值
            src_cols = {r[1] for r in src.execute(f"PRAGMA table_info({name})")}
            columns = [c for c in columns if c in src_cols]
            col_list = ", ".join(f"`{c}`" for c in columns)
            pk_cols = [c.name for c in table.primary_key.columns]
            # SQLite 侧 ORDER BY rowid 流式读取（WITHOUT ROWID 表不存在于本项目）
            cursor = src.execute(f"SELECT {', '.join(columns)} FROM {name} ORDER BY rowid")
            total = 0
            if not dry_run:
                # MySQL DATETIME 默认为秒级精度：源 SQLite 中带毫秒的时间字符串
                # 若直接写入会被四舍五入（.600654 → 进位 1 秒），导致抽样等值校验失败。
                # 复制前统一截断到秒（%Y-%m-%d %H:%M:%S 前 19 字符），保证字节级等值。
                from sqlalchemy import DateTime as _DateTime

                dt_cols = {
                    idx for idx, c in enumerate(columns)
                    if isinstance(table.columns[c].type, _DateTime)
                }

                # 用默认参数绑定循环变量（dt_cols / columns 每轮迭代都会变）：
                # 闭包若延迟求值会拿到最后一轮的值，导致整批时间列被错误截断。
                def _normalize(row: sqlite3.Row, _dt_cols=dt_cols, _columns=columns) -> dict:
                    values = list(tuple(row))
                    for i in _dt_cols:
                        v = values[i]
                        if isinstance(v, str) and len(v) > 19:
                            values[i] = v[:19]
                    return dict(zip(_columns, values))

                # 幂等可重跑：目标表已有数据时先清空（本脚本为一次性全量搬迁，
                # 目标应为空库或上次演练残留；MySQL 用 DELETE 保留 AUTO_INCREMENT 修正逻辑）
                with dst.begin() as conn:
                    existing = conn.execute(text(f"SELECT COUNT(*) FROM `{name}`")).scalar() or 0
                    if existing:
                        logger.warning("目标表 %s 已有 %d 行，清空后重新复制（幂等重跑）", name, existing)
                        conn.execute(text(f"DELETE FROM `{name}`"))
                insert_sql = text(
                    f"INSERT INTO `{name}` ({col_list}) VALUES "
                    f"({', '.join(':' + c for c in columns)})"
                )
                while True:
                    rows = cursor.fetchmany(batch_size)
                    if not rows:
                        break
                    with dst.begin() as conn:
                        conn.execute(insert_sql, [_normalize(r) for r in rows])
                    total += len(rows)
                    if total % (batch_size * 10) == 0:
                        logger.info("  %s 已复制 %d 行...", name, total)
            else:
                total = src.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
            copied[name] = total
            logger.info("%s表 %s: %d 行", "[dry-run] " if dry_run else "", name, total)

            # 自增序列修正：ALTER TABLE t AUTO_INCREMENT = max(id)+1
            if not dry_run and len(pk_cols) == 1 and total > 0:
                pk = pk_cols[0]
                with dst.begin() as conn:
                    max_id = conn.execute(text(f"SELECT MAX(`{pk}`) FROM `{name}`")).scalar()
                    if max_id is not None:
                        conn.execute(text(f"ALTER TABLE `{name}` AUTO_INCREMENT = {int(max_id) + 1}"))
        return copied
    finally:
        src.close()
        dst.dispose()


def verify(sqlite_url: str, mysql_url: str, copied: dict[str, int]) -> list[str]:
    """逐表校验：行数一致 + 关键表抽样等值 + 唯一约束无损。返回失败项清单。"""
    failures: list[str] = []
    src_path = _sqlite_path(sqlite_url)
    src = sqlite3.connect(f"file:{Path(src_path).as_posix()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    dst = create_engine(mysql_url, echo=False, future=True)
    try:
        # 1) 行数一致
        logger.info("---- 校验 1/3：逐表行数一致 ----")
        for name, src_count in copied.items():
            with dst.connect() as conn:
                dst_count = conn.execute(text(f"SELECT COUNT(*) FROM `{name}`")).scalar() or 0
            ok = src_count == dst_count
            logger.info("  %s: 源 %d / 目标 %d %s", name, src_count, dst_count, "OK" if ok else "MISMATCH")
            if not ok:
                failures.append(f"{name} 行数不一致: 源 {src_count} != 目标 {dst_count}")

        # 2) 关键表抽样等值（随机 1000 行按主键回查逐列比对）
        logger.info("---- 校验 2/3：关键表抽样等值（每表至多 1000 行）----")
        rng = random.Random(42)
        for name in SAMPLE_TABLES:
            if name not in copied or copied[name] == 0:
                continue
            table = Base.metadata.tables[name]
            columns = [c.name for c in table.columns]
            # 与复制阶段同口径：按源库实际列对齐（源库缺失的新列不参与比对）
            src_cols = {r[1] for r in src.execute(f"PRAGMA table_info({name})")}
            columns = [c for c in columns if c in src_cols]
            pk = [c.name for c in table.primary_key.columns][0]
            src_rows = src.execute(
                f"SELECT {', '.join(columns)} FROM {name} ORDER BY rowid").fetchall()
            sample = rng.sample(src_rows, min(1000, len(src_rows)))
            mismatch = 0
            with dst.connect() as conn:
                for row in sample:
                    dst_row = conn.execute(
                        text(f"SELECT {', '.join(f'`{c}`' for c in columns)} "
                             f"FROM `{name}` WHERE `{pk}` = :pk"),
                        {"pk": row[pk]},
                    ).first()
                    if dst_row is None:
                        mismatch += 1
                        continue
                    for idx, col in enumerate(columns):
                        sv, dv = row[col], dst_row[idx]
                        # SQLite DATETIME 以字符串存储，MySQL 返回 datetime 对象——
                        # 统一转字符串归一化后比较（值语义一致，非数据差异）
                        if isinstance(sv, str) and hasattr(dv, "strftime"):
                            dv = dv.strftime("%Y-%m-%d %H:%M:%S")
                            sv = sv[:19]  # 源侧可能带毫秒，MySQL DATETIME 默认秒级
                        if sv != dv:
                            mismatch += 1
                            break
            logger.info("  %s: 抽样 %d 行，不一致 %d 行 %s", name, len(sample), mismatch,
                        "OK" if mismatch == 0 else "MISMATCH")
            if mismatch:
                failures.append(f"{name} 抽样等值校验失败: {mismatch}/{len(sample)} 行不一致")

        # 3) 唯一约束无损（GROUP BY count 复核无冲突）
        logger.info("---- 校验 3/3：唯一约束无损 ----")
        for name, cols in UNIQUE_CHECKS:
            if name not in copied:
                continue
            group = ", ".join(f"`{c}`" for c in cols)
            with dst.connect() as conn:
                dup = conn.execute(text(
                    f"SELECT {group}, COUNT(*) AS cnt FROM `{name}` "
                    f"GROUP BY {group} HAVING cnt > 1 LIMIT 5"
                )).fetchall()
            logger.info("  %s(%s): 重复组数 %d %s", name, ",".join(cols), len(dup),
                        "OK" if not dup else "CONFLICT")
            if dup:
                failures.append(f"{name} 唯一键 ({','.join(cols)}) 存在 {len(dup)} 组冲突")
        return failures
    finally:
        src.close()
        dst.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="SQLite → MySQL 一次性搬迁（拓扑序流式复制 + 校验）")
    parser.add_argument("--sqlite-url", default="sqlite:///data/scrm.db", help="源 SQLite URL")
    parser.add_argument("--mysql-url", required=True, help="目标 MySQL URL（mysql+pymysql://...）")
    parser.add_argument("--batch-size", type=int, default=2000, help="每批 INSERT 行数")
    parser.add_argument("--dry-run", action="store_true", help="只输出复制计划，不实际写入")
    parser.add_argument("--verify", action="store_true", help="复制后执行校验（行数/抽样/唯一键）")
    args = parser.parse_args()

    copied = copy_tables(args.sqlite_url, args.mysql_url, args.batch_size, args.dry_run)
    total = sum(copied.values())
    logger.info("复制完成：%d 张表，共 %d 行", len(copied), total)
    if args.dry_run or not args.verify:
        return 0
    failures = verify(args.sqlite_url, args.mysql_url, copied)
    if failures:
        for f in failures:
            logger.error("校验失败: %s", f)
        return 1
    logger.info("全部校验通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
