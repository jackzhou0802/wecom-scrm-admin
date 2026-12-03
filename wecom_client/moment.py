# -*- coding: utf-8 -*-
"""企微「客户朋友圈」API 封装（防腐层，moment_design §1.1/§1.2）。

规范来源（官方文档逐字核实，moment_design §1.2）：
- 创建发表任务 add_moment_task + 获取任务创建结果 get_moment_task_result
  （developer.work.weixin.qq.com/document/path/95094，2025/09/11 更新）
- 获取发表列表 / 成员任务 / 可见范围 / 发送结果 / 互动
  （developer.work.weixin.qq.com/document/path/93443）
- 上传附件资源 media/upload_attachment（developer.work.weixin.qq.com/document/path/95098，
  2025/06/10 更新；attachment_type=1 朋友圈）

契约纪律（moment_design §1.3 D1/D2/D4）：
- 全部字段名/分页上限/状态码取自 app.moment_contracts（单一事实来源），
  禁止散落字符串字面量
- 每个解析出口经 assert_recognizable 结构守卫：认不出即抛 MomentContractError(SHAPE)，
  绝不按空结果继续
- 未返回 jobid / moment_id / media_id 一律显式抛错（绝不 `.get() or ""` 后当成功）

token 体系：与客户/群/标签同走**客户联系 token（scope=contact）**，直接继承
ExternalContactClient 复用 token 获取/频控/40014/42001 失效重放/网络异常分类全套机制。

频控（§1.2.3 官方社区实证）：
- add_moment_task 并发不能超过 1（3 并发即 45033 拒绝）→ 进程内 asyncio.Lock 串行化
- 10 条/分钟 → 单次创建最小间隔 6s 兜底（env SCRM_MOMENT_CREATE_INTERVAL 可调，测试置 0）
- 45009/45033 归 rate_limit 由 call_with_retry 退避（classify_error 既有口径）

安全约束：secret/token 仅内存；异常消息经基类脱敏；上传 multipart 自行发
（不修改共享基类 ExternalContactClient._request——它只支持 JSON body）。
"""
import asyncio
import logging
import os
import time
from typing import Any, Dict, List, Optional

import httpx

from app.moment_contracts import (
    MOMENT_CREATE_CONCURRENCY,
    MOMENT_CREATE_MIN_INTERVAL_SECONDS,
    MOMENT_LIST_PAGE_LIMIT,
    MOMENT_SEND_RESULT_PAGE_LIMIT,
    MOMENT_TASK_PAGE_LIMIT,
    MOMENT_UPLOAD_MAX_BYTES,
    MOMENT_UPLOAD_MIN_BYTES,
    KEY_ATTACHMENTS,
    KEY_CREATED_AT,
    KEY_CUSTOMER_LIST,
    KEY_DEPARTMENT_LIST,
    KEY_EXTERNAL_CONTACT_LIST,
    KEY_JOBID,
    KEY_MEDIA_ID,
    KEY_MOMENT_ID,
    KEY_MOMENT_LIST,
    KEY_RESULT,
    KEY_SENDER_LIST,
    KEY_STATUS,
    KEY_TAG_LIST,
    KEY_TASK_LIST,
    KEY_TEXT,
    KEY_TYPE,
    KEY_USERID,
    KEY_USER_LIST,
    KEY_VISIBLE_RANGE,
    MomentContractError,
    assert_recognizable,
)
from wecom_client.contacts import WeComApiError, decode_response_json
from wecom_client.externalcontact import CONTACT_TOKEN_SCOPE, ExternalContactClient
from wecom_client.rate_limit import RateLimiter
from wecom_client.token import (
    HTTP_TIMEOUT_SECONDS,
    WECOM_API_BASE,
    classify_error,
)

logger = logging.getLogger("wecom.moment")

# 朋友圈接口路径（相对 WECOM_API_BASE）
ADD_MOMENT_TASK_PATH = "/cgi-bin/externalcontact/add_moment_task"
GET_MOMENT_TASK_RESULT_PATH = "/cgi-bin/externalcontact/get_moment_task_result"
GET_MOMENT_LIST_PATH = "/cgi-bin/externalcontact/get_moment_list"
GET_MOMENT_TASK_PATH = "/cgi-bin/externalcontact/get_moment_task"
GET_MOMENT_CUSTOMER_LIST_PATH = "/cgi-bin/externalcontact/get_moment_customer_list"
GET_MOMENT_SEND_RESULT_PATH = "/cgi-bin/externalcontact/get_moment_send_result"
GET_MOMENT_COMMENTS_PATH = "/cgi-bin/externalcontact/get_moment_comments"
MEDIA_UPLOAD_ATTACHMENT_PATH = "/cgi-bin/media/upload_attachment"

# 上传附件资源固定 attachment_type=1（朋友圈；2 为商品图册，本系统不用）
ATTACHMENT_TYPE_MOMENT = 1

# 素材上传 media_type 白名单（朋友圈只支持图片、视频）
MOMENT_UPLOAD_MEDIA_TYPES = ("image", "video")

# get_moment_send_result 单页默认（官方默认 3000，上限 5000）
MOMENT_SEND_RESULT_PAGE_DEFAULT = 3000

# 创建最小间隔（env 可调，测试置 0 加速；生产默认 6s = 10 条/分钟）
_CREATE_MIN_INTERVAL = float(
    os.getenv("SCRM_MOMENT_CREATE_INTERVAL", str(MOMENT_CREATE_MIN_INTERVAL_SECONDS)) or 0
)


class MomentClient(ExternalContactClient):
    """客户朋友圈客户端：异步创建任务 + 两阶段轮询 + 列表对账 + 附件上传。

    继承 ExternalContactClient（同 scope=contact token、同频控与 40014/42001
    失效重放）；http_client / store / rate_limiter 可注入，便于单测 mock。

    ⚠️ add_moment_task 只提交异步创建任务（返回 jobid，24h 有效），**不是**直接
    发表；必须轮询 get_moment_task_result 到 status=3 拿到 moment_id；成员发表
    之后由 get_moment_task / get_moment_send_result 轮询回执（本地不做直接外发）。
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # 进程内创建串行锁（官方并发 ≤1；多 worker 部署需换分布式锁，技术债 §8 #15）
        self._create_lock = asyncio.Lock()
        self._last_create_at: float = 0.0

    # ------------------------------------------------------------------
    # ① 创建发表任务（异步提交，返回 jobid）
    # ------------------------------------------------------------------
    async def add_moment_task(
        self,
        text: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        sender_userids: Optional[List[str]] = None,
        sender_department_ids: Optional[List[int]] = None,
        visible_tag_list: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """创建发表任务：POST externalcontact/add_moment_task。

        返回 {"jobid": "..."}（官方响应字段为 jobid，**不是 moment_id**）。

        前置强制（防越限出站）：
        - text 与 attachments 不能同时为空（社区实证 41089）
        - text ≤2000 字 / ≤4000 字节（UTF-8）
        - 附件类型三选一混用属非法（官方报 invalid attachments msgtype）——
          结构由 schemas 服务端双保险先行强校验，本层按「同类型 + 数量上限」复检
        - image ≤9 / video ==1 / link ==1
        - sender_list.user_list / department_list / tag_list 至少一组（否则
          官方按「应用可见范围全部成员」派发，语义过宽，本地显式拒绝）

        进程内 asyncio.Lock 串行化 + 创建最小间隔兜底（10 条/分钟、并发 ≤1）。
        """
        text_val = (text or "").strip()
        attachments = [dict(a) for a in (attachments or [])]
        if not text_val and not attachments:
            raise WeComApiError(None, "text 与 attachments 不能同时为空", "unknown")
        if len(text_val) > 2000:
            raise WeComApiError(None, "文本超限：超过 2000 字", "unknown")
        if len(text_val.encode("utf-8")) > 4000:
            raise WeComApiError(None, "文本超限：超过 4000 字节", "unknown")
        msgtypes = {str(a.get("msgtype") or "") for a in attachments}
        if len(msgtypes) > 1:
            raise WeComApiError(
                None, "附件类型混用（官方只支持 image/video/link 三选一）", "unknown"
            )
        if "image" in msgtypes and len(attachments) > 9:
            raise WeComApiError(None, "图片附件超限：>9 个", "unknown")
        if msgtypes - {"image", "video", "link"}:
            raise WeComApiError(
                None, f"非法附件类型：{sorted(msgtypes)}（仅 image/video/link）", "unknown"
            )
        if "video" in msgtypes and len(attachments) > 1:
            raise WeComApiError(None, "视频附件只能 1 个", "unknown")
        if "link" in msgtypes and len(attachments) > 1:
            raise WeComApiError(None, "链接附件只能 1 个", "unknown")

        body: Dict[str, Any] = {}
        if text_val:
            body[KEY_TEXT] = {"content": text_val}
        if attachments:
            body[KEY_ATTACHMENTS] = attachments
        sender_userids = [u for u in (sender_userids or []) if u]
        sender_department_ids = [d for d in (sender_department_ids or []) if d]
        visible_tag_list = [t for t in (visible_tag_list or []) if t]
        if not (sender_userids or sender_department_ids or visible_tag_list):
            raise WeComApiError(
                None, "visible_range 至少提供执行成员或可见标签（防止向全部成员派发）", "unknown"
            )
        visible_range: Dict[str, Any] = {}
        if sender_userids or sender_department_ids:
            sender_list: Dict[str, Any] = {}
            if sender_userids:
                sender_list[KEY_USER_LIST] = sender_userids
            if sender_department_ids:
                sender_list[KEY_DEPARTMENT_LIST] = sender_department_ids
            visible_range[KEY_SENDER_LIST] = sender_list
        if visible_tag_list:
            visible_range[KEY_EXTERNAL_CONTACT_LIST] = {KEY_TAG_LIST: visible_tag_list}
        body[KEY_VISIBLE_RANGE] = visible_range

        # 官方并发 ≤1 + 10 条/分钟：进程内锁串行 + 最小间隔兜底
        async with self._create_lock:
            wait = self._last_create_at + _CREATE_MIN_INTERVAL - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                data = await self._request("POST", ADD_MOMENT_TASK_PATH, None, body)
            finally:
                self._last_create_at = time.monotonic()
        # D2 守卫：jobid 为标量键（allow_scalar），缺失即 SHAPE；空串由下方 D4 显式抛错
        assert_recognizable(data, KEY_JOBID, "add_moment_task", allow_scalar=True)
        # D4 双保险：jobid 必须是字符串/整数标量——容器值（dict/list）会被
        # str() 字符串化后当成功落库（金标准反向断言实证缺口），显式拒绝
        raw_jobid = data.get(KEY_JOBID)
        if not isinstance(raw_jobid, (str, int)):
            raise MomentContractError(
                "企微朋友圈接口 add_moment_task 返回的 jobid 非标量"
                f"（类型 {type(raw_jobid).__name__}），已拒绝按成功处理"
            )
        jobid = str(raw_jobid).strip()
        if not jobid:
            # D4：绝不把缺 jobid 当成功
            raise WeComApiError(None, "add_moment_task 未返回 jobid", "unknown")
        return {KEY_JOBID: jobid}

    # ------------------------------------------------------------------
    # ② 获取任务创建结果（阶段 A 轮询；jobid 24h 有效）
    # ------------------------------------------------------------------
    async def get_moment_task_result(self, jobid: str) -> Dict[str, Any]:
        """获取任务创建结果：GET get_moment_task_result?jobid=。

        返回 {"status": 1|2|3, "type": "add_moment_task", "result": {...}|None}。
        status：1 开始 / 2 创建中（继续轮询）；3 已完成（result.moment_id 可用）。

        结构守卫（D2/D4，口径保守化说明）：
        - status=3 时 result 必须为 dict 且 moment_id 非空，否则抛 SHAPE
          （「status=3 但拿不到 moment_id」绝不是成功，绝不静默）
        - status=1/2 时官方不保证 result 存在，仅返回原始结构（调用方只更新轮询元数据）
        """
        if not jobid:
            raise WeComApiError(None, "get_moment_task_result 需要提供 jobid", "unknown")
        data = await self._request("GET", GET_MOMENT_TASK_RESULT_PATH, {"jobid": jobid})
        status = data.get(KEY_STATUS)
        if status == 3:
            result = data.get(KEY_RESULT)
            if not isinstance(result, dict):
                keys = sorted(data.keys()) if isinstance(data, dict) else []
                raise MomentContractError(
                    f"企微朋友圈接口 get_moment_task_result 返回了无法识别的结构"
                    f"（status=3 但缺少 result 对象），顶层键={keys}，已拒绝按空结果处理"
                )
            if not str(result.get(KEY_MOMENT_ID) or "").strip():
                raise MomentContractError(
                    "企微朋友圈接口 get_moment_task_result status=3 但 result.moment_id 为空，"
                    "已拒绝按成功处理"
                )
        return {
            KEY_STATUS: status,
            KEY_TYPE: str(data.get(KEY_TYPE) or ""),
            KEY_RESULT: data.get(KEY_RESULT),
        }

    # ------------------------------------------------------------------
    # ③ 获取企业全部的发表列表（对账与补齐；起止 ≤30 天，limit ≤20）
    # ------------------------------------------------------------------
    async def get_moment_list(
        self,
        start_time: int,
        end_time: int,
        creator: Optional[str] = None,
        filter_type: int = 0,
        cursor: str = "",
        limit: int = MOMENT_LIST_PAGE_LIMIT,
    ) -> Dict[str, Any]:
        """获取企业全部的发表列表（单页）：POST get_moment_list。

        - start_time/end_time 必填（unix 秒，间隔 ≤30 天，调用方负责窗口）
        - creator 可选（成员 userid）；filter_type 0 企业 / 1 个人 / 2 所有
        - limit ≤20（官方口径；Apifox 镜像的 100 为误传）
        - 返回 {"moment_list": [...], "next_cursor": "..."}（next_cursor 空串=无更多；
          已删除的朋友圈不返回）
        - ⚠️ 不返回任务名/执行成员数/状态/可见范围明细；企业发表不再返回 creator
          ——列表页这些字段以本地任务表为主数据源，本接口仅对账补齐
        """
        if not start_time or not end_time:
            raise WeComApiError(None, "get_moment_list 需要提供 start_time 与 end_time", "unknown")
        body: Dict[str, Any] = {
            "start_time": int(start_time),
            "end_time": int(end_time),
            "filter_type": int(filter_type),
            "cursor": cursor or "",
            "limit": min(int(limit), MOMENT_LIST_PAGE_LIMIT),
        }
        if creator:
            body["creator"] = creator
        data = await self._request("POST", GET_MOMENT_LIST_PATH, None, body)
        assert_recognizable(data, KEY_MOMENT_LIST, "get_moment_list")
        return {
            KEY_MOMENT_LIST: [m for m in data[KEY_MOMENT_LIST] if isinstance(m, dict)],
            "next_cursor": data.get("next_cursor") or "",
        }

    # ------------------------------------------------------------------
    # ④ 获取成员级回执（阶段 B；limit ≤1000）
    # ------------------------------------------------------------------
    async def get_moment_task(
        self, moment_id: str, cursor: str = "", limit: int = MOMENT_TASK_PAGE_LIMIT
    ) -> Dict[str, Any]:
        """获取客户朋友圈企业发表的成员任务状态（单页）：POST get_moment_task。

        - moment_id 为 query 参数；返回 {"task_list": [{"userid", "publish_status"}],
          "next_cursor": "..."}；publish_status 0 未发表 / 1 已发表（只有两态，
          **不是**群发的 detail_list/sender_userid/status 0-4 五态，不可复用群发解析）
        """
        if not moment_id:
            raise WeComApiError(None, "get_moment_task 需要提供 moment_id", "unknown")
        # 官方请求示例（93443）：moment_id/cursor/limit 都在 POST JSON body，
        # 不在 URL query（发在 query 会得到 41059 missing moment id——线上实证）
        data = await self._request(
            "POST", GET_MOMENT_TASK_PATH, None,
            {
                KEY_MOMENT_ID: moment_id,
                "cursor": cursor or "",
                "limit": min(int(limit), MOMENT_TASK_PAGE_LIMIT),
            },
        )
        assert_recognizable(data, KEY_TASK_LIST, "get_moment_task")
        return {
            KEY_TASK_LIST: [t for t in data[KEY_TASK_LIST] if isinstance(t, dict)],
            "next_cursor": data.get("next_cursor") or "",
        }

    # ------------------------------------------------------------------
    # ⑤ 获取发表时选择的可见范围（预留不调用，P2）
    # ------------------------------------------------------------------
    async def get_moment_customer_list(
        self, moment_id: str, userid: str, cursor: str = "",
        limit: int = MOMENT_TASK_PAGE_LIMIT,
    ) -> Dict[str, Any]:
        """获取客户朋友圈发表时选择的可见范围（单页，本期预留不调用）。

        语义是「发表时选择的可见范围」（≠ 送达成功列表）；返回
        {"customer_list": [{"userid", "external_userid"}], "next_cursor": "..."}。
        """
        if not moment_id or not userid:
            raise WeComApiError(
                None, "get_moment_customer_list 需要提供 moment_id 与 userid", "unknown"
            )
        data = await self._request(
            "POST", GET_MOMENT_CUSTOMER_LIST_PATH, None,
            {
                KEY_MOMENT_ID: moment_id,
                KEY_USERID: userid,
                "cursor": cursor or "",
                "limit": min(int(limit), MOMENT_TASK_PAGE_LIMIT),
            },
        )
        assert_recognizable(data, KEY_CUSTOMER_LIST, "get_moment_customer_list")
        return {
            KEY_CUSTOMER_LIST: [c for c in data[KEY_CUSTOMER_LIST] if isinstance(c, dict)],
            "next_cursor": data.get("next_cursor") or "",
        }

    # ------------------------------------------------------------------
    # ⑥ 送达明细（发表后的可见客户列表；limit ≤5000）
    # ------------------------------------------------------------------
    async def get_moment_send_result(
        self, moment_id: str, userid: str, cursor: str = "",
        limit: int = MOMENT_SEND_RESULT_PAGE_DEFAULT,
    ) -> Dict[str, Any]:
        """获取客户朋友圈发表后的可见客户列表（单页）：POST get_moment_send_result。

        - 语义即「送达明细」；返回 {"customer_list": [{"external_userid"}],
          "next_cursor": "..."}；元素**只有 external_userid**（无 userid，
          落库时 member_userid 由请求参数补上）
        - 官方示例 external_userid 有尾随空格，调用方落库前须 .strip()
        """
        if not moment_id or not userid:
            raise WeComApiError(
                None, "get_moment_send_result 需要提供 moment_id 与 userid", "unknown"
            )
        data = await self._request(
            "POST", GET_MOMENT_SEND_RESULT_PATH, None,
            {
                KEY_MOMENT_ID: moment_id,
                KEY_USERID: userid,
                "cursor": cursor or "",
                "limit": min(int(limit), MOMENT_SEND_RESULT_PAGE_LIMIT),
            },
        )
        assert_recognizable(data, KEY_CUSTOMER_LIST, "get_moment_send_result")
        return {
            KEY_CUSTOMER_LIST: [c for c in data[KEY_CUSTOMER_LIST] if isinstance(c, dict)],
            "next_cursor": data.get("next_cursor") or "",
        }

    # ------------------------------------------------------------------
    # ⑦ 互动数据（预留不调用，P2）
    # ------------------------------------------------------------------
    async def get_moment_comments(self, moment_id: str, userid: str) -> Dict[str, Any]:
        """获取客户朋友圈的互动数据（单次无分页；本期预留不调用，PRD §3.4 无验收条款）。

        返回 {"comment_list": [...], "like_list": [...]}。
        """
        if not moment_id or not userid:
            raise WeComApiError(
                None, "get_moment_comments 需要提供 moment_id 与 userid", "unknown"
            )
        data = await self._request(
            "POST", GET_MOMENT_COMMENTS_PATH, None,
            {KEY_MOMENT_ID: moment_id, KEY_USERID: userid},
        )
        return {
            "comment_list": data.get("comment_list") or [],
            "like_list": data.get("like_list") or [],
        }

    # ------------------------------------------------------------------
    # ⑧ 上传附件资源（multipart 自行发，不改基类 _request）
    # ------------------------------------------------------------------
    async def upload_attachment(
        self,
        media_type: str,
        filename: str,
        content: bytes,
        content_type: str = "application/octet-stream",
    ) -> Dict[str, Any]:
        """上传附件资源：POST media/upload_attachment?media_type=&attachment_type=1。

        - media_type 仅 image / video（朋友圈只支持图片、视频）
        - multipart/form-data 字段名 media（需 filename/filelength/content-type）
        - 大小 5B~10MB 前置强校验（越限不出站）
        - 返回 {"type", "media_id", "created_at"}；media_id 3 天有效、企业内
          应用间共享
        - 未返回 media_id → D4 显式抛错，绝不当成功
        """
        if media_type not in MOMENT_UPLOAD_MEDIA_TYPES:
            raise WeComApiError(
                None,
                f"非法 media_type: {media_type}（朋友圈只支持 {'/'.join(MOMENT_UPLOAD_MEDIA_TYPES)}）",
                "unknown",
            )
        size = len(content or b"")
        if size < MOMENT_UPLOAD_MIN_BYTES:
            raise WeComApiError(
                None, f"素材文件过小：{size} 字节（官方要求 >5B）", "unknown"
            )
        if size > MOMENT_UPLOAD_MAX_BYTES:
            raise WeComApiError(
                None, f"素材文件过大：{size} 字节 > {MOMENT_UPLOAD_MAX_BYTES} 字节", "unknown"
            )
        if not filename:
            raise WeComApiError(None, "素材文件名不可为空", "unknown")

        last_error: Optional[WeComApiError] = None
        for attempt in range(2):
            token = await self._get_token()
            params = {
                "access_token": token,
                "media_type": media_type,
                "attachment_type": ATTACHMENT_TYPE_MOMENT,
            }
            url = f"{WECOM_API_BASE}{MEDIA_UPLOAD_ATTACHMENT_PATH}"
            files = {"media": (filename, content, content_type or "application/octet-stream")}
            try:
                if self._http is not None:
                    resp = await self._http.post(
                        url, params=params, files=files, timeout=HTTP_TIMEOUT_SECONDS
                    )
                else:
                    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                        resp = await client.post(url, params=params, files=files)
            except httpx.TimeoutException:
                raise WeComApiError(None, "请求企微超时（10s）", "network_error") from None
            except httpx.HTTPError as exc:
                raise WeComApiError(
                    None, f"连接企微失败（{type(exc).__name__}）", "network_error"
                ) from None
            try:
                data = decode_response_json(resp)
            except ValueError as exc:
                raise WeComApiError(None, "企微响应非 JSON", "network_error") from exc

            errcode = data.get("errcode")
            if errcode in (40014, 42001) and attempt == 0:
                self._store.invalidate(self._config_id, CONTACT_TOKEN_SCOPE)
                logger.warning("客户联系 token 失效(errcode=%s)，已失效缓存并重放一次", errcode)
                last_error = WeComApiError(errcode, data.get("errmsg"), classify_error(errcode))
                continue
            if errcode not in (None, 0):
                raise WeComApiError(errcode, data.get("errmsg"), classify_error(errcode))
            assert_recognizable(data, KEY_MEDIA_ID, "media/upload_attachment", allow_scalar=True)
            # D4 双保险：media_id 必须是字符串/整数标量（容器值字符串化当成功同 jobid 缺口）
            raw_media_id = data.get(KEY_MEDIA_ID)
            if not isinstance(raw_media_id, (str, int)):
                raise MomentContractError(
                    "企微朋友圈接口 media/upload_attachment 返回的 media_id 非标量"
                    f"（类型 {type(raw_media_id).__name__}），已拒绝按成功处理"
                )
            media_id = str(raw_media_id).strip()
            if not media_id:
                raise MomentContractError(
                    "企微朋友圈接口 media/upload_attachment 未返回 media_id，已拒绝按成功处理"
                )
            return {
                "type": str(data.get("type") or media_type),
                KEY_MEDIA_ID: media_id,
                KEY_CREATED_AT: data.get(KEY_CREATED_AT),
            }
        raise last_error or WeComApiError(None, "未知上传失败", "unknown")


# 进程级共享限流器：朋友圈创建 10 条/分钟（RateLimiter 兜底；rate_limiter 注入时以注入为准）
_moment_rate_limiter: Optional[RateLimiter] = None


def get_moment_rate_limiter() -> RateLimiter:
    """惰性创建朋友圈创建限流器（并发 1 + 最小间隔 6s；异步上下文中首次调用）。"""
    global _moment_rate_limiter
    if _moment_rate_limiter is None:
        _moment_rate_limiter = RateLimiter(
            max_concurrency=MOMENT_CREATE_CONCURRENCY,
            min_interval=MOMENT_CREATE_MIN_INTERVAL_SECONDS,
        )
    return _moment_rate_limiter
