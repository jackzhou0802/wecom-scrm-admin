# -*- coding: utf-8 -*-
"""企微「客户联系」行为统计 API 封装（防腐层，W8）。

规范来源：
- 《接口对接清单》§3.7：externalcontact/get_user_behavior_data
- 《同步引擎设计》§3.5 统计同步：白名单按 ≤100 分批、拉当日窗口
- 《PRD》§3.5 S-01：每日定时拉取当日窗口（跨度 ≤30 天），本地持久化

接口约束（客户端前置强制）：
- userid 单次 ≤100（STAT_USERID_LIMIT；由调用方分批，客户端强制）
- start_time/end_time 为**秒级时间戳**；跨度 ≤30 天（STAT_SPAN_LIMIT_SECONDS）
- 企微侧仅保留 180 天数据（本地持久化历史是长期趋势的解决方案，
  趋势查询上限 180 天——本地有就查本地）

返回口径（官方文档 92132 固化 + 2026-11-26 线上实测证实）：传入多个 userid
返回的是这些成员「总体」聚合数据，且 behavior_data 行**不含 userid 字段**——
逐成员统计必须单成员单查（run_stats_sync 已按单成员循环调用，按调用归属），
本封装保留 ≤100 批量能力仅供总体口径使用。流失明细页单人单查另起异步任务
（PRD S-03，非本日例行）。

token 体系：客户联系 token（scope=contact），直接继承 ExternalContactClient
复用 token 获取/频控/40014/42001 失效重放/网络异常分类全套机制。
安全：secret/token 仅内存；异常消息脱敏；请求体仅含 userid/部门 id/时间戳。
"""
import logging
from typing import Any, Dict, List, Optional

from wecom_client.contacts import WeComApiError
from wecom_client.externalcontact import ExternalContactClient

logger = logging.getLogger("wecom.statistics")

# 统计接口路径（相对 WECOM_API_BASE，POST）
USER_BEHAVIOR_PATH = "/cgi-bin/externalcontact/get_user_behavior_data"

# userid 单次上限（接口清单 §3.7；调用方分批，客户端前置强制）
STAT_USERID_LIMIT = 100
# 跨度上限：30 天（秒）
STAT_SPAN_LIMIT_SECONDS = 30 * 86400


class StatisticsClient(ExternalContactClient):
    """客户行为统计客户端：get_user_behavior_data（成员日行为聚合）。

    继承 ExternalContactClient（同 scope=contact token、同频控与失效重放），
    http_client / store / rate_limiter 可注入，便于单测 mock。
    """

    async def get_user_behavior_data(
        self,
        userids: List[str],
        start_time: int,
        end_time: int,
        partyids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """拉取成员行为统计：POST externalcontact/get_user_behavior_data。

        - userids：≤100（STAT_USERID_LIMIT 前置强制，超限直接抛错不出站）
        - start_time / end_time：秒级 unix 时间戳，跨度 ≤30 天（前置强制）
        - 返回 {"behavior_data": [成员指标...]}（归一为列表，脏数据容错）
        - ⚠️ 多 userid 返回「总体」聚合且行内无 userid 字段（官方口径，2026-11-26
          实测）；逐成员统计必须以单成员列表调用，按调用归属
        """
        userids = [u for u in (userids or []) if u]
        if not userids:
            raise WeComApiError(None, "get_user_behavior_data 需要提供 userid 列表", "unknown")
        if len(userids) > STAT_USERID_LIMIT:
            raise WeComApiError(
                None,
                f"get_user_behavior_data 单次最多 {STAT_USERID_LIMIT} 个成员"
                "（请调用方按 100 成员分批）",
                "unknown",
            )
        try:
            start_ts, end_ts = int(start_time), int(end_time)
        except (TypeError, ValueError):
            raise WeComApiError(None, "start_time/end_time 需为秒级时间戳", "unknown") from None
        if end_ts <= start_ts:
            raise WeComApiError(None, "end_time 必须晚于 start_time", "unknown")
        if end_ts - start_ts > STAT_SPAN_LIMIT_SECONDS:
            raise WeComApiError(
                None,
                f"统计窗口跨度超限：{(end_ts - start_ts) / 86400:.1f} 天 > 上限 30 天",
                "unknown",
            )
        body: Dict[str, Any] = {
            "userid": userids,
            "start_time": start_ts,
            "end_time": end_ts,
        }
        if partyids:
            body["partyid"] = [int(p) for p in partyids]
        data = await self._request("POST", USER_BEHAVIOR_PATH, None, body)
        behavior = data.get("behavior_data")
        if not isinstance(behavior, list):
            behavior = []
        return {"behavior_data": behavior}
