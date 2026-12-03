# -*- coding: utf-8 -*-
"""企微通讯录 API 封装（防腐层）。

规范来源：
- 《接口对接清单》§一：通讯录（department/list、user/simplelist、user/list、user/get）
  必须使用「自建应用 secret」获取的 access_token（与客户联系 secret 体系隔离，不可混用）
- 《同步引擎设计》§5：token 单点缓存、提前 10 分钟刷新、不落库不落日志
- 《评估报告》R3：核心链路自研轻量防腐层，业务代码禁止直接拼 URL

安全约束：
- secret / access_token 仅存在于内存；任何异常消息、日志均经 sanitize_errmsg 脱敏
- 40014/42001（token 失效）→ 主动失效缓存并重放一次（单飞刷新在 TokenStore 内完成）
"""
import json
import logging
import re
from typing import Any, Dict, List, Optional

import httpx

from wecom_client.rate_limit import RateLimiter
from wecom_client.token import (
    HTTP_TIMEOUT_SECONDS,
    WECOM_API_BASE,
    TokenStore,
    classify_error,
    token_store,
)

logger = logging.getLogger("wecom.contacts")

# 通讯录接口路径（相对 WECOM_API_BASE）
DEPARTMENT_LIST_PATH = "/cgi-bin/department/list"
USER_SIMPLELIST_PATH = "/cgi-bin/user/simplelist"
USER_LIST_PATH = "/cgi-bin/user/list"
USER_GET_PATH = "/cgi-bin/user/get"

# 通讯录 token 的 scope 标识（区别于客户联系 scope）
CONTACTS_TOKEN_SCOPE = "app"

# 错误信息脱敏：剔除 query 参数形态的敏感值，并截断到 200 字符
_TOKEN_PATTERN = re.compile(r"access_token=[A-Za-z0-9_\-]+")
_SECRET_PATTERN = re.compile(r"corpsecret=[^&\\s]+", re.IGNORECASE)

# 「成员不存在」类错误码：60111 UserID 不存在（成员已离职/被删除、不在通讯录、
# 不在应用可见范围）。属对象级而非任务级错误——调用方应跳过该成员继续后续同步。
MEMBER_GONE_ERRCODES = frozenset({60111})
_MEMBER_GONE_PATTERN = re.compile(r"userid\s+not\s+found", re.IGNORECASE)


def sanitize_errmsg(msg: Optional[str], limit: int = 200) -> Optional[str]:
    """错误信息脱敏：任何 token/secret 形态的子串替换为 ***，超长截断。"""
    if not msg:
        return None
    s = _TOKEN_PATTERN.sub("access_token=***", msg)
    s = _SECRET_PATTERN.sub("corpsecret=***", s)
    return s[:limit]


class WeComApiError(Exception):
    """企微 API 调用失败（errcode 已分类，errmsg 已脱敏）。

    - error_type 取值与 token.py 的错误分类一致：token_expired / rate_limit /
      auth_error / network_error / unknown
    - retriable：仅 rate_limit 与 network_error 允许指数退避重试；
      auth_error（40013/40029 等）不可重试，直接失败（同步引擎设计 §4.2）
    """

    def __init__(self, errcode: Optional[int], errmsg: Optional[str], error_type: str) -> None:
        self.errcode = errcode
        self.errmsg = sanitize_errmsg(errmsg)
        self.error_type = error_type
        super().__init__(f"[{errcode}] {self.errmsg} ({error_type})")

    @property
    def retriable(self) -> bool:
        return self.error_type in ("rate_limit", "network_error")

    @property
    def member_gone(self) -> bool:
        """成员级「不存在」错误（离职/被删除/不在可见范围）：跳过该成员，不算任务失败。"""
        if self.errcode in MEMBER_GONE_ERRCODES:
            return True
        return bool(self.errmsg and _MEMBER_GONE_PATTERN.search(self.errmsg))


def decode_response_json(resp: httpx.Response) -> Any:
    """解析企微响应体为 JSON（所有出站客户端统一入口）。

    企微个别响应会夹带非法 UTF-8 字节（实测：客户 avatar 字段含 GBK 残字节），
    httpx 的 resp.json() 严格解码会抛 UnicodeDecodeError，整页被判成
    「企微响应非 JSON」——该页涉及的整批成员（≤100 人）全部同步失败。
    这里对非法字节用 U+FFFD 替换后继续解析：坏字段降级，好数据照常落库。

    仍会抛 ValueError 的情形：空响应体 / 真正的非 JSON（HTML 网关页等）。
    """
    raw = getattr(resp, "content", None)
    if raw is None:
        # 兼容仅实现 json() 的桩对象（单测 StubHttpClient）
        return resp.json()
    try:
        return json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        # 日志只记方法与路径（query 含 access_token，绝不打印完整 URL）
        req = getattr(resp, "request", None)
        logger.warning(
            "企微响应含非法 UTF-8 字节（%s 字节，%s %s），已替换为 U+FFFD 后继续解析",
            len(raw),
            req.method if req is not None else "?",
            req.url.path if req is not None else "?",
        )
        return json.loads(raw.decode("utf-8", errors="replace"))


class ContactsClient:
    """通讯录客户端：department/list + user 系列接口封装。

    全部调用走 TokenStore 的自建应用 token（scope=app），出站前经 RateLimiter 频控。
    http_client / store / rate_limiter 均可注入，便于单测 mock（不依赖真实凭证）。
    """

    def __init__(
        self,
        config_id: int,
        corp_id: str,
        app_secret: str,
        *,
        http_client: Optional[httpx.AsyncClient] = None,
        store: Optional[TokenStore] = None,
        rate_limiter: Optional[RateLimiter] = None,
    ) -> None:
        self._config_id = int(config_id)
        self._corp_id = corp_id
        self._app_secret = app_secret  # 仅内存持有，绝不落日志
        self._http = http_client
        self._store = store or token_store
        self._rate_limiter = rate_limiter

    # ------------------------------------------------------------------
    # 底层请求：token 获取 → 频控 → 出站 → errcode 分类
    # ------------------------------------------------------------------
    async def _request(
        self, path: str, params: Optional[Dict[str, Any]] = None, timeout: float = HTTP_TIMEOUT_SECONDS
    ) -> Dict[str, Any]:
        """GET 请求企微 API 并解析 JSON。

        - gettoken 失败（授权/网络）直接抛 WeComApiError（携带 errcode 分类）
        - 40014/42001：失效 token 缓存后重放一次（应用侧 token 被其它系统顶掉的场景）
        """
        last_error: Optional[WeComApiError] = None
        for attempt in range(2):
            token_result = await self._store.get_valid_token(
                self._config_id, CONTACTS_TOKEN_SCOPE, self._corp_id, self._app_secret
            )
            if not token_result.success or not token_result.access_token:
                raise WeComApiError(
                    token_result.errcode, token_result.errmsg, token_result.error_type
                )

            merged = dict(params or {})
            merged["access_token"] = token_result.access_token
            url = f"{WECOM_API_BASE}{path}"

            limiter = self._rate_limiter
            if limiter is not None:
                async with limiter:
                    data = await self._do_get(url, merged, timeout)
            else:
                data = await self._do_get(url, merged, timeout)

            errcode = data.get("errcode")
            if errcode in (40014, 42001) and attempt == 0:
                # token 失效（被其它系统顶掉等）：失效缓存后重放一次
                self._store.invalidate(self._config_id, CONTACTS_TOKEN_SCOPE)
                logger.warning("通讯录 token 失效(errcode=%s)，已失效缓存并重放一次", errcode)
                last_error = WeComApiError(errcode, data.get("errmsg"), classify_error(errcode))
                continue
            if errcode not in (None, 0):
                raise WeComApiError(errcode, data.get("errmsg"), classify_error(errcode))
            return data
        # 理论不可达（第二次循环必 raise 或 return）
        raise last_error or WeComApiError(None, "未知请求失败", "unknown")

    async def _do_get(self, url: str, params: Dict[str, Any], timeout: float = HTTP_TIMEOUT_SECONDS) -> Dict[str, Any]:
        """执行出站 GET（自建 client 或复用注入的 client）。网络异常归类 network_error。"""
        try:
            if self._http is not None:
                resp = await self._http.get(url, params=params, timeout=timeout)
            else:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    resp = await client.get(url, params=params)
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

    # ------------------------------------------------------------------
    # 业务接口封装
    # ------------------------------------------------------------------
    async def list_departments(self, dept_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """拉取部门树：GET /cgi-bin/department/list。

        dept_id 有值时只拉该部门及其全部下级（企微 id 参数，递归）；
        为空则拉全量。返回 id/name/parentid/order 等，失败抛 WeComApiError。
        """
        params = {"id": int(dept_id)} if dept_id else None
        data = await self._request(DEPARTMENT_LIST_PATH, params)
        return data.get("department") or []

    async def list_dept_user_simple(self, dept_id: int) -> List[Dict[str, Any]]:
        """拉取部门成员简要列表：GET /cgi-bin/user/simplelist?department_id=&fetch_child=0。

        注意（接口清单）：department_id=1 时返回根部门成员；成员多部门会在多个部门出现。
        """
        data = await self._request(
            USER_SIMPLELIST_PATH, {"department_id": int(dept_id), "fetch_child": 0}
        )
        return data.get("userlist") or []

    async def list_dept_user_detail(self, dept_id: int, fetch_child: int = 0) -> List[Dict[str, Any]]:
        """拉取部门成员详情：GET /cgi-bin/user/list。

        fetch_child=1 时一次返回该部门及全部下级成员；0 只返回本部门。
        同一成员多部门时 department 字段列出全部所属部门（去重依据）。
        """
        child = 1 if fetch_child else 0
        data = await self._request(
            USER_LIST_PATH,
            {"department_id": int(dept_id), "fetch_child": child},
            timeout=60.0 if child else HTTP_TIMEOUT_SECONDS,
        )
        return data.get("userlist") or []

    async def get_user(self, userid: str) -> Dict[str, Any]:
        """拉取单个成员详情：GET /cgi-bin/user/get?userid=。"""
        data = await self._request(USER_GET_PATH, {"userid": userid})
        return data
