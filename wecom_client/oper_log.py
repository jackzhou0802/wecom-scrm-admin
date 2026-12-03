# -*- coding: utf-8 -*-
"""企微「成员操作日志」API 封装（防腐层，接口 100178）。

规范来源：
- OPER_LOG_tech_2026-11-27.md §2：继承 ContactsClient（scope=app 自建应用 token，
  复用 token 获取/频控/40014/42001 失效重放），镜像 GET 通道补 POST 通道
- 《同步引擎设计》§5：token 单点缓存、不落库不落日志；异常消息经 sanitize_errmsg 脱敏

接口约束（官方文档 100178，OPER_LOG_tech §2）：
- 跨度 ≤7 天、回溯 ≤180 天、limit ≤400/页、限频 600 次/分钟
- 请求：POST /cgi-bin/security/member_oper_log/list {start_time, end_time, cursor, limit}
- 响应：{has_more, next_cursor, record_list: [...]}（兼容 op_list/log_list 键名）
- 前置配置：企微管理后台把应用加入「获取成员操作记录」可调用列表 + 可见范围全员，
  未配置时返回权限类 errcode（任务 fail 落台账，不算静默失败）
"""
import logging
from typing import Any, Dict, Optional

import httpx

from wecom_client.contacts import ContactsClient
from wecom_client.token import (
    HTTP_TIMEOUT_SECONDS,
    WECOM_API_BASE,
    classify_error,
)

logger = logging.getLogger("wecom.oper_log")

# 成员操作日志接口路径（相对 WECOM_API_BASE）
OPER_LOG_PATH = "/cgi-bin/security/member_oper_log/list"

# 接口硬约束（越界直接前置拦截，不发出站请求）
OPER_LOG_MAX_WINDOW_DAYS = 7
OPER_LOG_MAX_LIMIT = 400


class OperLogClient(ContactsClient):
    """成员操作日志客户端：继承 ContactsClient，新增 POST 请求通道。

    GET 通道（department/list、user/simplelist——成员快照刷新用）全部复用父类；
    POST 通道镜像父类 _request 的「token 获取 → 频控 → 出站 → errcode 分类 →
    失效重放」流程，http_client/store/rate_limiter 注入口径与父类一致。
    """

    async def _request_post(
        self, path: str, body: Dict[str, Any], timeout: float = HTTP_TIMEOUT_SECONDS
    ) -> Dict[str, Any]:
        """POST 请求企微 API 并解析 JSON（镜像 contacts._request 流程）。"""
        from wecom_client.contacts import CONTACTS_TOKEN_SCOPE  # 延迟导入避免循环依赖

        last_error: Optional[Exception] = None
        for attempt in range(2):
            token_result = await self._store.get_valid_token(
                self._config_id, CONTACTS_TOKEN_SCOPE, self._corp_id, self._app_secret
            )
            if not token_result.success or not token_result.access_token:
                from wecom_client.contacts import WeComApiError

                raise WeComApiError(
                    token_result.errcode, token_result.errmsg, token_result.error_type
                )

            # access_token 必须放 URL query（企微 API 统一口径）：放 body 会得到
            # errcode=41001 access_token missing（2026-11-30 线上 #857 全片失败实证）
            token = token_result.access_token
            url = f"{WECOM_API_BASE}{path}?access_token={token}"

            limiter = self._rate_limiter
            if limiter is not None:
                async with limiter:
                    data = await self._do_post(url, dict(body or {}), timeout)
            else:
                data = await self._do_post(url, dict(body or {}), timeout)

            errcode = data.get("errcode")
            if errcode in (40014, 42001) and attempt == 0:
                # token 失效（被其它系统顶掉等）：失效缓存后重放一次
                self._store.invalidate(self._config_id, CONTACTS_TOKEN_SCOPE)
                logger.warning("操作日志 token 失效(errcode=%s)，已失效缓存并重放一次", errcode)
                from wecom_client.contacts import WeComApiError

                last_error = WeComApiError(errcode, data.get("errmsg"), classify_error(errcode))
                continue
            if errcode not in (None, 0):
                from wecom_client.contacts import WeComApiError

                raise WeComApiError(errcode, data.get("errmsg"), classify_error(errcode))
            return data
        # 理论不可达（第二次循环必 raise 或 return）
        raise last_error or Exception("未知请求失败")  # noqa: TRY002

    async def _do_post(
        self, url: str, body: Dict[str, Any], timeout: float = HTTP_TIMEOUT_SECONDS
    ) -> Dict[str, Any]:
        """执行出站 POST（自建 client 或复用注入的 client）。网络异常归类 network_error。"""
        from wecom_client.contacts import WeComApiError, decode_response_json

        try:
            if self._http is not None:
                resp = await self._http.post(url, json=body, timeout=timeout)
            else:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    resp = await client.post(url, json=body)
        except httpx.TimeoutException:
            raise WeComApiError(None, f"请求企微超时（{int(timeout)}s）", "network_error") from None
        except httpx.HTTPError as exc:
            # 日志只记异常类型，不记请求参数（防 token/secret 泄漏）
            raise WeComApiError(
                None, f"连接企微失败（{type(exc).__name__}）", "network_error"
            ) from None
        try:
            return decode_response_json(resp)
        except ValueError as exc:
            raise WeComApiError(None, "企微响应非 JSON", "network_error") from exc

    async def get_member_oper_log(
        self,
        start_time: int,
        end_time: int,
        cursor: str = "",
        limit: int = OPER_LOG_MAX_LIMIT,
    ) -> Dict[str, Any]:
        """拉取成员操作日志一页：POST security/member_oper_log/list。

        - start_time/end_time：秒级时间戳（闭区间）；跨度 >7 天直接抛 ValueError
        - limit：每页条数（接口上限 400，越界钳制）
        - 返回 {"has_more": bool, "next_cursor": str, "op_list": [...]}
  （官方键 record_list，兼容 op_list/log_list；errcode 非 0 抛 WeComApiError）
        """
        if int(limit) > OPER_LOG_MAX_LIMIT:
            limit = OPER_LOG_MAX_LIMIT
        if int(end_time) - int(start_time) > OPER_LOG_MAX_WINDOW_DAYS * 86400:
            raise ValueError(
                f"操作日志查询跨度超过 {OPER_LOG_MAX_WINDOW_DAYS} 天上限（100178 接口约束）"
            )
        data = await self._request_post(
            OPER_LOG_PATH,
            {
                "start_time": int(start_time),
                "end_time": int(end_time),
                "cursor": str(cursor or ""),
                "limit": int(limit),
            },
        )
        # 官方响应键 = record_list（100178 文档实证，2026-11-30 联调）；
        # op_list / log_list 为历史兼容兜底
        items = data.get("record_list")
        if items is None:
            items = data.get("op_list")
        if items is None:
            items = data.get("log_list")
        return {
            "has_more": bool(data.get("has_more")),
            "next_cursor": str(data.get("next_cursor") or ""),
            "op_list": [x for x in (items or []) if isinstance(x, dict)],
        }
