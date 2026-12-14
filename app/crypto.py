# -*- coding: utf-8 -*-
"""KEK/DEK 信封加密（AES-256-GCM）+ 敏感字段列级加密与盲索引（W4）。

规范来源：《技术方案评估报告》§2.1.1 / §2.1.2
- KEK 主密钥来自环境变量 SCRM_KEK（32 字节 base64），不落库、不进 Git、不进日志
- 每条 secret 独立随机 DEK；DEK 由 KEK 包裹加密（enc_dek）
- 密文落库为 JSON 编码的完整元组：ciphertext / enc_dek / key_version / nonce / dek_nonce
- GCM nonce 每次随机生成，绝不复用
- SCRM_KEK 未设置或长度错误时启动即抛错，绝不静默降级为明文

W4 追加（报告 §2.1.2「列级加密 + 盲索引」）：
- encrypt_sensitive / decrypt_sensitive：敏感字段（unionid 等）列级 AES-GCM 加密，
  复用 KEK/DEK 信封体系（每值独立 DEK，密文元组存 TEXT）
- blind_index：HMAC-SHA256(KEK 派生密钥, value) 十六进制盲索引，
  支持等值查询/去重校验且不落明文（派生密钥经域分隔信息 SCRM_BLIND_INDEX_INFO 派生，
  与 KEK 本身的用途隔离）
"""
import base64
import hashlib
import hmac
import json
import os
from typing import Any, Dict, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# KEK 版本号（轮换 KEK 时升版本，旧密文按 key_version 兼容解密）
KEY_VERSION: str = os.getenv("SCRM_KEK_VERSION", "v1")

# 密文 JSON 结构版本
_PAYLOAD_VERSION: int = 1
_KEY_LEN: int = 32  # AES-256
_NONCE_LEN: int = 12  # GCM 推荐 96-bit IV

# 盲索引派生域分隔信息（保证盲索引密钥与 KEK 其它用途不可互换）
_BLIND_INDEX_INFO = b"scrm:blind-index:v1"

# KEK 进程级缓存（启动校验后复用，避免每次调用重复读取环境变量）
_KEK_CACHE: Optional[bytes] = None


class CryptoConfigError(RuntimeError):
    """KEK 配置缺失/非法——启动期直接失败，禁止降级。"""


def _load_kek() -> bytes:
    """从环境变量加载 KEK，缺失或非 32 字节即抛 CryptoConfigError。"""
    raw = os.getenv("SCRM_KEK", "").strip()
    if not raw:
        raise CryptoConfigError(
            "环境变量 SCRM_KEK 未设置。请先生成 32 字节主密钥并注入："
            "python -c \"import base64,os;print(base64.b64encode(os.urandom(32)).decode())\""
        )
    try:
        kek = base64.b64decode(raw, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise CryptoConfigError(f"SCRM_KEK 不是合法的 base64 字符串: {exc}") from exc
    if len(kek) != _KEY_LEN:
        raise CryptoConfigError(
            f"SCRM_KEK 解码后为 {len(kek)} 字节，必须为 {_KEY_LEN} 字节（AES-256）"
        )
    return kek


class EnvelopeCipher:
    """信封加解密器。

    - encrypt(plaintext) -> str：随机 DEK 加密数据 + KEK 包裹 DEK，返回 JSON 密文元组
    - decrypt(payload_str) -> str：解密还原明文（仅内存短暂持有，禁止落日志）
    """

    def __init__(self, kek: bytes | None = None) -> None:
        self._kek: bytes = kek if kek is not None else _load_kek()
        self._kek_aesgcm = AESGCM(self._kek)

    # ---------- 加密 ----------
    def encrypt(self, plaintext: str) -> str:
        """明文 -> JSON 密文元组（含 ciphertext/enc_dek/key_version/nonce/dek_nonce）。"""
        if not isinstance(plaintext, str) or not plaintext:
            raise ValueError("待加密明文必须为非空字符串")
        # 1. 每条 secret 独立随机 DEK
        dek = os.urandom(_KEY_LEN)
        # 2. DEK 加密明文（nonce 每次随机，绝不复用）
        nonce = os.urandom(_NONCE_LEN)
        ciphertext = AESGCM(dek).encrypt(nonce, plaintext.encode("utf-8"), b"")
        # 3. KEK 包裹 DEK（nonce 同样每次随机）
        dek_nonce = os.urandom(_NONCE_LEN)
        enc_dek = self._kek_aesgcm.encrypt(dek_nonce, dek, b"")
        payload: Dict[str, Any] = {
            "v": _PAYLOAD_VERSION,
            "key_version": KEY_VERSION,
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
            "enc_dek": base64.b64encode(enc_dek).decode("ascii"),
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "dek_nonce": base64.b64encode(dek_nonce).decode("ascii"),
        }
        return json.dumps(payload, ensure_ascii=False)

    # ---------- 解密 ----------
    def decrypt(self, payload_str: str | None) -> str:
        """JSON 密文元组 -> 明文。篡改/错钥抛 InvalidTag 或 ValueError。"""
        if not payload_str:
            raise ValueError("密文为空")
        try:
            payload = json.loads(payload_str)
        except json.JSONDecodeError as exc:
            raise ValueError("密文不是合法 JSON") from exc
        try:
            nonce = base64.b64decode(payload["nonce"])
            ciphertext = base64.b64decode(payload["ciphertext"])
            enc_dek = base64.b64decode(payload["enc_dek"])
            dek_nonce = base64.b64decode(payload["dek_nonce"])
        except (KeyError, ValueError) as exc:
            raise ValueError("密文元组缺少必要字段或字段非法") from exc
        # 按 key_version 选择 KEK（当前单版本，多版本时在此扩展映射表）
        dek = self._kek_aesgcm.decrypt(dek_nonce, enc_dek, b"")
        plaintext_bytes = AESGCM(dek).decrypt(nonce, ciphertext, b"")
        return plaintext_bytes.decode("utf-8")

    @staticmethod
    def key_version_of(payload_str: str | None) -> str | None:
        """读取密文元组中的 key_version（不解密，供运维巡检）。"""
        if not payload_str:
            return None
        try:
            return json.loads(payload_str).get("key_version")
        except json.JSONDecodeError:
            return None


class DecryptError(Exception):
    """解密失败（含 InvalidTag）统一异常，避免向上层泄露密文细节。"""


def safe_decrypt(cipher: EnvelopeCipher, payload_str: str | None) -> str:
    """解密并统一异常；解密失败时抛 DecryptError（不携带任何密文内容）。"""
    try:
        return cipher.decrypt(payload_str)
    except (InvalidTag, ValueError) as exc:
        raise DecryptError(f"密文解密失败（key_version={KEY_VERSION}）: {type(exc).__name__}") from exc


# ---------------------------------------------------------------------------
# W4：敏感字段列级加密 + 盲索引（评估报告 §2.1.2）
# ---------------------------------------------------------------------------
def _cached_kek() -> bytes:
    """KEK 进程级缓存加载（首次调用触发环境变量校验）。"""
    global _KEK_CACHE
    if _KEK_CACHE is None:
        _KEK_CACHE = _load_kek()
    return _KEK_CACHE


# 敏感字段加密器进程级单例（每值独立随机 DEK，密文元组同 secret 体系）
# 注意：单例变量与取值函数必须不同名，否则函数定义会覆盖 None 初值导致
# 「'function' object has no attribute 'encrypt'」
_SENSITIVE_CIPHER: Optional[EnvelopeCipher] = None


def _sensitive_cipher() -> EnvelopeCipher:
    global _SENSITIVE_CIPHER
    if _SENSITIVE_CIPHER is None:
        _SENSITIVE_CIPHER = EnvelopeCipher(_cached_kek())
    return _SENSITIVE_CIPHER


def encrypt_sensitive(value: str | None) -> str | None:
    """敏感字段（unionid / 预留 mobile 等）加密：明文 -> JSON 密文元组（存 TEXT）。

    空值原样返回 None（敏感字段可空）。明文仅在调用栈内存短暂存在，禁止落日志。
    """
    if not value:
        return None
    return _sensitive_cipher().encrypt(value)


def decrypt_sensitive(payload: str | None) -> str | None:
    """敏感字段解密：密文元组 -> 明文（仅 admin 明文查看链路使用，须落审计）。

    空值返回 None；解密失败抛 DecryptError（不泄露密文内容）。
    """
    if not payload:
        return None
    return safe_decrypt(_sensitive_cipher(), payload)


def blind_index(value: str | None) -> str | None:
    """盲索引：HMAC-SHA256(KEK 派生密钥, value) 十六进制（64 字符）。

    - 同一 KEK 下同一明文恒定同值（支持等值查询/去重校验）
    - 派生密钥与 KEK 其它用途域分隔，拖库无法从盲索引反推明文
    - 空值返回 None
    """
    if not value:
        return None
    derived = hmac.new(_cached_kek(), _BLIND_INDEX_INFO, hashlib.sha256).digest()
    return hmac.new(derived, value.encode("utf-8"), hashlib.sha256).hexdigest()


def derive_key(info: bytes) -> bytes:
    """从 KEK 派生用途隔离的子密钥：HMAC-SHA256(KEK, info)。

    用途：短效签名类场景（如导出下载票据）需要一把与信封加密、盲索引都互不
    可互换的密钥。用 info 做域分隔，避免同一 KEK 在不同用途间被重放/串用。

    - 不改 KEK、不落库、不进日志；进程内缓存 KEK，派生开销可忽略
    - info 必须带版本前缀（如 b"scrm:export-download-ticket:v1"），升级口径时换 info
    """
    if not info:
        raise ValueError("派生信息 info 不能为空")
    return hmac.new(_cached_kek(), info, hashlib.sha256).digest()
