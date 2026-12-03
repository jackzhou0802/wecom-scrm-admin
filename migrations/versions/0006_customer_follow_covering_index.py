# -*- coding: utf-8 -*-
"""perf: wecom_customer_follow 两个覆盖索引（客户列表 / 看板客户总数 / 行级可见域 慢查询修复）

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-26（实测与方案见 docs/perf_list_query_2026-11-26.md）

背景：线上（62 万跟进关系 / 43 万客户）客户列表 9s、看板「客户总数」5~6s，机器本身 82% 空闲，
根因是两条 SQL 每次请求都做数百万次页读（非资源瓶颈）。

- idx_cf_status_customer_add (status, customer_id, add_time)
    替代查询可用路径上的 idx_cf_status（单列，选择性极差，命中后仍需逐行回表取 add_time）：
    · 看板客户总数  count(distinct customer_id) where status=1：纯索引扫描，
      逻辑读 365 万 → 约 1.5 万，实测 1.9~2.4s → 0.18s
    · 客户列表排序子查询  min(add_time) group by customer_id：覆盖索引顺序读，无需临时表分组
- idx_cf_member_status_customer (member_id, status, customer_id)
    行级可见域半连接（customer.id in (select customer_id ... where status=1 and member_id in ...)）
    的覆盖路径：中等规模可见域（约 200 成员）实测 3.1s → 0.11s；以 member_id 为前导，
    原 idx_cf_member_id 的用途全部可由本索引承担。

只新增、不删除、不改表结构：MySQL 8 在线 DDL（INPLACE），同体量影子表实测单个索引约 2.3s。
既有索引一律保留（删除属写放大优化，非本次目标，且会改变其它查询计划，不在未验证前提下做）。
downgrade 仅删这两个索引；旧代码不依赖新索引，迁移保留无害。
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "wecom_customer_follow"


def upgrade() -> None:
    op.create_index(
        "idx_cf_status_customer_add", _TABLE, ["status", "customer_id", "add_time"],
    )
    op.create_index(
        "idx_cf_member_status_customer", _TABLE, ["member_id", "status", "customer_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_cf_member_status_customer", table_name=_TABLE)
    op.drop_index("idx_cf_status_customer_add", table_name=_TABLE)
