# -*- coding: utf-8 -*-
"""导出文件下载票据（一次性、短效、绑定用户与任务）。

背景（2026-12-14 线上缺陷）
--------------------------
导出中心的「下载」入口是浏览器原生导航（``<a href=... target="_blank">``），
而会话 token 存在 sessionStorage、只经 ``Authorization: Bearer`` 头发送——
**浏览器导航请求不会带自定义头**，因此直接点下载必然 401
（``{"detail":"未登录或凭证缺失，请先登录"}``）。任务与文件本身是健康的。

为什么不选其它方案
------------------
- 前端 ``fetch + blob``：43 万行 / 74MB 文件会整块进内存，违背「流式不驻留内存」的设计；
- query 直接传会话 token：token 会进浏览器历史与 nginx access log，等于长期凭据泄漏；
- 改 cookie 鉴权：动全局鉴权面，影响所有端点，风险不可控。

本方案
------
1. 前端带 Bearer 调 ``POST /exports/{id}/download-ticket`` 换票；
2. 票据 = ``task_id.user_id.exp.nonce.sig``，HMAC-SHA256 签名（密钥由 KEK 派生，
   用途域分隔），默认 60 秒有效，**一次性**（消费后 nonce 作废）；
3. 前端用 ``<a href="/exports/{id}/download?ticket=...">`` 原生下载，浏览器流式落盘。

安全边界
--------
- 票据绑定 task_id + user_id：换任务号或换人都验不过；
- 短效（默认 60s）+ 一次性：URL 泄露（历史记录/日志/转发）也无法二次使用；
- 校验通过后仍走 ``_own_task_or_404`` 做归属校验，票据只是「免 header 的身份证明」，
  不放大任何权限；
- 一次性记录存进程内存（单进程 uvicorn 满足）；若将来改多 worker，会退化为
  「TTL 内可重复使用」，仍绑定本人本任务，风险可控。
"""
import hashlib
import hmac
import os
import secrets
import threading
import time
from typing import Dict, Optional

from app.crypto import derive_key

# 票据 TTL（秒）。够浏览器发起一次下载即可；过长会放大 URL 泄露窗口。
TICKET_TTL_SECONDS = int(os.getenv("SCRM_EXPORT_TICKET_TTL", "60"))

# 派生密钥的域分隔信息（升级签名口径时换版本号，旧票据自然失效）
_TICKET_INFO = b"scrm:export-download-ticket:v1"

# 已消费 nonce → 过期时间戳；用于「一次性」语义，顺带做容量清理
_used_nonces: Dict[str, float] = {}
_used_lock = threading.Lock()
_MAX_USED = 4096


class TicketError(ValueError):
    """票据无效（格式错误 / 签名不符 / 已过期 / 已使用 / 任务不匹配）。"""


def _sign(payload: str) -> str:
    return hmac.new(derive_key(_TICKET_INFO), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _gc_used(now: float) -> None:
    """清理已过期的 nonce 记录（避免无限增长）。"""
    if len(_used_nonces) <= _MAX_USED:
        expired = [n for n, exp in _used_nonces.items() if exp <= now]
        for n in expired:
            _used_nonces.pop(n, None)
        return
    # 超上限时整体裁剪：丢弃已过期的；仍超限则清空（宁可退化为可重复使用，
    # 也不让内存无界增长——票据本身仍有 TTL 与签名保护）
    for n in [n for n, exp in _used_nonces.items() if exp <= now]:
        _used_nonces.pop(n, None)
    if len(_used_nonces) > _MAX_USED:
        _used_nonces.clear()


def issue(user_id: int, task_id: int, ttl: Optional[int] = None) -> str:
    """签发票据：返回可直接放进 query 的字符串（仅含数字/字母/点，URL 安全）。"""
    ttl = TICKET_TTL_SECONDS if ttl is None else max(1, int(ttl))
    exp = int(time.time()) + ttl
    nonce = secrets.token_hex(8)
    payload = f"{int(task_id)}.{int(user_id)}.{exp}.{nonce}"
    return f"{payload}.{_sign(payload)}"


def verify(ticket: str, task_id: int) -> int:
    """校验票据并返回 user_id；任何不符即抛 TicketError。

    **校验通过即作废**（一次性语义）：同一票据第二次使用必然失败。
    """
    if not ticket or not isinstance(ticket, str):
        raise TicketError("票据为空")
    parts = ticket.split(".")
    if len(parts) != 5:
        raise TicketError("票据格式错误")
    t_task, t_user, t_exp, nonce, sig = parts
    try:
        ticket_task_id = int(t_task)
        user_id = int(t_user)
        exp = int(t_exp)
    except ValueError as exc:
        raise TicketError("票据字段非法") from exc
    if ticket_task_id != int(task_id):
        raise TicketError("票据与任务不匹配")
    payload = f"{t_task}.{t_user}.{t_exp}.{nonce}"
    # 恒定时间比较，避免逐字节爆破签名
    if not hmac.compare_digest(_sign(payload), sig):
        raise TicketError("票据签名不符")
    now = time.time()
    if exp < now:
        raise TicketError("票据已过期")
    with _used_lock:
        if nonce in _used_nonces:
            raise TicketError("票据已被使用")
        _gc_used(now)
        _used_nonces[nonce] = float(exp)
    return user_id


def reset_used_for_test() -> None:
    """仅供测试：清空已消费 nonce 记录。"""
    with _used_lock:
        _used_nonces.clear()
