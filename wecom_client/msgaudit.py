# -*- coding: utf-8 -*-
"""企微「会话内容存档」API 封装（防腐层，W11，方案 §2.2 / §7）。

规范来源：
- 官方文档 path/91774（会话内容存档 getchatdata / getmedia）
- chatarchive_backend_tasks.md §2.2

token 体系：会话存档 secret 是**独立凭证**，token scope 恒为 `chatarchive`，
与客户联系（scope=contact）/ 通讯录（scope=app）严格隔离——不复用 CONTACT_TOKEN_SCOPE。
复用的是**机制**（TokenStore 缓存/单飞 + RateLimiter 频控 + 40014/42001 失效重放 + 脱敏），
而非 contact 的 scope（共享知识 6）。

安全约束：
- secret / access_token 仅内存持有；异常消息经 sanitize_errmsg 脱敏
- getmedia 返回的媒体字节仅内存使用，落库前由调用方加密（本模块不落库、不落日志）
"""
import logging
import os
from typing import Any, Dict, Optional

import httpx

from wecom_client.contacts import WeComApiError, decode_response_json
from wecom_client.rate_limit import RateLimiter
from wecom_client.token import (
    HTTP_TIMEOUT_SECONDS,
    WECOM_API_BASE,
    TokenStore,
    classify_error,
    token_store,
)

logger = logging.getLogger("wecom.msgaudit")

# 会话内容存档接口路径（相对 WECOM_API_BASE）
MSGAUDIT_GET_CHATDATA_PATH = "/cgi-bin/msgaudit/getchatdata"
MSGAUDIT_GET_MEDIA_PATH = "/cgi-bin/msgaudit/getmedia"

# 会话存档 token 的 scope 标识（独立凭证，恒为 chatarchive）
CHATARCHIVE_TOKEN_SCOPE = "chatarchive"

# getchatdata 单页上限（官方 ≤1000）
CHATDATA_PAGE_LIMIT = 1000

# 默认分页大小（方案 §7.1「500~1000」，env 可调）
CHATDATA_DEFAULT_LIMIT = int(os.getenv("SCRM_CHATARCHIVE_PAGE_LIMIT", "500"))


class MsgAuditClient:
    """会话内容存档客户端：getchatdata（拉密文分页）/ getmedia（拉媒体原始字节）。

    http_client / store / rate_limiter 均可注入，便于单测 mock（不依赖真实凭证）。
    """

    def __init__(
        self,
        config_id: int,
        corp_id: str,
        archive_secret: str,
        *,
        http_client: Optional[httpx.AsyncClient] = None,
        store: Optional[TokenStore] = None,
        rate_limiter: Optional[RateLimiter] = None,
    ) -> None:
        self._config_id = int(config_id)
        self._corp_id = corp_id
        self._archive_secret = archive_secret  # 仅内存持有，绝不落日志
        self._http = http_client
        self._store = store or token_store
        self._rate_limiter = rate_limiter

    # ------------------------------------------------------------------
    # 底层请求：token 获取 → 频控 → 出站 → errcode 分类（POST 通道）
    # ------------------------------------------------------------------
    async def _get_token(self) -> str:
        """获取会话存档 token（scope 恒 chatarchive，独立凭证）。"""
        token_result = await self._store.get_valid_token(
            self._config_id, CHATARCHIVE_TOKEN_SCOPE, self._corp_id, self._archive_secret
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
                self._store.invalidate(self._config_id, CHATARCHIVE_TOKEN_SCOPE)
                logger.warning("会话存档 token 失效(errcode=%s)，已失效缓存并重放一次", errcode)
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
            resp = await self._post(method, url, params, json_body)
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

    async def _post(self, method: str, url: str,
                    params: Dict[str, Any],
                    json_body: Optional[Dict[str, Any]]) -> httpx.Response:
        """按方法发起出站请求（当前会话存档接口均为 POST）。"""
        if self._http is not None:
            if method == "POST":
                return await self._http.post(url, params=params, json=json_body,
                                             timeout=HTTP_TIMEOUT_SECONDS)
            return await self._http.get(url, params=params, timeout=HTTP_TIMEOUT_SECONDS)
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            if method == "POST":
                return await client.post(url, params=params, json=json_body)
            return await client.get(url, params=params)

    # ------------------------------------------------------------------
    # 业务接口封装
    # ------------------------------------------------------------------
    async def getchatdata(self, seq: int, limit: int = CHATDATA_DEFAULT_LIMIT) -> Dict[str, Any]:
        """拉取会话存档密文分页：POST getchatdata。

        Args:
            seq: 起始消息序号（从 0 开始递增，本端游标）。
            limit: 单页条数（默认 500，官方 ≤1000）。

        Returns:
            归一化结构 ``{"errcode": int, "chatdata": [...], "next_seq": int}``。
            ``next_seq`` 取企微响应 ``next_seq``；缺失时回退为「本页最大 seq + 1」
            （无消息则回退为入参 seq，调用方按空页 break 不推进游标）。

        Raises:
            WeComApiError: token 失效/鉴权/频控重试后仍失败/网络异常。
        """
        limit = max(1, min(int(limit), CHATDATA_PAGE_LIMIT))
        data = await self._request(
            "POST", MSGAUDIT_GET_CHATDATA_PATH,
            None,
            {"seq": int(seq), "limit": limit},
        )
        chatdata = data.get("chatdata") or []
        next_seq = data.get("next_seq")
        if next_seq is None:
            seqs = [
                int(c.get("seq") or 0)
                for c in chatdata
                if isinstance(c, dict) and c.get("seq") is not None
            ]
            next_seq = (max(seqs) + 1) if seqs else int(seq)
        return {
            "errcode": data.get("errcode") or 0,
            "chatdata": chatdata,
            "next_seq": int(next_seq),
        }

    async def getmedia(self, sdkfileid: str) -> bytes:
        """拉取媒体文件原始字节：POST getmedia。

        Args:
            sdkfileid: 消息明文中 media 的 sdkfileid。

        Returns:
            媒体文件原始字节（仅内存，落库前由调用方加密）。

        Raises:
            WeComApiError: token 失效/鉴权/频控重试后仍失败/网络异常。
        """
        last_error: Optional[WeComApiError] = None
        for attempt in range(2):
            token = await self._get_token()
            url = f"{WECOM_API_BASE}{MSGAUDIT_GET_MEDIA_PATH}"
            params = {"access_token": token}

            limiter = self._rate_limiter
            try:
                if limiter is not None:
                    async with limiter:
                        resp = await self._post("POST", url, params, {"sdkfileid": sdkfileid})
                else:
                    resp = await self._post("POST", url, params, {"sdkfileid": sdkfileid})
            except httpx.TimeoutException:
                raise WeComApiError(None, "请求企微超时（10s）", "network_error") from None
            except httpx.HTTPError as exc:
                raise WeComApiError(
                    None, f"连接企微失败（{type(exc).__name__}）", "network_error"
                ) from None

            raw = resp.content
            # 成功返回二进制媒体；失败返回 JSON {"errcode","errmsg"}，尝试解析判定
            try:
                data = resp.json()
            except ValueError:
                return raw  # 非 JSON = 媒体二进制
            errcode = data.get("errcode") if isinstance(data, dict) else None
            if errcode in (40014, 42001) and attempt == 0:
                self._store.invalidate(self._config_id, CHATARCHIVE_TOKEN_SCOPE)
                logger.warning("会话存档 token 失效(errcode=%s)，已失效缓存并重放一次", errcode)
                last_error = WeComApiError(errcode, data.get("errmsg"), classify_error(errcode))
                continue
            if errcode not in (None, 0):
                raise WeComApiError(errcode, data.get("errmsg"), classify_error(errcode))
            return raw
        raise last_error or WeComApiError(None, "未知请求失败", "unknown")
