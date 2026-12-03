# -*- coding: utf-8 -*-
"""企微「客户联系」离职/在职继承 API 封装（防腐层，W9）。

规范来源：
- 《接口对接清单》§二 61-63 行 + §3.8：externalcontact/get_unassigned_list、
  externalcontact/transfer、externalcontact/transfer_result、
  externalcontact/groupchat/transfer
- PRD §3.6 离职继承（T-01 待分配 / T-02 执行继承）

企微接口语义（联调固化）：
- transfer（在职/离职继承共用端点）：请求体 handover_userid（原成员）/
  takeover_userid（接替成员）/ external_userid[] / transfer_success_msg，
  返回 ``customer`` 列表**逐客户 errcode**——0 接替完成、81051 已接替过、
  81052 原成员无此客户、81054 接替成员非客户联系人等；批级 errcode 非 0
  时 ``customer`` 列表可能为空（整体失败）
- groupchat/transfer：chat_id_list + new_owner，返回 ``failed_chat_list``；
  **不在 failed 列表 = 转移成功**（企微不逐个回 errcode=0）
- get_unassigned_list：企微侧「离职成员的客户」待分配列表（page_id 游标分页）；
  本地待分配池以 wecom_member.status=0 的本地跟进/群主数据为准（W9 设计），
  该接口作为防腐层能力保留（对账/核对用）
- transfer_result：查询接替结果（status: 0 接替完毕 / 1 等待接替 / 2 拒绝 /
  3 接替成员超时 / 4 原成员删除客户 / 5 原成员被客户删除）

token 体系：客户联系 token（scope=contact），直接继承 ExternalContactClient
复用 token 获取/频控/40014/42001 失效重放/网络异常分类全套机制。

安全约束：同 externalcontact.py——secret/token 仅内存、异常消息脱敏；
transfer 请求体只含业务 id（userid/external_userid/chat_id）与欢迎语。
"""
import logging
from typing import Any, Dict, List, Optional

from wecom_client.contacts import WeComApiError
from wecom_client.externalcontact import ExternalContactClient

logger = logging.getLogger("wecom.transfer")

# 离职/在职继承接口路径（相对 WECOM_API_BASE，全部 POST）
UNASSIGNED_LIST_PATH = "/cgi-bin/externalcontact/get_unassigned_list"
TRANSFER_CUSTOMER_PATH = "/cgi-bin/externalcontact/transfer"
TRANSFER_RESULT_PATH = "/cgi-bin/externalcontact/transfer_result"
TRANSFER_GROUPCHAT_PATH = "/cgi-bin/externalcontact/groupchat/transfer"

# 分页约束（接口清单 §二 61 行：get_unassigned_list 每页 ≤1000）
UNASSIGNED_PAGE_LIMIT = 1000
# transfer 单次 external_userid 数量上限（企微口径 ≤1000，稳妥取 100 批量口径）
TRANSFER_EXTERNAL_LIMIT = 1000
# groupchat/transfer 单次 chat_id 数量上限
TRANSFER_CHAT_LIMIT = 100

# transfer 逐客户 errcode 的「接替成功」语义（联调口径固化）：
# 0 = 接替完成；81051 = 该客户已接替过（幂等成功）
TRANSFER_OK_ERRCODES = (0, 81051)


class TransferClient(ExternalContactClient):
    """离职/在职继承客户端：待分配列表 / 客户转移（逐客户 errcode）/
    转移结果查询 / 客户群转移（failed_chat_list 语义）。

    继承 ExternalContactClient（同 scope=contact token、同频控与失效重放），
    http_client / store / rate_limiter 可注入，便于单测 mock。
    """

    # ------------------------------------------------------------------
    # 待分配池（企微侧视角，本地待分配池以同步数据为准，W9 设计）
    # ------------------------------------------------------------------
    async def get_unassigned_list(self, page_id: str = "",
                                  page_size: int = UNASSIGNED_PAGE_LIMIT) -> Dict[str, Any]:
        """获取企微侧「离职成员的客户」待分配列表：POST get_unassigned_list。

        返回 {"info": [{"handover_userid","external_userid","dimission_time"}],
        "is_last": bool, "next_page_id": "..."}。
        """
        page_size = max(1, min(int(page_size), UNASSIGNED_PAGE_LIMIT))
        body: Dict[str, Any] = {"page_size": page_size}
        if page_id:
            body["page_id"] = page_id
        data = await self._request("POST", UNASSIGNED_LIST_PATH, None, body)
        return {
            "info": data.get("info") or [],
            "is_last": bool(data.get("is_last", True)),
            "next_page_id": data.get("next_page_id") or "",
        }

    # ------------------------------------------------------------------
    # 客户转移（在职/离职继承共用端点；逐客户 errcode）
    # ------------------------------------------------------------------
    async def transfer_customer(
        self,
        handover_userid: str,
        takeover_userid: str,
        external_userid_list: List[str],
        transfer_success_msg: str = "",
    ) -> List[Dict[str, Any]]:
        """客户继承（在职/离职）：POST externalcontact/transfer。

        - 返回 ``customer`` 列表逐客户 errcode：0/81051 成功，其余失败
          （81052 原成员无此客户 / 81054 接替成员非客户联系人等）
        - 批级失败（token/参数等）抛 WeComApiError，由调用方整体标记
        - external_userid_list 去重保序；单次上限 TRANSFER_EXTERNAL_LIMIT
        """
        ext_ids = [e for e in dict.fromkeys(external_userid_list or []) if e]
        if not ext_ids:
            raise WeComApiError(None, "transfer 需要至少一个 external_userid", "unknown")
        if len(ext_ids) > TRANSFER_EXTERNAL_LIMIT:
            raise WeComApiError(
                None, f"transfer 单次最多 {TRANSFER_EXTERNAL_LIMIT} 个客户", "unknown"
            )
        body: Dict[str, Any] = {
            "handover_userid": handover_userid,
            "takeover_userid": takeover_userid,
            "external_userid": ext_ids,
        }
        if transfer_success_msg:
            body["transfer_success_msg"] = transfer_success_msg[:200]
        data = await self._request("POST", TRANSFER_CUSTOMER_PATH, None, body)
        # 逐客户结果：可能缺失（老网关）→ 缺失即视为请求成功但结果未知，
        # 按企微语义逐项返回空列表（调用方须兜底「结果未知」口径）
        customer = data.get("customer")
        if customer is None:
            logger.warning("transfer 未返回逐客户结果（handover=%s）", handover_userid)
            return []
        return list(customer)

    async def transfer_result(self, handover_userid: str, takeover_userid: str,
                              cursor: str = "") -> Dict[str, Any]:
        """查询客户接替结果：POST transfer_result（status 枚举见模块 docstring）。

        返回 {"customer": [{"external_userid","status"}], "next_cursor": "..."}。
        """
        body: Dict[str, Any] = {
            "handover_userid": handover_userid,
            "takeover_userid": takeover_userid,
        }
        if cursor:
            body["cursor"] = cursor
        data = await self._request("POST", TRANSFER_RESULT_PATH, None, body)
        return {
            "customer": data.get("customer") or [],
            "next_cursor": data.get("next_cursor") or "",
        }

    # ------------------------------------------------------------------
    # 客户群转移（failed_chat_list 语义：不在列表 = 成功）
    # ------------------------------------------------------------------
    async def transfer_group(self, chat_id_list: List[str], new_owner: str) -> List[str]:
        """客户群转移：POST groupchat/transfer。

        - chat_id_list 一次 ≤TRANSFER_CHAT_LIMIT 个
        - 返回 ``failed_chat_list``（企微不逐个回 errcode=0）：
          **不在 failed 列表的 chat_id 即转移成功**
        """
        chat_ids = [c for c in dict.fromkeys(chat_id_list or []) if c]
        if not chat_ids:
            raise WeComApiError(None, "groupchat/transfer 需要至少一个 chat_id", "unknown")
        if len(chat_ids) > TRANSFER_CHAT_LIMIT:
            raise WeComApiError(
                None, f"groupchat/transfer 单次最多 {TRANSFER_CHAT_LIMIT} 个群", "unknown"
            )
        if not new_owner:
            raise WeComApiError(None, "groupchat/transfer 需要提供新群主 new_owner", "unknown")
        data = await self._request("POST", TRANSFER_GROUPCHAT_PATH, None, {
            "chat_id_list": chat_ids,
            "new_owner": new_owner,
        })
        return [str(c) for c in data.get("failed_chat_list") or []]
