# -*- coding: utf-8 -*-
"""企微 gettoken 封装 + token 缓存/单飞管理（防腐层）。

规范来源：
- 《接口对接清单》§一：GET /cgi-bin/gettoken?corpid=&corpsecret=，token 7200s，重复获取旧 token 立即失效
- 《评估报告》§3.1：token 按 {config_id}:{scope} 缓存、提前 10 分钟刷新、single-flight、不落库不落日志

本切片为单实例开发形态，缓存用进程内存实现；接口形态按报告 §3.1 预留，
阶段二接入 Redis 时只需替换 TokenStore 实现，调用方不变。
"""
import asyncio
import os
import threading
import time
import weakref
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import httpx

# 企微 API 基地址（内网部署时经 DMZ 正向代理出站，代理配置见报告 §3.2；
# SCRM_WECOM_API_BASE 环境变量可覆盖——联调指向内网网关/测试 mock 用，生产留默认）
WECOM_API_BASE = os.getenv("SCRM_WECOM_API_BASE", "https://qyapi.weixin.qq.com")
GET_TOKEN_PATH = "/cgi-bin/gettoken"

# 出站调用统一超时 10 秒
HTTP_TIMEOUT_SECONDS = 10.0

# token 有效期 7200s，提前 600s（10 分钟）刷新
TOKEN_TTL_SECONDS = 7200
TOKEN_REFRESH_AHEAD_SECONDS = 600

# ---------------------------------------------------------------------------
# 错误码分类字典（报告 §3.1：错误分级，固化为字典）
#   token_expired  -> 强制刷新一次重试（40014/42001）
#   rate_limit     -> 退避重试（45009/45033）
#   auth_error     -> 不重试、告警、任务标记失败（40029 等 secret/权限类错误）
#   network_error  -> 本地网络异常（超时/连接失败）
# ---------------------------------------------------------------------------
ERROR_CODE_DICT: Dict[int, str] = {
    40014: "token_expired",
    42001: "token_expired",
    45009: "rate_limit",
    45033: "rate_limit",
    40001: "auth_error",
    40013: "auth_error",  # invalid corpid
    40029: "auth_error",
    40056: "auth_error",
    40057: "auth_error",
    60020: "auth_error",
}
ERROR_TYPE_LABEL: Dict[str, str] = {
    "success": "成功",
    "token_expired": "token 失效",
    "rate_limit": "接口频控",
    "auth_error": "鉴权/权限错误",
    "network_error": "网络异常",
    "unknown": "未知错误",
}


@dataclass
class TokenResult:
    """gettoken 调用结果（不含 secret/token 明文的日志安全对象）。"""

    success: bool
    errcode: Optional[int]
    errmsg: Optional[str]
    error_type: str  # success / token_expired / rate_limit / auth_error / network_error / unknown
    elapsed_ms: int
    access_token: Optional[str] = None  # 仅内存使用，绝不落日志/落库

    @property
    def error_type_label(self) -> str:
        return ERROR_TYPE_LABEL.get(self.error_type, self.error_type)


def classify_error(errcode: Optional[int]) -> str:
    """按企微 errcode 映射错误分类。errcode=0 视为 success。"""
    if errcode == 0:
        return "success"
    return ERROR_CODE_DICT.get(errcode or -1, "unknown")


async def fetch_token(corp_id: str, corp_secret: str) -> TokenResult:
    """调用企微 gettoken 验证/获取 access_token。

    - httpx 异步出站，统一 10s 超时
    - 网络/超时异常归类 network_error，给友好 errmsg
    - secret 明文仅存在于本函数栈内存，绝不写入日志或返回值
    """
    start = time.perf_counter()
    params = {"corpid": corp_id, "corpsecret": corp_secret}
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            resp = await client.get(f"{WECOM_API_BASE}{GET_TOKEN_PATH}", params=params)
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            data = resp.json()
    except httpx.TimeoutException:
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        return TokenResult(
            success=False, errcode=None, errmsg="连接企微超时（10s），请检查出站网络/代理配置",
            error_type="network_error", elapsed_ms=elapsed_ms,
        )
    except httpx.HTTPError as exc:
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        # 日志只记异常类型，不记请求参数（防 secret 泄漏）
        return TokenResult(
            success=False, errcode=None,
            errmsg=f"连接企微失败（{type(exc).__name__}），请检查出站网络",
            error_type="network_error", elapsed_ms=elapsed_ms,
        )

    errcode: Optional[int] = data.get("errcode")
    errmsg: Optional[str] = data.get("errmsg")
    if errcode == 0:
        return TokenResult(
            success=True, errcode=0, errmsg=errmsg or "ok", error_type="success",
            elapsed_ms=elapsed_ms, access_token=data.get("access_token"),
        )
    return TokenResult(
        success=False, errcode=errcode, errmsg=errmsg,
        error_type=classify_error(errcode), elapsed_ms=elapsed_ms,
    )


class TokenStore:
    """token 进程内存缓存 + single-flight（阶段一单实例形态）。

    接口形态对齐报告 §3.1「token 按 config_id+scope 缓存 + 提前 10 分钟刷新 + 单飞」，
    阶段二接 Redis 时替换为 RedisStore 实现同一三个方法，调用方无需改动。

    并发加固（性能审查 2026-11-26 P1-3）：缓存与锁字典的保护改用 threading.Lock
    （loop 无关）——cron 任务每次 asyncio.run 新建事件循环，asyncio.Lock 首次
    acquire 绑定 loop，跨 loop 复用会抛 RuntimeError。single-flight 锁按事件循环
    弱引用惰性建锁：同 loop 内并发保证单飞（主场景：任务协程并发取 token），
    跨 loop 由缓存双重检查兜底（cron 线程 loop 与主 loop 极少同时拉同一 key，
    偶发双飞最多多取一次 token，无正确性问题）。
    """

    def __init__(self) -> None:
        # key = f"{config_id}:{scope}"，value = (token, expire_at)
        self._cache: Dict[str, Tuple[str, float]] = {}
        # threading.Lock：保护 _cache 与 _loop_locks（跨线程/跨 loop 均安全）
        self._mutex = threading.Lock()
        # single-flight 锁：按事件循环弱引用分组（loop 被 asyncio.run 结束后
        # 自动回收，不随 cron 轮次累积泄漏）
        self._loop_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()

    def _key_lock(self, key: str) -> asyncio.Lock:
        """取当前事件循环内该 key 的 single-flight 锁（惰性创建，绑定当前 loop）。"""
        loop = asyncio.get_running_loop()
        with self._mutex:
            locks = self._loop_locks.get(loop)
            if locks is None:
                locks = {}
                self._loop_locks[loop] = locks
            lock = locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                locks[key] = lock
            return lock

    async def get_valid_token(self, config_id: int, scope: str, corp_id: str, corp_secret: str) -> TokenResult:
        """获取可用 token：缓存命中且未到提前刷新点则直接返回；否则 single-flight 拉取。"""
        key = f"{config_id}:{scope}"
        now = time.time()
        with self._mutex:
            cached = self._cache.get(key)
        if cached:
            token, expire_at = cached
            if now < expire_at - TOKEN_REFRESH_AHEAD_SECONDS:
                return TokenResult(
                    success=True, errcode=0, errmsg="cached", error_type="success",
                    elapsed_ms=0, access_token=token,
                )
        lock = self._key_lock(key)
        async with lock:  # single-flight：同 loop 同 key 并发只放一个过去拉取
            # 双重检查：等待锁期间可能已被其它协程/线程刷新
            with self._mutex:
                cached = self._cache.get(key)
            if cached:
                token, expire_at = cached
                if time.time() < expire_at - TOKEN_REFRESH_AHEAD_SECONDS:
                    return TokenResult(
                        success=True, errcode=0, errmsg="cached", error_type="success",
                        elapsed_ms=0, access_token=token,
                    )
            result = await fetch_token(corp_id, corp_secret)
            if result.success and result.access_token:
                with self._mutex:
                    self._cache[key] = (result.access_token, time.time() + TOKEN_TTL_SECONDS)
            return result

    def invalidate(self, config_id: int, scope: Optional[str] = None) -> None:
        """secret 变更（保存/轮换）后主动失效对应缓存（报告 §3.1 第 1 点）。"""
        with self._mutex:
            if scope is None:
                prefix = f"{config_id}:"
                for key in [k for k in self._cache if k.startswith(prefix)]:
                    self._cache.pop(key, None)
            else:
                self._cache.pop(f"{config_id}:{scope}", None)

    def invalidate_all(self) -> None:
        """配置整体变更时清空全部缓存。"""
        with self._mutex:
            self._cache.clear()


# 进程级单例（api 进程内共享；worker 进程将持有自己的实例）
token_store = TokenStore()
