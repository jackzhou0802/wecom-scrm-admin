# -*- coding: utf-8 -*-
"""唯一键 upsert 工具（性能审查 2026-11-26 P0-2.3 / P2-8）。

问题背景：stats.py / group_stats.py 等统计落库原为「每行 select 存在性 →
insert/update」两次同步 DB 往返，且并发双写同一唯一键（如 uk_stat_date_member）
时后到者 IntegrityError。改 MySQL `INSERT ... ON DUPLICATE KEY UPDATE` 单条
语句解决双写冲突 + 减半往返。

返回值口径沿用原 action 语义（MySQL rowcount：1=插入、2=更新有变化、0=重复
且值无变化；SQLite 测试路径按 ORM diff 等价映射），调用方日志/计数逻辑不变。
"""
from typing import Dict, List, Sequence

from sqlalchemy.orm import Session


def upsert_unique_rows(
    db: Session,
    model,
    rows: List[Dict[str, object]],
    unique_keys: Sequence[str],
    value_keys: Sequence[str],
    operator: str = "admin",
) -> int:
    """批量 upsert 多行（窗口化回填专用）：MySQL 单语句多值 INSERT ... ON DUPLICATE
    KEY UPDATE（1 次往返处理整批）；SQLite 测试路径逐行回退到 upsert_unique_row。

    ⚠️ 批量 rowcount 无法按行拆分，调用方日志 action 不再区分 insert/update/skip
    （计数仍按行 add_total/log，单位一致）。返回处理行数。
    """
    if not rows:
        return 0
    if db.bind is not None and db.bind.dialect.name == "mysql":
        from sqlalchemy.dialects.mysql import insert as mysql_insert

        payload = [
            {**{k: r[k] for k in unique_keys},
             **{k: r[k] for k in value_keys},
             "creator": operator, "updater": operator}
            for r in rows
        ]
        stmt = mysql_insert(model).values(payload)
        update_refs = {k: stmt.inserted[k] for k in value_keys}
        update_refs["updater"] = stmt.inserted["updater"]
        stmt = stmt.on_duplicate_key_update(**update_refs)
        db.execute(stmt)
        return len(rows)
    for r in rows:
        upsert_unique_row(
            db, model,
            {k: r[k] for k in unique_keys},
            {k: r[k] for k in value_keys},
            operator,
        )
    return len(rows)


def upsert_unique_row(
    db: Session,
    model,
    unique_fields: Dict[str, object],
    value_fields: Dict[str, object],
    operator: str = "admin",
) -> str:
    """按唯一键 upsert 一行，返回 "insert" | "update" | "skip"。

    - MySQL：单条 ON DUPLICATE KEY UPDATE，rowcount 映射动作
      （creator 仅插入时写入，更新只刷 value_fields + updater）
    - SQLite（单测/本地）：退回 select → insert/update ORM 路径，行为等价
    """
    if db.bind is not None and db.bind.dialect.name == "mysql":
        from sqlalchemy.dialects.mysql import insert as mysql_insert

        stmt = mysql_insert(model).values(
            **unique_fields, **value_fields, creator=operator, updater=operator,
        )
        stmt = stmt.on_duplicate_key_update(**value_fields, updater=operator)
        result = db.execute(stmt)
        rowcount = result.rowcount or 0
        if rowcount == 1:
            return "insert"
        if rowcount >= 2:
            return "update"
        return "skip"

    # 通用回退（SQLite 等）：保持与原实现相同的 ORM diff 语义
    row = db.execute(
        model.__table__.select().where(
            *[getattr(model.__table__.c, k) == v for k, v in unique_fields.items()]
        )
    ).first()
    if row is None:
        db.add(model(**unique_fields, **value_fields, creator=operator, updater=operator))
        db.flush()
        return "insert"
    obj = db.get(model, row.id)
    if any(getattr(obj, k) != v for k, v in value_fields.items()):
        for k, v in value_fields.items():
            setattr(obj, k, v)
        obj.updater = operator
        db.add(obj)
        return "update"
    db.add(obj)
    return "skip"
