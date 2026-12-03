# -*- coding: utf-8 -*-
"""朋友圈接口契约：官方字段名 / 限制 / 状态枚举的**单一事实来源**（moment_design §1.3 D1）。

背景（2026-11-25 标签库事故，docs/fix_tag_contract_2026-11-25.md §七）：
- 「按错误字段名解析企微响应」导致同步恒为 0 且测试全绿——mock 与实现错在同一处。
- 教训：对外部接口的假设必须用真实响应验证；字段名不得散落字符串字面量。

本模块的 GOLDEN_* 夹具**逐字复制**官方文档 JSON（moment_design §1.2.2，2025/09/11 与
2025/06/10 更新版本），是金标准测试（tests/test_moment_contract.py）与运行时解析
（wecom_client/moment.py、app/sync/moment_receipt.py）的共同契约：

- 客户端 / 同步服务 / 测试一律 import 本模块取字段名常量，**禁止散落字符串字面量**
- mock 不得按实现返回结构编写；夹具即官方原文
- 「0 条不是成功」（D3）：结构认不出 → SHAPE 显式失败；空回执不推进终态
"""
from typing import Any, Dict

# ---------------------------------------------------------------------------
# 官方响应字段名（真实契约，逐字核实自官方文档，禁止改动）
# ---------------------------------------------------------------------------
KEY_ERRCODE = "errcode"
KEY_ERRMSG = "errmsg"
KEY_JOBID = "jobid"                     # add_moment_task 返回（异步任务 id，非 moment_id！）
KEY_STATUS = "status"                   # get_moment_task_result：1 开始 / 2 创建中 / 3 已完成
KEY_TYPE = "type"                       # 固定 "add_moment_task"
KEY_RESULT = "result"                   # get_moment_task_result 的结果对象（status=3 时承载 moment_id）
KEY_MOMENT_ID = "moment_id"             # 朋友圈 id（get_moment_task_result.result 内）
KEY_INVALID_SENDER_LIST = "invalid_sender_list"                       # 无效执行成员
KEY_INVALID_EXTERNAL_CONTACT_LIST = "invalid_external_contact_list"   # 无效可见标签
KEY_MOMENT_LIST = "moment_list"         # get_moment_list（不是 task_list！）
KEY_TASK_LIST = "task_list"             # get_moment_task（成员级回执，不是 detail_list！）
KEY_CUSTOMER_LIST = "customer_list"     # get_moment_send_result / get_moment_customer_list
KEY_NEXT_CURSOR = "next_cursor"
KEY_PUBLISH_STATUS = "publish_status"   # 成员发表状态 0/1（不是群发的 status 0-4 五态！）
KEY_USERID = "userid"                   # task_list 元素的成员字段（不是 sender_userid）
KEY_EXTERNAL_USERID = "external_userid" # send_result 元素只有该字段（无 userid，落库 userid 由请求参数补）
KEY_MEDIA_ID = "media_id"
KEY_CREATED_AT = "created_at"
KEY_TEXT = "text"
KEY_CONTENT = "content"
KEY_ATTACHMENTS = "attachments"
KEY_VISIBLE_RANGE = "visible_range"
KEY_SENDER_LIST = "sender_list"
KEY_USER_LIST = "user_list"
KEY_DEPARTMENT_LIST = "department_list"
KEY_EXTERNAL_CONTACT_LIST = "external_contact_list"
KEY_TAG_LIST = "tag_list"
KEY_CREATE_TIME = "create_time"
KEY_CREATE_TYPE = "create_type"         # 0 企业 / 1 个人
KEY_VISIBLE_TYPE = "visible_type"       # 0 部分可见 / 1 公开
KEY_CREATOR = "creator"                 # get_moment_list 的创建成员 userid
KEY_IMAGE = "image"                     # get_moment_list 附件三形态（与 add 请求的 msgtype 同名）
KEY_VIDEO = "video"
KEY_LINK = "link"

# ---------------------------------------------------------------------------
# 官方限制常量（§1.2.3，schemas.py / 客户端前置强校验同源）
# ---------------------------------------------------------------------------
MOMENT_TEXT_CHAR_LIMIT = 2000           # text.content ≤2000 字 / 4000 字节
MOMENT_TEXT_BYTE_LIMIT = 4000
MOMENT_IMAGE_LIMIT = 9                  # 附件三选一：图片 ≤9 或 视频 1 或 链接 1
MOMENT_VIDEO_LIMIT = 1
MOMENT_LINK_LIMIT = 1
MOMENT_SENDER_LIMIT = 100               # 本地保守上限（官方 user_list ≤10 万）
MOMENT_TAG_LIMIT = 100                  # 本地保守上限
MOMENT_UPLOAD_MAX_BYTES = 10 * 1024 * 1024   # image/video/file 均 ≤10MB
MOMENT_UPLOAD_MIN_BYTES = 5             # 官方「文件 >5B」
MOMENT_MEDIA_TTL_SECONDS = 3 * 86400    # media_id 3 天有效
MOMENT_CREATE_CONCURRENCY = 1           # 官方社区实证：并发不能超过 1（3 并发即 45033）
MOMENT_CREATE_MIN_INTERVAL_SECONDS = 6.0  # 10 条/分钟 → 单次创建最小间隔 6s（RateLimiter 兜底）
MOMENT_LIST_PAGE_LIMIT = 20             # get_moment_list 单页 ≤20（官方；Apifox 镜像的 100 是错的）
MOMENT_TASK_PAGE_LIMIT = 1000           # get_moment_task 单页 ≤1000（默认 500）
MOMENT_SEND_RESULT_PAGE_LIMIT = 5000    # get_moment_send_result 单页 ≤5000（默认 3000）
MOMENT_SYNC_WINDOW_DAYS = 30            # get_moment_list 起止间隔 ≤30 天
MOMENT_JOB_TTL_HOURS = 24               # jobid 24h 有效（超时未 status=3 → failed）
# 分页/批量安全兜底（防异常 next_cursor 死循环 / 大任务拖垮轮询，同 msg_receipt 口径）
MOMENT_LIST_PAGE_SAFE = 50
MAX_SEND_RESULT_PAGES = 50
MAX_MEMBERS_PER_REFRESH = 200
SEND_DETAIL_FLUSH_BATCH = 500           # 每 500 行 flush 一次（单事务防过大）

# ---------------------------------------------------------------------------
# 状态枚举
# ---------------------------------------------------------------------------
# 本地状态机（wecom_moment_task.status）：
# submitting → created → confirming → done / partial；submitting → failed
MOMENT_STATUS_SUBMITTING = "submitting"
MOMENT_STATUS_CREATED = "created"
MOMENT_STATUS_CONFIRMING = "confirming"
MOMENT_STATUS_DONE = "done"
MOMENT_STATUS_PARTIAL = "partial"
MOMENT_STATUS_FAILED = "failed"

# 阶段 A 可推进状态（有 jobid）；阶段 B 可推进状态（有 moment_id）
MOMENT_STAGE_A_STATUSES = (MOMENT_STATUS_SUBMITTING,)
MOMENT_STAGE_B_STATUSES = (MOMENT_STATUS_CREATED, MOMENT_STATUS_CONFIRMING)
# 绝对终态（回执不再推进）；done/partial 允许手动刷新再拉一轮
MOMENT_TERMINAL_STATUSES = (MOMENT_STATUS_DONE, MOMENT_STATUS_PARTIAL, MOMENT_STATUS_FAILED)

# 对账叠加告警标记（wecom_moment_task.reconcile_flag 列值；§10.1.5/§10.7 #2：
# 本地有而企微 moment_list 查不到 → 写本值；对账命中匹配置 NULL；不改 status）
RECONCILE_FLAG_SUSPICIOUS_EMPTY = "suspicious_empty"

# 官方 get_moment_task_result.status
JOB_STATUS_STARTED = 1
JOB_STATUS_CREATING = 2
JOB_STATUS_FINISHED = 3

# 官方 task_list[].publish_status（只有两态，不是群发 0-4）
PUBLISH_STATUS_UNPUBLISHED = 0
PUBLISH_STATUS_PUBLISHED = 1

# 官方 create_type / visible_type
CREATE_TYPE_CORP = 0
CREATE_TYPE_PERSONAL = 1
VISIBLE_TYPE_PARTIAL = 0
VISIBLE_TYPE_PUBLIC = 1


class MomentContractError(Exception):
    """企微朋友圈接口返回结构无法识别（error_code 固定 "SHAPE"）。

    口径（D2）：绝不静默按空结果处理——上层据此显式失败/告警（502 响应、
    对账 failed、suspicious_empty），绝不把「0 条」当成功。
    """

    error_code = "SHAPE"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def assert_recognizable(
    data: Any, expected_key: str, api_name: str, allow_scalar: bool = False
) -> None:
    """响应结构守卫（D2，同 app/sync/tags.py::_assert_recognizable 口径）。

    - errcode 必须为 None 或 0（非 0 由客户端 _request 层抛 WeComApiError，双保险）
    - expected_key 必须在响应顶层：默认要求值为 list/dict（空容器放行——空列表
      是合法响应，结构不认识才是错误）；allow_scalar=True 用于标量键
      （jobid / media_id），要求值为非 None 标量（空串由调用方按 D4 显式抛错）
    - 不满足 → 抛 MomentContractError（SHAPE），错误信息附「顶层键=sorted(keys)」
    """
    if not isinstance(data, dict):
        raise MomentContractError(
            f"企微朋友圈接口 {api_name} 返回结构无法识别（非对象），已拒绝按空结果处理"
        )
    errcode = data.get(KEY_ERRCODE)
    if errcode not in (None, 0):
        raise MomentContractError(
            f"企微朋友圈接口 {api_name} 返回 errcode={errcode}（非成功），已拒绝继续解析"
        )
    value = data.get(expected_key)
    if isinstance(value, (list, dict)):
        return
    if allow_scalar and isinstance(value, (str, int, float)) and value is not None:
        if not (isinstance(value, str) and not value.strip()):
            return
    keys = sorted(data.keys()) if isinstance(data, dict) else []
    raise MomentContractError(
        f"企微朋友圈接口 {api_name} 返回了无法识别的结构"
        f"（缺少 {expected_key} 键），顶层键={keys}，已拒绝按空结果处理"
    )


def compute_status(total: int, published: int, current: str) -> str:
    """阶段 B 状态机推进（纯函数，便于单测；口径对齐 msg_receipt.compute_status）。

    - total：执行成员总数（任务圈选，回执明细可能尚未到齐）
    - published：回执聚合的已发表（publish_status=1）成员数
    - current：任务当前状态（终态不推进）

    规则（D3-③：全量拉取空结果不是成功）：
    - total <= 0 → 保持 current（无成员可判定，绝不推 done）
    - 回执为 0 条（published==0 且 total>0 但无任何已知回执）→ 由调用方保持
      created/confirming（本函数收到 published=0 即返回 confirming 语义前的 created 判定交调用方，
      这里以 published>0 作为「有回执」信号）
    - published == total → done
    - 0 < published < total → confirming
    - published == 0 → created（保持初始确认态，不推进）
    """
    if current in MOMENT_TERMINAL_STATUSES:
        return current
    if total <= 0:
        return current
    if published >= total:
        return MOMENT_STATUS_DONE
    if published > 0:
        return MOMENT_STATUS_CONFIRMING
    return MOMENT_STATUS_CREATED


# ---------------------------------------------------------------------------
# GOLDEN_*：官方请求/响应 JSON 原文（moment_design §1.2.2 逐字复制，id 换占位值）
# 金标准测试逐字断言；mock 不得按实现返回结构编写。
# ---------------------------------------------------------------------------

# ① add_moment_task 请求体（官方 95094）
GOLDEN_ADD_MOMENT_TASK_REQUEST: Dict[str, Any] = {
    "text": {"content": "文本消息内容"},
    "attachments": [
        {"msgtype": "image", "image": {"media_id": "MEDIA_ID"}},
        {"msgtype": "video", "video": {"media_id": "MEDIA_ID"}},
        {"msgtype": "link", "link": {
            "title": "消息标题",
            "url": "https://example.link.com/path",
            "media_id": "MEDIA_ID",
        }},
    ],
    "visible_range": {
        "sender_list": {"user_list": ["zhangshan", "lisi"], "department_list": [2, 3]},
        "external_contact_list": {"tag_list": ["etXXXXXXXXXX", "etYYYYYYYYYY"]},
    },
}

# ① add_moment_task 响应（注意：是 jobid，不是 moment_id）
GOLDEN_ADD_MOMENT_TASK_RESPONSE: Dict[str, Any] = {
    "errcode": 0,
    "errmsg": "ok",
    "jobid": "xxxx",
}

# ② get_moment_task_result 响应（官方 95094）
GOLDEN_GET_MOMENT_TASK_RESULT: Dict[str, Any] = {
    "errcode": 0,
    "errmsg": "ok",
    "status": 1,
    "type": "add_moment_task",
    "result": {
        "errcode": 0,
        "errmsg": "ok",
        "moment_id": "xxxx",
        "invalid_sender_list": {"user_list": ["zhangshan", "lisi"], "department_list": [2, 3]},
        "invalid_external_contact_list": {"tag_list": ["xxx"]},
    },
}

# ③ get_moment_list 请求（官方 93443）
GOLDEN_GET_MOMENT_LIST_REQUEST: Dict[str, Any] = {
    "start_time": 1605000000,
    "end_time": 1605172726,
    "creator": "zhangsan",
    "filter_type": 1,
    "cursor": "CURSOR",
    "limit": 10,
}

# ③ get_moment_list 响应（官方 93443）
GOLDEN_GET_MOMENT_LIST_RESPONSE: Dict[str, Any] = {
    "errcode": 0,
    "errmsg": "ok",
    "next_cursor": "CURSOR",
    "moment_list": [
        {
            "moment_id": "momxxx",
            "creator": "xxxx",
            "create_time": 1605000000,
            "create_type": 1,
            "visible_type": 1,
            "text": {"content": "test"},
            "image": [{"media_id": "WWCISP_xxxxx"}],
            "video": {"media_id": "WWCISP_xxxxx", "thumb_media_id": "WWCISP_xxxxx"},
            "link": {"title": "腾讯网-QQ.COM", "url": "https://www.qq.com"},
            "location": {
                "latitude": "23.10647",
                "longitude": "113.32446",
                "name": "广州市 · 广州塔",
            },
        }
    ],
}

# ④ get_moment_task 请求（官方 93443）
GOLDEN_GET_MOMENT_TASK_REQUEST: Dict[str, Any] = {
    "moment_id": "momxxx",
    "cursor": "CURSOR",
    "limit": 10,
}

# ④ get_moment_task 响应（字段名 task_list + userid + publish_status）
GOLDEN_GET_MOMENT_TASK_RESPONSE: Dict[str, Any] = {
    "errcode": 0,
    "errmsg": "ok",
    "next_cursor": "CURSOR",
    "task_list": [{"userid": "zhangsan", "publish_status": 1}],
}

# ⑤ get_moment_customer_list 响应（官方 93443，本期预留不调用）
GOLDEN_GET_MOMENT_CUSTOMER_LIST_RESPONSE: Dict[str, Any] = {
    "errcode": 0,
    "errmsg": "ok",
    "next_cursor": "CURSOR",
    "customer_list": [
        {"userid": "xxx", "external_userid": "woAJ2GCAAAXtWyujaWJHDDGi0mACCCC"}
    ],
}

# ⑥ get_moment_send_result 响应（官方 93443；元素只有 external_userid，无 userid）
GOLDEN_GET_MOMENT_SEND_RESULT_RESPONSE: Dict[str, Any] = {
    "errcode": 0,
    "errmsg": "ok",
    "next_cursor": "CURSOR",
    "customer_list": [{"external_userid": "woAJ2GCAAAXtWyujaWJHDDGi0mACCCC"}],
}

# ⑦ get_moment_comments 响应（官方 93443，本期预留不调用）
GOLDEN_GET_MOMENT_COMMENTS_RESPONSE: Dict[str, Any] = {
    "errcode": 0,
    "errmsg": "ok",
    "comment_list": [
        {"external_userid": "woAJ2GCAAAXtWyujaWJHDDGi0mACAAA", "create_time": 1605172726},
        {"userid": "zhangshan", "create_time": 1605172729},
    ],
    "like_list": [
        {"external_userid": "woAJ2GCAAAXtWyujaWJHDDGi0mACBBB", "create_time": 1605172726},
        {"userid": "zhangshan", "create_time": 1605172720},
    ],
}

# ⑧ media/upload_attachment 响应（官方 95098）
GOLDEN_UPLOAD_ATTACHMENT_RESPONSE: Dict[str, Any] = {
    "errcode": 0,
    "errmsg": "",
    "type": "image",
    "media_id": "1G6nrLmr5EC3MMb_-zK1dDdzmd0p7cNliYu9V5w7o8K0",
    "created_at": 1380000000,
}
