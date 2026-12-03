# -*- coding: utf-8 -*-
"""perf: 统计看板/门店横比/群看板覆盖索引（store-bench/group-* 慢查询收口）

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-02（页面性能优化：W40 缓存之外的根治手段）

线上实测（2026-12-02，admin ALL 域，buffer pool 热）：
- store-bench（门店横向对比）整接口 ~4.0s，其中：
  - wecom_group_stat_daily 区间聚合 ×2 各 ~1.32s：70 万行只有 idx_gsd_date
    (stat_date) / uk_gsd_date_owner (stat_date, owner_userid) 前缀可用，
    30 天窗口 ~11 万行逐行回表取 SUM(new_chat_cnt, new_member_cnt)；
  - wecom_stat_daily 全期流失 total_loss ~1.09s：注释虽称走 idx_sd_cover，
    但该查询无 stat_date 过滤（首列不命中）→ 实际全表扫 65 万行。
- group-overview ~1.65s / group-trend ~2.40s / group-owner-rank ~1.60s
  / store-daily ~1.64s：同源（群表区间扫描回表为主）。

本迁移建两条覆盖索引，把上述聚合全部收口为 covering 扫描（零回表）：
1. idx_gsd_cover (stat_date, new_chat_cnt, new_member_cnt, msg_total, chat_has_msg)
   - 群表所有区间聚合（bench grp×2 / group-overview 序列+窗口×2 /
     group-trend 序列+门店合计 / store-daily 群维度）stat_date 前导 range，
     聚合列全在索引内；GROUP BY store_dept_id/owner_userid 的临时表聚合
     只处理索引项，不触基表；
   - group-owner-rank 的 chat_total/member_total 快照列不在索引内，
     仍回表但行集同窗口（与现状持平，主要收益来自 SUM 列收口）。
2. idx_sd_store_loss (store_dept_id, negative_feedback_cnt)
   - store-bench 全期流失 + store-loss 全期累计列：前导等值/分组 + 聚合列
     全在索引内，covering 扫描 65 万窄索引项（预期 ~0.2s）。

写放大评估：wecom_group_stat_daily 仅群统计 05:30 日批 upsert（~3800 行/日），
wecom_stat_daily 仅成员统计 05:00 日批（~6000 行/日），影响可忽略。
查询逻辑零改动、口径不变。在线 DDL（INPLACE, LOCK=NONE）。
只新增不删除；downgrade 仅删这两个索引。
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0020"
down_revision: Union[str, None] = "0019"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_GSD_TABLE = "wecom_group_stat_daily"
_GSD_INDEX = "idx_gsd_cover"
_GSD_COLUMNS = (
    "stat_date",
    "new_chat_cnt",
    "new_member_cnt",
    "msg_total",
    "chat_has_msg",
)

_SD_TABLE = "wecom_stat_daily"
_SD_INDEX = "idx_sd_store_loss"
_SD_COLUMNS = (
    "store_dept_id",
    "negative_feedback_cnt",
)


def upgrade() -> None:
    # 裸 DDL：在线建索引（INPLACE 允许并发 DML；Alembic op.create_index 不带算法子句）
    gsd_cols = ", ".join(_GSD_COLUMNS)
    op.execute(
        f"ALTER TABLE `{_GSD_TABLE}` ADD INDEX `{_GSD_INDEX}` ({gsd_cols}), "
        "ALGORITHM=INPLACE, LOCK=NONE"
    )
    sd_cols = ", ".join(_SD_COLUMNS)
    op.execute(
        f"ALTER TABLE `{_SD_TABLE}` ADD INDEX `{_SD_INDEX}` ({sd_cols}), "
        "ALGORITHM=INPLACE, LOCK=NONE"
    )


def downgrade() -> None:
    op.execute(f"ALTER TABLE `{_GSD_TABLE}` DROP INDEX `{_GSD_INDEX}`")
    op.execute(f"ALTER TABLE `{_SD_TABLE}` DROP INDEX `{_SD_INDEX}`")
