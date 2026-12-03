# -*- coding: utf-8 -*-
"""企微「客户联系」批量群发 API 封装（防腐层，W7）。

规范来源：
- 《接口对接清单》§3.5 + §五速查：add_msg_template / get_groupmsg_list_v2 /
  get_groupmsg_task / get_groupmsg_send_result
- 《PRD》§3.3 触达运营（M-01~M-04）：创建群发 + 回执拉取
- 接口约束（客户端前置强制，服务端双保险）：
  * text.content ≤4000 **字节**（UTF-8，非字符数）
  * attachments ≤9 个
  * chat_id_list ≤2000（group）；external_userid ≤1万（single）
  * chat_type=group 时 sender 必填（单一成员 userid，接口清单 §3.5）

token 体系：与客户/群/标签同走**客户联系 token（scope=contact）**，直接继承
ExternalContactClient 复用 token 获取/频控/40014/42001 失效重放/网络异常分类
全套机制（本模块只声明群发相关路径与参数约束）。

回执语义（口径固化，联调用）：
- get_groupmsg_task：按 msgid 分页返回成员级任务状态 detail_list，
  每项 {sender_userid, status, send_time}：
  0 待发送 / 1 已发送 / 2 因客户不是好友失败 / 3 因客户已经收到失败 /
  4 因客户已经收到其他消息失败（24h 内收不到等）
- get_groupmsg_send_result：按 msgid + userid 分页返回触达明细 send_list，
  每项 {external_userid 或 chat_id, status, send_time}（状态码同上；
  group 场景目标键为 chat_id，single 场景为 external_userid）

安全约束：secret/token 仅内存；异常消息脱敏；请求体含文本/附件业务字段，
不含 secret/token 等敏感明文。
"""
import logging
from typing import Any, Dict, List, Optional

from wecom_client.contacts import WeComApiError
from wecom_client.externalcontact import ExternalContactClient

logger = logging.getLogger("wecom.groupmsg")

# 群发接口路径（相对 WECOM_API_BASE，全部 POST）
ADD_MSG_TEMPLATE_PATH = "/cgi-bin/externalcontact/add_msg_template"
GROUPMSG_LIST_V2_PATH = "/cgi-bin/externalcontact/get_groupmsg_list_v2"
GROUPMSG_TASK_PATH = "/cgi-bin/externalcontact/get_groupmsg_task"
GROUPMSG_SEND_RESULT_PATH = "/cgi-bin/externalcontact/get_groupmsg_send_result"

# 群发约束常量（接口清单 §3.5 / §五；schemas.py 双保险同源）
MSG_TEXT_BYTE_LIMIT = 4000        # 文本 ≤4000 字节
MSG_ATTACHMENT_LIMIT = 9          # 附件 ≤9 个
MSG_CHAT_LIMIT = 2000             # chat_id_list ≤2000
MSG_EXTERNAL_LIMIT = 10000        # external_userid ≤1万

# 回执分页单页上限（企微口径）
GROUPMSG_PAGE_LIMIT = 1000


class GroupMsgClient(ExternalContactClient):
    """批量群发客户端：创建群发任务 + 回执拉取（成员任务 + 触达明细）。

    继承 ExternalContactClient（同 scope=contact token、同频控与失效重放），
    http_client / store / rate_limiter 可注入，便于单测 mock。

    ⚠️ add_msg_template 成功 ≠ 发送完成：仅表示任务创建（返回 msgid），
    成员确认与发送进度需经 get_groupmsg_task / get_groupmsg_send_result 轮询。
    """

    # ------------------------------------------------------------------
    # 创建群发任务
    # ------------------------------------------------------------------
    async def add_msg_template(
        self,
        chat_type: str,
        text: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        external_userid: Optional[List[str]] = None,
        chat_id_list: Optional[List[str]] = None,
        sender: Optional[str] = None,
        allow_select: bool = True,
        tag_filter: Optional[List[List[str]]] = None,
    ) -> Dict[str, Any]:
        """创建群发任务：POST externalcontact/add_msg_template。

        返回 {"msgid": "..."}（调用成功仅代表任务创建，非发送完成）。

        前置强制（防越限出站）：
        - chat_type 仅 single / group
        - group：sender 必填；chat_id_list ≤2000；external_userid 不可传
        - single：external_userid ≤1万；chat_id_list 不可传
        - text 与 attachments 至少一项；text ≤4000 字节（UTF-8）；附件 ≤9
        - tag_filter：[[tag_id,...],...] 组内 OR、组间 AND（本地固化口径，
          透传企微时按 tag_filter → [{fuzzy: false, tag_id: [...]}] 组间 AND 展开）
        """
        if chat_type not in ("single", "group"):
            raise WeComApiError(None, f"非法 chat_type: {chat_type}", "unknown")
        attachments = attachments or []
        external_userid = external_userid or []
        chat_id_list = chat_id_list or []

        # 圈选互斥前置（QA W7 S1-P2：与 schemas.py 矩阵口径一致，双保险）——
        # tag_filter 与指定目标并存属意图歧义，超限/歧义一律不出站直接抛错
        if tag_filter and (external_userid or chat_id_list):
            raise WeComApiError(
                None, "tag_filter 与指定目标（external_userid/chat_id_list）圈选互斥", "unknown"
            )

        text_bytes = len((text or "").encode("utf-8"))
        if not (text or "").strip() and not attachments:
            raise WeComApiError(None, "text 与 attachments 不可同时为空", "unknown")
        if text_bytes > MSG_TEXT_BYTE_LIMIT:
            raise WeComApiError(
                None, f"文本超限：{text_bytes} 字节 > {MSG_TEXT_BYTE_LIMIT} 字节", "unknown"
            )
        if len(attachments) > MSG_ATTACHMENT_LIMIT:
            raise WeComApiError(
                None, f"附件超限：{len(attachments)} > {MSG_ATTACHMENT_LIMIT}", "unknown"
            )
        if chat_type == "single":
            if chat_id_list:
                raise WeComApiError(None, "chat_type=single 不可传 chat_id_list", "unknown")
            if len(external_userid) > MSG_EXTERNAL_LIMIT:
                raise WeComApiError(
                    None, f"external_userid 超限：{len(external_userid)} > {MSG_EXTERNAL_LIMIT}", "unknown"
                )
            body: Dict[str, Any] = {
                "chat_type": "single",
                "allow_select": bool(allow_select),
            }
            if external_userid:
                body["external_userid"] = list(external_userid)
        else:
            if external_userid:
                raise WeComApiError(None, "chat_type=group 不可传 external_userid", "unknown")
            if not sender:
                raise WeComApiError(None, "chat_type=group 必须指定 sender", "unknown")
            if len(chat_id_list) > MSG_CHAT_LIMIT:
                raise WeComApiError(
                    None, f"chat_id_list 超限：{len(chat_id_list)} > {MSG_CHAT_LIMIT}", "unknown"
                )
            body = {
                "chat_type": "group",
                "sender": sender,
                "allow_select": bool(allow_select),
            }
            if chat_id_list:
                body["chat_id_list"] = list(chat_id_list)
        if text:
            body["text"] = {"content": text}
        if attachments:
            body["attachments"] = [dict(a) for a in attachments]
        if tag_filter:
            # 本地口径 [[tag_id,...],...]（组内 OR、组间 AND）→ 企微 tag_filter
            # 结构为组列表 [{fuzzy, tag_id: [...]}]，组间即 AND 语义（联调固化）
            body["tag_filter"] = {
                "group": [{"fuzzy": False, "tag_id": list(g)} for g in tag_filter if g]
            }

        data = await self._request("POST", ADD_MSG_TEMPLATE_PATH, None, body)
        return {"msgid": str(data.get("msgid") or "")}

    # ------------------------------------------------------------------
    # 回执拉取：群发记录列表（本包暂不依赖，联调/对账备用）
    # ------------------------------------------------------------------
    async def get_groupmsg_list_v2(
        self,
        chat_type: str = "single",
        start_time: int = 0,
        end_time: int = 0,
        creator: Optional[str] = None,
        filter_type: int = 0,
        cursor: str = "",
        limit: int = GROUPMSG_PAGE_LIMIT,
    ) -> Dict[str, Any]:
        """获取群发记录列表（单页）：POST externalcontact/get_groupmsg_list_v2。

        - start/end_time：unix 秒时间戳（0 = 不限）
        - creator：创建成员 userid；filter_type 0 全部 / 1 仅本应用创建
        - 返回 {"group_msg_list": [{"msgid", "creator", "create_time",
          "create_type", "chat_type"}], "next_cursor": "..."}
        """
        body: Dict[str, Any] = {
            "chat_type": chat_type,
            "filter": int(filter_type),
            "cursor": cursor or "",
            "limit": min(int(limit), GROUPMSG_PAGE_LIMIT),
        }
        if start_time:
            body["start_time"] = int(start_time)
        if end_time:
            body["end_time"] = int(end_time)
        if creator:
            body["creator"] = creator
        data = await self._request("POST", GROUPMSG_LIST_V2_PATH, None, body)
        return {
            "group_msg_list": data.get("group_msg_list") or [],
            "next_cursor": data.get("next_cursor") or "",
        }

    # ------------------------------------------------------------------
    # 回执拉取：成员级任务状态
    # ------------------------------------------------------------------
    async def get_groupmsg_task(
        self, msgid: str, cursor: str = "", limit: int = GROUPMSG_PAGE_LIMIT
    ) -> Dict[str, Any]:
        """拉取群发任务的成员级状态（单页）：POST get_groupmsg_task?msgid=。

        - msgid：add_msg_template 返回的任务 id（query 参数）
        - 返回 {"detail_list": [{"sender_userid", "status", "send_time"}],
          "next_cursor": "..."}；status 语义：
          0 待发送 / 1 已发送 / 2 因客户不是好友失败 / 3 因客户已经收到失败 /
          4 因客户已经收到其他消息失败（24h 内收不到等）
        - 状态机推进依据：sent/pending/failed 由本结果聚合计算
        """
        if not msgid:
            raise WeComApiError(None, "get_groupmsg_task 需要提供 msgid", "unknown")
        data = await self._request(
            "POST", GROUPMSG_TASK_PATH, {"msgid": msgid},
            {"cursor": cursor or "", "limit": min(int(limit), GROUPMSG_PAGE_LIMIT)},
        )
        return {
            "detail_list": data.get("detail_list") or [],
            "next_cursor": data.get("next_cursor") or "",
        }

    # ------------------------------------------------------------------
    # 回执拉取：触达明细
    # ------------------------------------------------------------------
    async def get_groupmsg_send_result(
        self, msgid: str, userid: str, cursor: str = "", limit: int = GROUPMSG_PAGE_LIMIT
    ) -> Dict[str, Any]:
        """拉取某成员的触达明细（单页）：POST get_groupmsg_send_result?msgid=&userid=。

        - msgid + userid 均 query 参数（userid 为发送成员）
        - 返回 {"send_list": [{"external_userid" 或 "chat_id", "status",
          "send_time"}], "next_cursor": "..."}；状态码同成员任务口径
          （0 待发送 / 1 已发送 / 2-4 失败态）
        - 目标键解析：single → external_userid；group → chat_id（落库
          target_key 非空列，调用方负责归一）
        """
        if not msgid or not userid:
            raise WeComApiError(
                None, "get_groupmsg_send_result 需要提供 msgid 与 userid", "unknown"
            )
        data = await self._request(
            "POST", GROUPMSG_SEND_RESULT_PATH, {"msgid": msgid, "userid": userid},
            {"cursor": cursor or "", "limit": min(int(limit), GROUPMSG_PAGE_LIMIT)},
        )
        return {
            "send_list": data.get("send_list") or [],
            "next_cursor": data.get("next_cursor") or "",
        }
