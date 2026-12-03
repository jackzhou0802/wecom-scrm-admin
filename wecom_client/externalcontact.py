# -*- coding: utf-8 -*-
"""企微「客户联系」外部联系人 API 封装（防腐层，W4）。

规范来源：
- 《接口对接清单》§二/§3.1/§3.2：get_follow_user_list、externalcontact/list、
  externalcontact/get、externalcontact/batch/get_by_user
- 《同步引擎设计》§3.2 客户同步流程与坑位（cursor 分页 ≤100/页、批量 ≤100、
  list 返回员工-客户关系需去重、单查 get 返回完整标签名而批量仅 tag_id）
- 《评估报告》R3：自研轻量防腐层，业务代码禁止直接拼 URL

token 体系：全部调用走 TokenStore 的**客户联系 token（scope=contact）**，
与通讯录（scope=app）严格隔离（接口清单 §一）。

安全约束：
- secret / access_token 仅存在于内存；异常消息经 sanitize_errmsg 脱敏
- 40014/42001（token 失效）→ 主动失效缓存并重放一次
- 出站前经 RateLimiter 频控（可注入）
"""
import logging
from typing import Any, Dict, List, Optional

import httpx

from wecom_client.contacts import WeComApiError, decode_response_json, sanitize_errmsg
from wecom_client.rate_limit import RateLimiter
from wecom_client.token import (
    HTTP_TIMEOUT_SECONDS,
    WECOM_API_BASE,
    TokenStore,
    classify_error,
    token_store,
)

logger = logging.getLogger("wecom.externalcontact")

# 客户联系接口路径（相对 WECOM_API_BASE）
FOLLOW_USER_LIST_PATH = "/cgi-bin/externalcontact/get_follow_user_list"
CONTACT_LIST_PATH = "/cgi-bin/externalcontact/list"
CONTACT_GET_PATH = "/cgi-bin/externalcontact/get"
CONTACT_BATCH_GET_PATH = "/cgi-bin/externalcontact/batch/get_by_user"

# 客户联系 token 的 scope 标识（区别于通讯录 scope=app）
CONTACT_TOKEN_SCOPE = "contact"

# 接口分页/批量上限（同步引擎设计 §3.2 / 接口清单 §五）
LIST_PAGE_LIMIT = 100          # externalcontact/list 每页 ≤100
BATCH_MEMBER_LIMIT = 100       # batch/get_by_user 一次 ≤100 个成员
BATCH_PAGE_LIMIT = 100         # batch/get_by_user 每页返回 ≤100 个联系人


class ExternalContactClient:
    """外部联系人客户端：成员白名单 + 客户列表/详情/批量详情封装。

    http_client / store / rate_limiter 均可注入，便于单测 mock（不依赖真实凭证）。
    """

    def __init__(
        self,
        config_id: int,
        corp_id: str,
        contact_secret: str,
        *,
        http_client: Optional[httpx.AsyncClient] = None,
        store: Optional[TokenStore] = None,
        rate_limiter: Optional[RateLimiter] = None,
    ) -> None:
        self._config_id = int(config_id)
        self._corp_id = corp_id
        self._contact_secret = contact_secret  # 仅内存持有，绝不落日志
        self._http = http_client
        self._store = store or token_store
        self._rate_limiter = rate_limiter

    # ------------------------------------------------------------------
    # 底层请求：token 获取 → 频控 → 出站 → errcode 分类（GET / POST 双通道）
    # ------------------------------------------------------------------
    async def _get_token(self) -> str:
        token_result = await self._store.get_valid_token(
            self._config_id, CONTACT_TOKEN_SCOPE, self._corp_id, self._contact_secret
        )
        if not token_result.success or not token_result.access_token:
            raise WeComApiError(
                token_result.errcode, token_result.errmsg, token_result.error_type
            )
        return token_result.access_token

    async def _request(self, method: str, path: str,
                       params: Optional[Dict[str, Any]] = None,
                       json_body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """请求企微 API 并解析 JSON；40014/42001 失效缓存后重放一次。"""
        last_error: Optional[WeComApiError] = None
        for attempt in range(2):
            token = await self._get_token()
            merged = dict(params or {})
            merged["access_token"] = token
            url = f"{WECOM_API_BASE}{path}"

            limiter = self._rate_limiter
            try:
                if limiter is not None:
                    async with limiter:
                        data = await self._do_send(method, url, merged, json_body)
                else:
                    data = await self._do_send(method, url, merged, json_body)
            except WeComApiError:
                raise

            errcode = data.get("errcode")
            if errcode in (40014, 42001) and attempt == 0:
                # token 失效（被其它系统顶掉等）：失效缓存后重放一次
                self._store.invalidate(self._config_id, CONTACT_TOKEN_SCOPE)
                logger.warning("客户联系 token 失效(errcode=%s)，已失效缓存并重放一次", errcode)
                last_error = WeComApiError(errcode, data.get("errmsg"), classify_error(errcode))
                continue
            if errcode not in (None, 0):
                raise WeComApiError(errcode, data.get("errmsg"), classify_error(errcode))
            return data
        # 理论不可达（第二次循环必 raise 或 return）
        raise last_error or WeComApiError(None, "未知请求失败", "unknown")

    async def _do_send(self, method: str, url: str,
                       params: Dict[str, Any],
                       json_body: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """执行出站请求（注入 client 或临时创建）。网络异常归类 network_error。"""
        try:
            if self._http is not None:
                if method == "POST":
                    resp = await self._http.post(url, params=params, json=json_body,
                                                 timeout=HTTP_TIMEOUT_SECONDS)
                else:
                    resp = await self._http.get(url, params=params,
                                                timeout=HTTP_TIMEOUT_SECONDS)
            else:
                async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                    if method == "POST":
                        resp = await client.post(url, params=params, json=json_body)
                    else:
                        resp = await client.get(url, params=params)
        except httpx.TimeoutException:
            raise WeComApiError(None, "请求企微超时（10s）", "network_error") from None
        except httpx.HTTPError as exc:
            # 日志只记异常类型，不记请求参数（防 token/secret 泄漏）
            raise WeComApiError(
                None, f"连接企微失败（{type(exc).__name__}）", "network_error"
            ) from None
        try:
            return decode_response_json(resp)
        except ValueError as exc:
            raise WeComApiError(None, "企微响应非 JSON", "network_error") from exc

    # ------------------------------------------------------------------
    # 业务接口封装
    # ------------------------------------------------------------------
    async def get_follow_user_list(self) -> List[Dict[str, Any]]:
        """获取配置了客户联系功能的成员白名单：GET get_follow_user_list。

        企微实际返回 userid 字符串数组；单测 mock 可能返回 ``{"userid": ...}``。
        统一成含 userid 的字典列表，失败抛 WeComApiError。
        """
        data = await self._request("GET", FOLLOW_USER_LIST_PATH)
        raw = data.get("follow_user") or []
        users: List[Dict[str, Any]] = []
        for item in raw:
            if isinstance(item, str):
                if item:
                    users.append({"userid": item})
            elif isinstance(item, dict) and item.get("userid"):
                users.append(item)
        return users

    async def list_contacts(self, userid: str, cursor: str = "") -> Dict[str, Any]:
        """获取成员的客户列表（单页）：GET externalcontact/list?userid=&cursor=。

        返回 {"external_userid": [...], "next_cursor": "..."}。
        注意：返回的是「员工-客户」关系，同一客户被多成员跟进会在不同成员下重复，
        按 external_userid 去重（数据库设计 §4.1）。调用方负责 cursor 分页循环。
        """
        try:
            data = await self._request(
                "GET", CONTACT_LIST_PATH,
                {"userid": userid, "cursor": cursor or "", "limit": LIST_PAGE_LIMIT},
            )
        except WeComApiError as exc:
            # 84061：该成员没有外部客户，企微用错误码表示空名单
            if exc.errcode == 84061:
                return {"external_userid": [], "next_cursor": ""}
            raise
        return {
            "external_userid": data.get("external_userid") or [],
            "next_cursor": data.get("next_cursor") or "",
        }

    async def get_contact(self, external_userid: str) -> Dict[str, Any]:
        """获取客户详情（单查）：GET externalcontact/get?external_userid=。

        返回完整详情（external_contact + follow_user[]，单查返回完整标签名）。
        """
        data = await self._request(
            "GET", CONTACT_GET_PATH, {"external_userid": external_userid}
        )
        return data

    async def batch_get_by_user(self, userid_list: List[str], cursor: str = "") -> Dict[str, Any]:
        """批量获取客户详情：POST externalcontact/batch/get_by_user。

        - userid_list 一次 ≤100 个成员（BATCH_MEMBER_LIMIT，调用方负责分批）
        - 返回 {"external_contact_list": [...], "next_cursor": "..."}，
          每项为 {"external_contact": {...}, "follow_info": {...}}
        - 坑位：批量仅返回 tag_id（无标签名），标签名需单查 get 或标签库映射（W5）
        """
        if len(userid_list) > BATCH_MEMBER_LIMIT:
            raise WeComApiError(
                None, f"batch/get_by_user 单次最多 {BATCH_MEMBER_LIMIT} 个成员", "unknown"
            )
        data = await self._request(
            "POST", CONTACT_BATCH_GET_PATH,
            None,
            {"userid_list": list(userid_list), "cursor": cursor or "", "limit": BATCH_PAGE_LIMIT},
        )
        return {
            "external_contact_list": data.get("external_contact_list") or [],
            "next_cursor": data.get("next_cursor") or "",
        }
