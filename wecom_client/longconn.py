# -*- coding: utf-8 -*-
"""事件接入适配层（W10 T4，w10_design.md §1.5 双形态隔离）。

**形态切换架构**：回调 URL 与长连接两条接入路径统一收敛到 wecom_event 落表，
消费侧（app/sync/events.py）与形态无关。本模块只定义适配接口：

- `EventPayload`：形态无关的事件载荷（与回调解密产物/长连接 SDK 推送同构）；
- `EventReceiver`：抽象接口（`async receive() -> EventPayload`）；
- `CallbackEventReceiver`：回调 URL 形态——实际事件经 HTTP 端点直接落表，
  此实现仅作为「从队列/表取事件」的形态包装（回调形态默认可用）；
- `LongConnEventReceiver`：长连接形态占位——官方 Python 长连接 SDK 的包名与
  客户联系事件覆盖为**联调确认项**（w10_design.md §七.1），确认后仅需实现
  本类内部逻辑，消费侧零改动。

本包不做长连接实现（team-lead T4 派发结论）；SDK 联调确认后补齐。
"""
import abc
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class EventPayload:
    """形态无关的事件载荷（回调/长连接统一收敛结构）。"""

    source: str                                  # callback_url / long_connection
    change_type: str                             # add_external_contact / del_follow_user / ...
    raw_body: str                                # 原始报文（解密后 xml/json；不含敏感明文）
    external_userid: Optional[str] = None
    wecom_userid: Optional[str] = None
    msg_id: Optional[str] = None                 # 企微 MsgId（有则直接作 dedup_key）
    create_time: Optional[int] = None            # 事件产生时间（unix 秒，dedup 派生键成分）
    extra: dict = field(default_factory=dict)    # 形态特定扩展字段


class EventReceiver(abc.ABC):
    """事件接收器抽象：回调/长连接两个实现共用（消费侧只依赖本接口）。"""

    @abc.abstractmethod
    async def receive(self) -> EventPayload:
        """取一条事件（阻塞直到有事件或通道关闭）。"""

    async def close(self) -> None:
        """释放连接资源（默认无操作）。"""


class CallbackEventReceiver(EventReceiver):
    """回调 URL 形态接收器。

    回调形态下事件经 POST /api/v1/wecom/callback/external-contact 直接落
    wecom_event（先落表再回 success），无需常驻接收循环；本实现供长连接
    worker 复用事件写入函数时的形态标注与单元测试桩。
    """

    def __init__(self, fetch_fn) -> None:
        """fetch_fn：async 可调用，返回下一条 EventPayload（测试注入桩）。"""
        self._fetch_fn = fetch_fn

    async def receive(self) -> EventPayload:
        return await self._fetch_fn()


class LongConnEventReceiver(EventReceiver):
    """长连接形态接收器（联调确认项占位，w10_design.md §七.1）。

    SDK 包名与 change_external_contact 覆盖确认前实例化即抛错——保证误用
    显式失败而非静默不消费；确认后在此实现 SDK 连接与 receive 循环。
    """

    def __init__(self, corp_id: str, event_config: Optional[dict] = None) -> None:
        raise NotImplementedError(
            "长连接事件 SDK 未联调确认（w10_design.md §七.1）：当前默认可用路径为"
            "回调 URL 形态（POST /api/v1/wecom/callback/external-contact）"
        )

    async def receive(self) -> EventPayload:  # pragma: no cover
        raise NotImplementedError
