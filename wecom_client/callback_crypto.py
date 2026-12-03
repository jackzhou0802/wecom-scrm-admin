# -*- coding: utf-8 -*-
"""企微回调加解密（W10 T4，w10_design.md §1.5 回调 URL 形态）。

实现企微官方回调协议（与公开库 WXBizMsgCrypt 同口径，自研轻量版）：

- **签名**：`sha1(sorted([token, timestamp, nonce, encrypt_msg]) 拼接)`，
  与回调 URL 上的 msg_signature 比对（Token 验签）；
- **解密**：EncodingAESKey（43 字符 base64，补 `=` 后解码为 32 字节 AES key）
  → AES-256-CBC（IV=AESKey[:16]）→ 去 PKCS7 填充 →
  `random(16B) + msg_len(4B 网络序) + msg + receive_id` 结构拆包；
  receive_id 与 corp_id 比对（防跨企业重放报文）；
- **加密**（对称实现）：供联调/测试构造合法报文与单测往返验证。

安全约束：token/aes_key 仅内存持有，异常消息不含任何密钥明文。
"""
import base64
import hashlib
import hmac  # noqa: F401  显式声明依赖 hashlib/hmac 双通道（签名用 hashlib.sha1）
import os
import struct
from typing import Optional

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# 企微回调协议常量
_AES_KEY_LENGTH = 32          # EncodingAESKey 解码后 32 字节（AES-256）
_RANDOM_PREFIX_LEN = 16       # 密文结构前 16 字节随机串
_MSG_LEN_BYTES = 4            # 网络序消息长度字段
_BLOCK_SIZE = 32              # PKCS7 填充块大小（企微口径 32，非 AES 标准 16）


class CallbackCryptoError(Exception):
    """验签/解密失败（消息不含密钥明文）。"""


def _pkcs7_pad(data: bytes) -> bytes:
    """PKCS7 填充（块大小 32，企微官方口径）。"""
    pad_len = _BLOCK_SIZE - (len(data) % _BLOCK_SIZE)
    return data + bytes([pad_len]) * pad_len


def _pkcs7_unpad(data: bytes) -> bytes:
    """PKCS7 去填充；填充非法直接报错（不静默容忍，防报文伪造）。"""
    if not data:
        raise CallbackCryptoError("解密结果为空")
    pad_len = data[-1]
    if pad_len < 1 or pad_len > _BLOCK_SIZE or data[-pad_len:] != bytes([pad_len]) * pad_len:
        raise CallbackCryptoError("PKCS7 填充非法")
    return data[:-pad_len]


class WeComCallbackCrypto:
    """企微回调加解密器（Token 验签 + AES-256-CBC 解密/加密）。

    - token：企微后台「接收消息」页配置的 Token（明文传入，仅内存持有）
    - encoding_aes_key：43 字符 EncodingAESKey（不含末尾 `=`）
    - corp_id：receive_id 比对值（URL 验证/数据回调均为 corp_id）
    """

    def __init__(self, token: str, encoding_aes_key: str, corp_id: str) -> None:
        if not token or not encoding_aes_key or not corp_id:
            raise CallbackCryptoError("回调凭据不完整（token/encoding_aes_key/corp_id 均必填）")
        if len(encoding_aes_key) != 43:
            raise CallbackCryptoError("EncodingAESKey 长度必须为 43 字符")
        self.token = token
        self.corp_id = corp_id
        try:
            self.aes_key = base64.b64decode(encoding_aes_key + "=")
        except Exception as exc:  # noqa: BLE001
            raise CallbackCryptoError("EncodingAESKey 非法（base64 解码失败）") from exc
        if len(self.aes_key) != _AES_KEY_LENGTH:
            raise CallbackCryptoError("EncodingAESKey 解码后必须为 32 字节")
        self._iv = self.aes_key[:16]

    # ------------------------------------------------------------------
    # 签名（Token 验签）
    # ------------------------------------------------------------------
    def signature(self, timestamp: str, nonce: str, encrypt: str) -> str:
        """企微官方签名口径：sha1(sorted([token, timestamp, nonce, encrypt]) 拼接)。"""
        raw = "".join(sorted([self.token, str(timestamp), str(nonce), str(encrypt)]))
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def verify(self, msg_signature: str, timestamp: str, nonce: str, encrypt: str) -> bool:
        """比对回调 URL 上的 msg_signature；使用 hmac.compare_digest 防时序侧信道。"""
        return hmac.compare_digest(self.signature(timestamp, nonce, encrypt), str(msg_signature))

    # ------------------------------------------------------------------
    # 解密 / 加密（AES-256-CBC）
    # ------------------------------------------------------------------
    def _aes_decrypt(self, data: bytes) -> bytes:
        cipher = Cipher(algorithms.AES(self.aes_key), modes.CBC(self._iv))
        decryptor = cipher.decryptor()
        return decryptor.update(data) + decryptor.finalize()

    def _aes_encrypt(self, data: bytes) -> bytes:
        cipher = Cipher(algorithms.AES(self.aes_key), modes.CBC(self._iv))
        encryptor = cipher.encryptor()
        return encryptor.update(data) + encryptor.finalize()

    def decrypt(self, encrypt_b64: str, *, verify_receive_id: bool = True) -> str:
        """解密回调密文（base64）→ 明文 xml/json 字符串。

        结构：random(16B) + msg_len(4B 网络序) + msg + receive_id；
        verify_receive_id=True 时校验 receive_id == corp_id（防跨企业重放）。
        """
        try:
            data = base64.b64decode(str(encrypt_b64))
        except Exception as exc:  # noqa: BLE001
            raise CallbackCryptoError("密文 base64 解码失败") from exc
        if len(data) < _RANDOM_PREFIX_LEN + _MSG_LEN_BYTES or len(data) % 16 != 0:
            raise CallbackCryptoError("密文长度非法")
        plain = _pkcs7_unpad(self._aes_decrypt(data))
        if len(plain) < _RANDOM_PREFIX_LEN + _MSG_LEN_BYTES:
            raise CallbackCryptoError("解密报文结构非法")
        content = plain[_RANDOM_PREFIX_LEN:]
        msg_len = struct.unpack(">I", content[:_MSG_LEN_BYTES])[0]
        if msg_len <= 0 or _MSG_LEN_BYTES + msg_len > len(content):
            raise CallbackCryptoError("解密报文长度字段非法")
        msg = content[_MSG_LEN_BYTES:_MSG_LEN_BYTES + msg_len]
        receive_id = content[_MSG_LEN_BYTES + msg_len:].decode("utf-8", errors="replace")
        if verify_receive_id and receive_id != self.corp_id:
            raise CallbackCryptoError("receive_id 与 corp_id 不一致（疑似跨企业报文）")
        return msg.decode("utf-8", errors="replace")

    def encrypt(self, plain_msg: str, receive_id: Optional[str] = None) -> str:
        """加密明文 → base64 密文（与解密对称；供联调/测试构造合法报文）。"""
        msg = plain_msg.encode("utf-8")
        rid = (receive_id or self.corp_id).encode("utf-8")
        payload = os.urandom(_RANDOM_PREFIX_LEN) + struct.pack(">I", len(msg)) + msg + rid
        return base64.b64encode(self._aes_encrypt(_pkcs7_pad(payload))).decode("ascii")
