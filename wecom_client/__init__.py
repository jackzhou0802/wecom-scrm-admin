# -*- coding: utf-8 -*-
"""wecom_client：企微 API 防腐层（ACL）。

报告修订 R3：核心链路自研轻量防腐层，不依赖 wechatpy。
所有企微出站调用必须经过本模块，业务代码禁止直接拼 URL。
"""
from wecom_client.contacts import (  # noqa: F401
    ContactsClient,
    WeComApiError,
    sanitize_errmsg,
)
from wecom_client.rate_limit import (  # noqa: F401
    RateLimiter,
    get_default_rate_limiter,
    get_shared_api_pacer,
    get_shared_rate_limiter,
)
from wecom_client.token import (  # noqa: F401
    TokenResult,
    TokenStore,
    classify_error,
    fetch_token,
    token_store,
)
