# -*- coding: utf-8 -*-
"""企微接入凭证解析。

两套常用 Secret（均可选其一，按场景优先）：

1. **自建应用 Secret**（``app_secret_enc``）
   - 客户/群/标签/群发/统计/分配/活码等
   - 前提：应用已加入「客户联系 → 可调用接口的应用」，并配置可见范围、企业可信 IP

2. **通讯录同步 Secret**（``contact_secret_enc`` 列，UI 文案为「通讯录同步 Secret」）
   - 部门/成员同步（department/list、user/list）
   - 来源：企微后台「管理工具 → 通讯录同步」
   - 未配置时回退自建应用 Secret（应用需具备通讯录读取权限）

历史兼容：旧数据若只存了客户联系系统 Secret 在 ``contact_secret_enc``，
客户 API 在无 app_secret 时仍可回退使用该列。
"""
from __future__ import annotations

from typing import Any, Optional

from app.crypto import EnvelopeCipher, safe_decrypt


def has_api_secret(cfg: Any) -> bool:
    """是否具备可调企微 API 的凭证。"""
    if cfg is None:
        return False
    return bool(getattr(cfg, "app_secret_enc", None) or getattr(cfg, "contact_secret_enc", None))


def decrypt_api_secret(cfg: Any, cipher: Optional[EnvelopeCipher] = None) -> str:
    """客户相关 API Secret：优先自建应用，回退通讯录/旧客户联系列。"""
    if cfg is None:
        raise ValueError("尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    enc = getattr(cfg, "app_secret_enc", None) or getattr(cfg, "contact_secret_enc", None)
    if not enc:
        raise ValueError("未配置自建应用 Secret，请先在「企微接入配置」填写并保存")
    return safe_decrypt(cipher or EnvelopeCipher(), enc)


def decrypt_directory_secret(cfg: Any, cipher: Optional[EnvelopeCipher] = None) -> str:
    """通讯录同步 Secret：优先「通讯录同步」列，回退自建应用 Secret。"""
    if cfg is None:
        raise ValueError("尚未配置企微接入信息，请先在「企微接入配置」完成配置")
    enc = getattr(cfg, "contact_secret_enc", None) or getattr(cfg, "app_secret_enc", None)
    if not enc:
        raise ValueError(
            "未配置通讯录同步 Secret：请在「管理工具 → 通讯录同步」获取并填写，"
            "或填写具备通讯录权限的自建应用 Secret"
        )
    return safe_decrypt(cipher or EnvelopeCipher(), enc)


def require_api_secret_or_400(cfg: Any) -> None:
    """路由前置校验用：缺配置时抛 FastAPI HTTPException 400。"""
    from fastapi import HTTPException

    if cfg is None:
        raise HTTPException(
            status_code=400,
            detail="尚未配置企微接入信息，请先在「企微接入配置」完成配置",
        )
    if not has_api_secret(cfg):
        raise HTTPException(
            status_code=400,
            detail="未配置自建应用 Secret（请在企微后台将应用加入「客户联系 → 可调用接口的应用」后填写 Secret）",
        )
