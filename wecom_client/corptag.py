# -*- coding: utf-8 -*-
"""企微「客户联系」企业标签 API 封装（防腐层，W5）。

规范来源：
- 企业微信官方文档「管理企业标签」（document/path/92117）：externalcontact/get_corp_tag_list、
  add_corp_tag、del_corp_tag、mark_tag
  - 拉取返回：``{"tag_group": [{"group_id","group_name","tag": [{"id","name","create_time","order"}]}]}``
  - 新增请求：``{"group_id" 或 "group_name", "tag": [{"name": ...}]}``，返回 ``tag_group``
  （2026-11-25 线上实证修正：此前按 ``taglist/groupid/tag_id`` 与 ``{"tag_name": ...}`` 实现，
  导致标签库恒同步 0 个、新建标签必被企微拒绝——见 docs/fix_tag_contract_2026-11-25.md）
- 《同步引擎设计》§3.4 企业标签同步（全量 upsert，tag_id 唯一）
- 《数据库设计》§2.7/§4.5：tag_type 区分企业标签(1)/规则组标签(3)

token 体系：与客户列表同走 **客户联系 token（scope=contact）**，故直接继承
ExternalContactClient 复用其 token 获取/频控/40014/42001 失效重放/网络异常
分类全套机制（本模块只声明标签相关的路径与参数约束）。

安全约束：同 externalcontact.py——secret/token 仅内存、异常消息脱敏、
mark_tag 请求体不含任何敏感明文（userid/external_userid/tag_id 均为业务 id）。
"""
import logging
from typing import Any, Dict, List, Optional

from wecom_client.contacts import WeComApiError
from wecom_client.externalcontact import ExternalContactClient

logger = logging.getLogger("wecom.corptag")

# 企业标签接口路径（相对 WECOM_API_BASE，全部 POST）
CORP_TAG_LIST_PATH = "/cgi-bin/externalcontact/get_corp_tag_list"
CORP_TAG_ADD_PATH = "/cgi-bin/externalcontact/add_corp_tag"
CORP_TAG_DEL_PATH = "/cgi-bin/externalcontact/del_corp_tag"
CORP_TAG_MARK_PATH = "/cgi-bin/externalcontact/mark_tag"

# add_corp_tag / del_corp_tag 单次标签 id 数量上限（企微口径；本项目单标签操作为主）
TAG_ID_LIMIT = 100
# 每成员每客户标签数上限（接口清单 §3.3 约束）
CUSTOMER_TAG_LIMIT = 3000


class CorpTagClient(ExternalContactClient):
    """企业标签库客户端：标签库全量拉取 / 新增 / 删除 / 客户打标签。

    继承 ExternalContactClient（同 scope=contact token、同频控与失效重放），
    http_client / store / rate_limiter 可注入，便于单测 mock。
    """

    # ------------------------------------------------------------------
    # 标签库
    # ------------------------------------------------------------------
    async def get_corp_tag_list(self) -> Dict[str, Any]:
        """全量拉取企业标签库：POST get_corp_tag_list（无过滤参数）。

        返回原始响应 ``{"tag_group": [{"group_id","group_name","tag":[{"id","name",...}]}]}``
        （官方格式；解析与展平由 app/sync/tags.py 负责，防腐层不落库）。
        """
        data = await self._request("POST", CORP_TAG_LIST_PATH, None, {})
        return data

    async def add_corp_tag(
        self,
        group_id: Optional[str] = None,
        tag_name: str = "",
        order: int = 0,
        group_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """新建企业标签：POST add_corp_tag（官方文档 92117）。

        企微规则：**标签必须归属标签组**——传 group_id 加入已有标签组，或传 group_name
        新建标签组（名称已存在则在该组下新建标签）。两者都不传直接抛错，不发请求。

        请求体：``{"group_id" | "group_name", "tag": [{"name": ..., "order": ...}]}``
        返回：``{"errcode":0, "tag_group": {"group_id","group_name","tag":[{"id","name",...}]}}``；
        为便于调用方，额外补三个便捷键 ``tag_id``（首个标签）/ ``group_id`` / ``group_name``。
        约束：只能新建企业标签（type=1）；规则组标签走 add_strategy_tag，不在本封装内。
        """
        if not tag_name:
            raise WeComApiError(None, "tag_name 不能为空", "unknown")
        body: Dict[str, Any] = {"tag": [{"name": tag_name}]}
        if order:
            body["tag"][0]["order"] = order
        if group_id:
            body["group_id"] = group_id
        elif group_name:
            body["group_name"] = group_name
        else:
            raise WeComApiError(
                None, "企业微信要求标签归属标签组：需提供 group_id（已有分组）或 group_name（新建分组）", "unknown"
            )
        data = await self._request("POST", CORP_TAG_ADD_PATH, None, body)
        group = data.get("tag_group")
        if isinstance(group, list):  # 兼容数组形态
            group = group[0] if group else None
        group = group if isinstance(group, dict) else {}
        new_tags = group.get("tag") if isinstance(group.get("tag"), list) else []
        first = new_tags[0] if new_tags and isinstance(new_tags[0], dict) else {}
        # 便捷键：仅在响应未直接携带时补充（不覆盖原始返回）
        if not data.get("tag_id"):
            data["tag_id"] = first.get("id") or first.get("tag_id")
        if not data.get("group_id"):
            data["group_id"] = group.get("group_id") or group.get("groupid")
        if not data.get("group_name"):
            data["group_name"] = group.get("group_name")
        return data

    async def del_corp_tag(self, tag_id: str = "", group_id: str = "") -> Dict[str, Any]:
        """删除企业标签/标签组：POST del_corp_tag。

        tag_id 与 group_id 二选一（删除标签传 tag_id；删除整组传 group_id）。
        """
        body: Dict[str, Any] = {}
        if tag_id:
            body["tag_id"] = [tag_id]
        elif group_id:
            body["group_id"] = [group_id]
        else:
            raise WeComApiError(None, "del_corp_tag 需要提供 tag_id 或 group_id", "unknown")
        data = await self._request("POST", CORP_TAG_DEL_PATH, None, body)
        return data

    # ------------------------------------------------------------------
    # 客户打标签
    # ------------------------------------------------------------------
    async def mark_tag(
        self,
        userid: str,
        external_userid: str,
        add_tag: Optional[List[str]] = None,
        remove_tag: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """给客户打/取消标签：POST mark_tag。

        - 约束（接口清单 §3.3）：external_userid 必须是 userid 的外部联系人
          （本地校验跟进关系，路由层执行）；add_tag/remove_tag 不可同时为空
        - 每成员每客户标签上限 3000（调用方在打标前做数量校验）
        - 返回 {"errcode":0, "invalid_tags": [...]}（无效标签 id 回显，非致命）
        """
        add_tag = [t for t in (add_tag or []) if t]
        remove_tag = [t for t in (remove_tag or []) if t]
        if not add_tag and not remove_tag:
            raise WeComApiError(None, "add_tag 与 remove_tag 不可同时为空", "unknown")
        body = {
            "userid": userid,
            "external_userid": external_userid,
        }
        if add_tag:
            body["add_tag"] = add_tag
        if remove_tag:
            body["remove_tag"] = remove_tag
        data = await self._request("POST", CORP_TAG_MARK_PATH, None, body)
        # 标准化：invalid_tags 可能缺失
        if "invalid_tags" not in data:
            data["invalid_tags"] = []
        return data
