# -*- coding: utf-8 -*-
"""企微「会话内容存档」协议解密原语（W11，方案 §2.4）。

把 `scripts/verify_chatarchive_decrypt.py` 已验证 PASS 的解密口径落成正式模块：
    - encrypt_random_key : base64 decode -> RSA-2048 私钥 + PKCS#1 v1.5 解密 -> random_key(AES 密钥)
    - encrypt_chat_msg   : base64 decode -> AES-256-CBC(random_key, IV=random_key[:16]) 解密
                           -> PKCS7 去填充 -> UTF-8 明文 JSON 字符串

安全红线（chatarchive_backend_tasks.md §共享知识 3）：
    - 本模块只做「企微协议解密」，与 `app/crypto.py`（EnvelopeCipher / encrypt_sensitive /
      blind_index 的本地 AES-GCM 落库加密）**严格分离，严禁互相 import 原语**。
    - RSA 私钥明文仅在解密瞬间存在于内存，不写日志、不写响应、不落库明文。
    - 异常消息一律不含任何密文/明文内容（只抛 ValueError，由同步引擎捕获写死信）。
"""
from __future__ import annotations

import base64
from typing import Tuple

from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# ---------------------------------------------------------------------------
# 常量（固化解密口径，统一声明，禁止散落魔法值）
# ---------------------------------------------------------------------------
RSA_KEY_SIZE = 2048          # 企微要求 RSA-2048，固定 2048 位
AES_KEY_SIZE = 32            # AES-256 密钥长度（32 字节）
AES_BLOCK_SIZE = 16          # AES 块大小 / IV 长度（16 字节）
PUBLIC_KEY_EXPONENT = 65537  # RSA 公钥指数（标准值，企微要求）


def generate_rsa_keypair() -> Tuple[str, str]:
    """生成 RSA-2048 密钥对，返回 (公钥 PEM 字符串, 私钥 PEM 字符串)。

    用途（方案 §2.4 / 配置接口「服务端生成密钥对」）：
        - 企微「会话内容存档」要求企业自行生成 RSA-2048 密钥对，公钥上传企微管理后台，
          企微用该公钥加密随机 AES 密钥（random_key）；企业侧保管私钥用于解密。
        - 固定 2048 位 + 公钥指数 65537（企微官方要求）。

    Returns:
        (public_key_pem, private_key_pem)：均为 PKCS#8 无加密 PEM 格式字符串。
    """
    # 生成 RSA 私钥（2048 位 + 标准公钥指数 65537）
    private_key = rsa.generate_private_key(
        public_exponent=PUBLIC_KEY_EXPONENT,
        key_size=RSA_KEY_SIZE,
    )
    # 从私钥导出公钥
    public_key = private_key.public_key()
    # 私钥序列化为 PKCS#8 PEM（未加密；落库前由调用方用 EnvelopeCipher 加密，本模块不负责）
    private_key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    # 公钥序列化为 SubjectPublicKeyInfo PEM（公钥非敏感，可明文存储/返回）
    public_key_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return public_key_pem, private_key_pem


def load_private_key(private_key_pem: str):
    """载入 RSA 私钥对象（serialization.load_pem_private_key 封装，password=None）。

    Args:
        private_key_pem: 企业持有的 RSA 私钥 PEM（PKCS#8 无加密）。

    Returns:
        cryptography 私钥对象（可调用 .decrypt 做 PKCS#1 v1.5 解密）。

    Raises:
        ValueError: 私钥 PEM 非法或解析失败（不携带私钥内容）。
    """
    try:
        return serialization.load_pem_private_key(
            private_key_pem.encode("utf-8"),
            password=None,
        )
    except Exception as exc:  # noqa: BLE001  各种密码学解析异常统一收敛，不泄露细节
        raise ValueError("RSA 私钥解析失败") from exc


def decrypt_random_key(encrypt_random_key_b64: str, private_key_pem: str) -> bytes:
    """解密 random_key：base64 decode -> RSA 私钥 PKCS#1 v1.5 解密 -> 32 字节 AES 密钥。

    解密链路第一步：企微用企业公钥加密的 random_key，只有企业私钥能解开。

    Args:
        encrypt_random_key_b64: encrypt_random_key 字段值（标准 base64 字符串）。
        private_key_pem: 企业 RSA 私钥 PEM。

    Returns:
        random_key：32 字节 AES-256 密钥（bytes）。

    Raises:
        ValueError: base64 非法 / RSA 解密失败（密钥不匹配或密文损坏）/ 长度异常。
    """
    # 1) base64 解码为密文字节串（非法 base64 统一按解密失败处理，不泄露原文）
    try:
        encrypt_random_key = base64.b64decode(encrypt_random_key_b64)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("encrypt_random_key base64 解码失败") from exc

    # 2) 载入 RSA 私钥
    private_key = load_private_key(private_key_pem)

    # 3) RSA 私钥 + PKCS#1 v1.5 解密，得到 random_key
    try:
        random_key = private_key.decrypt(
            encrypt_random_key,
            asym_padding.PKCS1v15(),
        )
    except Exception as exc:  # noqa: BLE001
        raise ValueError("random_key RSA 解密失败（私钥不匹配或密文损坏）") from exc

    # 校验密钥长度，确保口径正确（AES-256 需要 32 字节）
    if len(random_key) != AES_KEY_SIZE:
        raise ValueError(
            f"解密得到的 random_key 长度异常：期望 {AES_KEY_SIZE} 字节，实际 {len(random_key)} 字节"
        )
    return random_key


def decrypt_chat_msg(encrypt_chat_msg_b64: str, random_key: bytes) -> str:
    """解密 chat_msg：base64 decode -> AES-256-CBC(IV=key[:16]) -> PKCS7 去填充 -> 明文。

    解密链路第二步：用第一步解出的 random_key 解密消息体密文。
    口径固化：AES-256-CBC；IV = random_key[:16]；解密后 PKCS7 去填充。

    Args:
        encrypt_chat_msg_b64: encrypt_chat_msg 字段值（标准 base64 字符串）。
        random_key: 第一步解出的 32 字节 AES-256 密钥。

    Returns:
        明文消息（UTF-8 解码后的字符串，通常为 JSON）。

    Raises:
        ValueError: base64 非法 / AES 解密失败 / PKCS7 去填充失败 / UTF-8 解码失败。
    """
    # 1) base64 解码为密文字节串
    try:
        encrypt_chat_msg = base64.b64decode(encrypt_chat_msg_b64)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("encrypt_chat_msg base64 解码失败") from exc

    # 2) IV 取 random_key 前 16 字节（企微官方口径）
    iv = random_key[:AES_BLOCK_SIZE]

    # 3) AES-256-CBC 解密
    try:
        cipher = Cipher(algorithms.AES(random_key), modes.CBC(iv))
        decryptor = cipher.decryptor()
        padded_plaintext = decryptor.update(encrypt_chat_msg) + decryptor.finalize()
    except Exception as exc:  # noqa: BLE001
        raise ValueError("chat_msg AES 解密失败") from exc

    # 4) PKCS7 去填充，恢复原始明文
    try:
        unpadder = sym_padding.PKCS7(128).unpadder()
        plaintext_bytes = unpadder.update(padded_plaintext) + unpadder.finalize()
    except Exception as exc:  # noqa: BLE001
        raise ValueError("chat_msg PKCS7 去填充失败") from exc

    # 5) UTF-8 解码为字符串
    try:
        return plaintext_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("chat_msg 明文不是合法 UTF-8") from exc


def decrypt_chatdata_item(item: dict, private_key_pem: str) -> dict:
    """逐条解密 getchatdata 返回的单条记录，回填 `plaintext` 字段（保留原始字段）。

    Args:
        item: getchatdata 返回 chatdata 数组中的单条 dict，需含
              encrypt_random_key / encrypt_chat_msg 字段（seq/msgid/publickey_ver 原样保留）。
        private_key_pem: 该条 publickey_ver 对应的企业 RSA 私钥 PEM。

    Returns:
        解密后的记录 dict（dict(item) 副本 + `plaintext` 字段）。

    Raises:
        ValueError: 任一解密步骤失败（不携带明文/密文内容）。
    """
    # 第一步：解密随机 AES 密钥
    random_key = decrypt_random_key(item["encrypt_random_key"], private_key_pem)
    # 第二步：解密消息体
    plaintext = decrypt_chat_msg(item["encrypt_chat_msg"], random_key)
    # 回填明文，保留原始字段便于追溯（seq/msgid/publickey_ver）
    record = dict(item)
    record["plaintext"] = plaintext
    return record
