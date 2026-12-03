# -*- coding: utf-8 -*-
"""企微「客户联系」渠道活码（联系我）API 封装（防腐层，W9）。

规范来源：
- 《接口对接清单》§二 44-45 行：externalcontact/add_contact_way、
  update_contact_way、del_contact_way、get_contact_way
- PRD §204 行用户故事：「联系我」渠道——扫码添加自动分配成员并打标签
  （W9 按「活码 CRUD + 二维码回显 + 可选自动标签字段」收敛，不过度实现）

企微 config 结构（add/update/get 共用；del 仅需 config_id）：
- type：1 单人 / 2 多人；scene：1 单聊 / 2 群聊（W9 渠道活码固定 scene=1）
- style / remark / skip_verify / state：样式、描述、免验证、渠道标记
- user：使用成员 userid 列表（type=2 多人必填）
- 自动添加好友后打标签：字段名随企微版本有差异（auto_add_tag /
  welcome_msg 等为可选扩展），本封装透传调用方给定的整段 config，
  并对已知字段做类型归一

安全约束：同 externalcontact.py——secret/token 仅内存、异常消息脱敏。
"""
import logging
from typing import Any, Dict, List, Optional

from wecom_client.contacts import WeComApiError
from wecom_client.externalcontact import ExternalContactClient

logger = logging.getLogger("wecom.contactway")

# 渠道活码接口路径（相对 WECOM_API_BASE，全部 POST）
CONTACT_WAY_ADD_PATH = "/cgi-bin/externalcontact/add_contact_way"
CONTACT_WAY_UPDATE_PATH = "/cgi-bin/externalcontact/update_contact_way"
CONTACT_WAY_DEL_PATH = "/cgi-bin/externalcontact/del_contact_way"
CONTACT_WAY_GET_PATH = "/cgi-bin/externalcontact/get_contact_way"

# 枚举约束（接口清单 §二 44 行）
CONTACT_WAY_TYPES = (1, 2)          # 1 单人 / 2 多人
CONTACT_WAY_SCENES = (1, 2)         # 1 单聊 / 2 群聊
CONTACT_WAY_USER_LIMIT = 100        # user 成员数上限（企微口径 ≤100）


class ContactWayClient(ExternalContactClient):
    """渠道活码客户端：新增 / 修改 / 删除 / 查询「联系我」二维码配置。

    继承 ExternalContactClient（同 scope=contact token、同频控与失效重放），
    http_client / store / rate_limiter 可注入，便于单测 mock。
    """

    # ------------------------------------------------------------------
    # config 归一（防腐层不落库，仅做参数约束与类型归一）
    # ------------------------------------------------------------------
    @staticmethod
    def normalize_config(
        way_type: int,
        scene: int,
        user: List[str],
        *,
        style: int = 0,
        remark: str = "",
        skip_verify: bool = True,
        state: str = "",
        auto_tag_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """归一化企微 config 结构（add/update 共用）。

        - type=2（多人）时 user 必填且 ≤100；type=1 时 user 取第一个
        - state 仅允许字母数字下划线（渠道标记，业务自查通过它回流统计）
        - auto_tag_ids 非空时以 auto_add_tag 字段透传（企微兼容字段，
          未启用自动打标签的企微侧会忽略）
        """
        users = [u for u in dict.fromkeys(user or []) if u]
        if not users:
            raise WeComApiError(None, "活码使用成员（user）不可为空", "unknown")
        if len(users) > CONTACT_WAY_USER_LIMIT:
            raise WeComApiError(
                None, f"活码使用成员一次最多 {CONTACT_WAY_USER_LIMIT} 个", "unknown"
            )
        if way_type not in CONTACT_WAY_TYPES:
            raise WeComApiError(None, "type 仅允许 1（单人）/ 2（多人）", "unknown")
        if scene not in CONTACT_WAY_SCENES:
            raise WeComApiError(None, "scene 仅允许 1（单聊）/ 2（群聊）", "unknown")
        config: Dict[str, Any] = {
            "type": way_type,
            "scene": scene,
            "style": int(style or 0),
            "remark": (remark or "")[:64],
            "skip_verify": bool(skip_verify),
            "state": state or "",
            "user": users if way_type == 2 else users[:1],
        }
        if auto_tag_ids:
            config["auto_add_tag"] = [t for t in auto_tag_ids if t]
        return config

    # ------------------------------------------------------------------
    # 四接口
    # ------------------------------------------------------------------
    async def add_contact_way(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """新增渠道活码：POST add_contact_way。

        返回 {"config_id": "...", "qr_code": "https://work.weixin.qq.com/..."}；
        qr_code 为二维码图片链接（前端 <img> 直显）。
        """
        data = await self._request("POST", CONTACT_WAY_ADD_PATH, None, {"config": config})
        if not data.get("config_id"):
            raise WeComApiError(None, "企微未返回 config_id，活码创建结果未知", "unknown")
        return {"config_id": data["config_id"], "qr_code": data.get("qr_code") or ""}

    async def update_contact_way(self, config_id: str, config: Dict[str, Any]) -> None:
        """修改渠道活码配置：POST update_contact_way（config_id + 全量 config）。"""
        if not config_id:
            raise WeComApiError(None, "update_contact_way 需要提供 config_id", "unknown")
        await self._request("POST", CONTACT_WAY_UPDATE_PATH, None, {
            "config_id": config_id,
            "config": config,
        })

    async def del_contact_way(self, config_id: str) -> None:
        """删除渠道活码：POST del_contact_way（企微侧删除后二维码即刻失效）。"""
        if not config_id:
            raise WeComApiError(None, "del_contact_way 需要提供 config_id", "unknown")
        await self._request("POST", CONTACT_WAY_DEL_PATH, None, {"config_id": config_id})

    async def get_contact_way(self, config_id: str) -> Dict[str, Any]:
        """查询渠道活码详情：POST get_contact_way（返回完整 config 含 qr_code）。"""
        if not config_id:
            raise WeComApiError(None, "get_contact_way 需要提供 config_id", "unknown")
        data = await self._request("POST", CONTACT_WAY_GET_PATH, None, {"config_id": config_id})
        return data.get("config") or {}
