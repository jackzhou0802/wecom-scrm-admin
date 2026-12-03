# -*- coding: utf-8 -*-
"""企微「客户联系」客户群 API 封装（防腐层，W6 + 92133 群统计）。

规范来源：
- 《接口对接清单》§3.4：externalcontact/groupchat/list、externalcontact/groupchat/get
- group_stat_design_2026-11-25.md §2.1/§4：externalcontact/groupchat/statistic
  （92133 群聊数据统计，按群主聚合）
- 《同步引擎设计》§3.3 客户群同步流程与坑位：
  * **81017 坑位**：groupchat/list 不指定 owner_filter 时，若应用可见范围成员
    超过 1000，企微返回 errcode=81017（visible to user beyond 1000）。
    规避方式：调用方（同步引擎）必须把白名单成员按 ≤100 群主分批传入
    owner_filter.userid_list——本客户端把该上限作为前置约束强制执行
    （超过 100 直接抛 WeComApiError，不发起出站请求）
  * list 是 cursor 分页（limit ≤1000），且每页仅返回 chat_id + status，
    群名称/群主/成员等详情需逐群调 groupchat/get
  * status_filter：0 正常 / 1 已解散（默认只取正常群，解散走快照软失效）

token 体系：与客户列表/标签同走 **客户联系 token（scope=contact）**，直接继承
ExternalContactClient 复用 token 获取/频控/40014/42001 失效重放/网络异常分类
全套机制（本模块只声明群相关的路径与参数约束）。

安全约束：同 externalcontact.py——secret/token 仅内存、异常消息脱敏；
groupchat/list 与 get 的请求体仅含群主 userid / chat_id 等业务 id，无敏感明文。
"""
import logging
from typing import Any, Dict, List, Optional

from wecom_client.contacts import WeComApiError
from wecom_client.externalcontact import ExternalContactClient

logger = logging.getLogger("wecom.groupchat")

# 客户群接口路径（相对 WECOM_API_BASE，全部 POST）
GROUPCHAT_LIST_PATH = "/cgi-bin/externalcontact/groupchat/list"
GROUPCHAT_GET_PATH = "/cgi-bin/externalcontact/groupchat/get"
# 群聊数据统计（92133，按群主聚合；group_stat_design §2.1 / §4）
GROUPCHAT_STATISTIC_PATH = "/cgi-bin/externalcontact/groupchat/statistic"

# owner_filter.userid_list 单次上限（81017 规避：由调用方分批，客户端前置强制）
OWNER_FILTER_LIMIT = 100
# groupchat/list 单页群数上限（企微口径）
GROUP_LIST_PAGE_LIMIT = 1000
# 群统计接口群主单次上限（92133 官方口径；调用方分批，客户端前置强制，
# 81017 坑位：不指定 owner_filter 且可见范围 >1000 人时企微报 81017）
GROUP_OWNER_LIMIT = 100
# groupchat/statistic 分页 limit 上限（官方口径 1~1000）
GROUP_STAT_PAGE_LIMIT = 1000
# 群统计窗口跨度上限：30 天（秒，官方口径；T-1 口径下逐日窗口恒为 1 天）
GROUP_STAT_SPAN_LIMIT_SECONDS = 30 * 86400
# 秒级时间戳合理上限：超过即视为毫秒级时间戳误传（1e11 秒 ≈ 公元 5138 年）
GROUP_STAT_TS_MAX = 10 ** 11


class GroupChatClient(ExternalContactClient):
    """客户群客户端：群列表（按群主分批 + cursor 分页）+ 群详情。

    继承 ExternalContactClient（同 scope=contact token、同频控与失效重放），
    http_client / store / rate_limiter 可注入，便于单测 mock。
    """

    async def groupchat_list(
        self,
        owner_filter: Optional[List[str]] = None,
        cursor: str = "",
        limit: int = GROUP_LIST_PAGE_LIMIT,
        status_filter: int = 0,
    ) -> Dict[str, Any]:
        """获取客户群列表（单页）：POST externalcontact/groupchat/list。

        - owner_filter：群主 userid 列表，**单次 ≤100**（OWNER_FILTER_LIMIT；
          81017 规避——不指定 owner_filter 且可见范围 >1000 时企微报
          errcode=81017，错误信息原样透传给调用方）
        - cursor 分页，limit 单页 ≤1000（GROUP_LIST_PAGE_LIMIT）
        - status_filter：0 正常（默认）/ 1 已解散
        - 返回 {"group_chat_list": [{"chat_id", "status"}], "next_cursor": "..."}；
          仅含 id 与状态，详情需逐群调 groupchat_get
        """
        if owner_filter is not None and len(owner_filter) > OWNER_FILTER_LIMIT:
            raise WeComApiError(
                None,
                f"groupchat/list owner_filter 单次最多 {OWNER_FILTER_LIMIT} 个群主"
                "（81017 规避：请调用方按 100 群主分批）",
                "unknown",
            )
        body: Dict[str, Any] = {
            "status_filter": int(status_filter),
            "cursor": cursor or "",
            "limit": min(int(limit), GROUP_LIST_PAGE_LIMIT),
        }
        if owner_filter:
            body["owner_filter"] = {"userid_list": list(owner_filter)}
        data = await self._request("POST", GROUPCHAT_LIST_PATH, None, body)
        return {
            "group_chat_list": data.get("group_chat_list") or [],
            "next_cursor": data.get("next_cursor") or "",
        }

    async def groupchat_get(self, chat_id: str) -> Dict[str, Any]:
        """获取客户群详情：POST externalcontact/groupchat/get。

        - 返回 group_chat 对象：{chat_id, name, owner, create_time, notice,
          member_list: [{userid, type, join_time, unionid?}], admin_list}
          （type：1 企业成员 / 2 外部联系人；unionid 仅外部成员返回）
        - chat_id 无效时企微返回 errcode 60111，异常原样抛出
        """
        if not chat_id:
            raise WeComApiError(None, "groupchat_get 需要提供 chat_id", "unknown")
        data = await self._request("POST", GROUPCHAT_GET_PATH, None, {"chat_id": chat_id})
        return data.get("group_chat") or {}

    async def groupchat_statistic(
        self,
        owner_userids: List[str],
        day_begin: int,
        day_end: Optional[int] = None,
        offset: int = 0,
        limit: int = GROUP_STAT_PAGE_LIMIT,
    ) -> Dict[str, Any]:
        """按群主聚合拉取群聊数据统计（单页）：POST externalcontact/groupchat/statistic。

        官方 92133 口径（前置强制，超限不出站直接抛 WeComApiError，同 W8
        StatisticsClient 风格；group_stat_design §2.1 / §4）：

        - owner_userids：**非空且 ≤100**（GROUP_OWNER_LIMIT；81017 规避——
          不指定 owner_filter 且可见范围 >1000 人时企微报 81017）
        - day_begin：当日 0 点**秒级**时间戳；取值范围昨天至前 180 天
          （拉不到当日数据，T-1 口径由调用方保证，客户端只做格式校验）
        - day_end：可选（默认同 begin 取一天）；day_end >= day_begin 且
          窗口 [begin, end] 闭区间跨度 ≤30 天
        - limit：分页单页条数，收敛到 1~1000（GROUP_STAT_PAGE_LIMIT）
        - 返回归一：{"total": int, "next_offset": int|None, "items": [dict]}；
          items 仅保留 dict 行（脏数据剔除），data 缺失字段由同步层解析兜底
          （_int_field 同款），客户端不做字段级补 0；
          next_offset 为 None 表示取完（官方 next_offset == total 即取完，
          归一时一并折叠为 None，空结果 total=0 也为 None）
        - migrate_trainee_chat_cnt 仅教培行业返回，缺失容错由同步层处理（→0）

        权限：客户联系 secret（scope=contact），群主须在应用可见范围内。
        """
        owners = [u for u in (owner_userids or []) if u]
        if not owners:
            raise WeComApiError(
                None, "groupchat_statistic 需要提供群主 userid 列表", "unknown"
            )
        if len(owners) > GROUP_OWNER_LIMIT:
            raise WeComApiError(
                None,
                f"groupchat_statistic 单次最多 {GROUP_OWNER_LIMIT} 个群主"
                "（请调用方按 100 群主分批）",
                "unknown",
            )
        try:
            begin_ts = int(day_begin)
        except (TypeError, ValueError):
            raise WeComApiError(None, "day_begin_time 需为秒级时间戳", "unknown") from None
        if not 0 < begin_ts < GROUP_STAT_TS_MAX:
            raise WeComApiError(
                None, "day_begin_time 需为秒级时间戳（检测到毫秒级/非法值）", "unknown"
            )
        end_ts: Optional[int] = None
        if day_end is not None:
            try:
                end_ts = int(day_end)
            except (TypeError, ValueError):
                raise WeComApiError(None, "day_end_time 需为秒级时间戳", "unknown") from None
            if end_ts < begin_ts:
                raise WeComApiError(
                    None, "day_end_time 不得早于 day_begin_time", "unknown"
                )
            if end_ts - begin_ts > GROUP_STAT_SPAN_LIMIT_SECONDS:
                raise WeComApiError(
                    None,
                    f"统计窗口跨度超限：{(end_ts - begin_ts) / 86400:.1f} 天 > 上限 30 天",
                    "unknown",
                )
        try:
            page_offset = int(offset)
            page_limit = int(limit)
        except (TypeError, ValueError):
            raise WeComApiError(None, "offset/limit 需为整数", "unknown") from None
        if page_offset < 0:
            page_offset = 0
        # limit 收敛到 1~1000（官方口径，越界不报错而是夹紧）
        page_limit = min(max(page_limit, 1), GROUP_STAT_PAGE_LIMIT)

        body: Dict[str, Any] = {
            "day_begin_time": begin_ts,
            "owner_filter": {"userid_list": list(owners)},
            "offset": page_offset,
            "limit": page_limit,
        }
        if end_ts is not None:
            body["day_end_time"] = end_ts
        data = await self._request("POST", GROUPCHAT_STATISTIC_PATH, None, body)

        # 返回归一：脏数据剔除 + total/next_offset 折叠
        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            raw_items = []
        items = [x for x in raw_items if isinstance(x, dict)]
        try:
            total = int(data.get("total") or 0)
        except (TypeError, ValueError):
            total = 0
        raw_next = data.get("next_offset")
        next_offset: Optional[int] = None
        if raw_next is not None:
            try:
                next_offset = int(raw_next)
            except (TypeError, ValueError):
                next_offset = None
        # 官方口径 next_offset == total 即取完；越界/异常值一律折叠为 None
        if next_offset is None or next_offset <= page_offset or (total > 0 and next_offset >= total):
            next_offset = None
        return {"total": total, "next_offset": next_offset, "items": items}
