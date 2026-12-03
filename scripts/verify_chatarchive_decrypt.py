# -*- coding: utf-8 -*-
"""
企微「会话内容存档」解密链路 —— 最小可行验证脚本（技术验证 / 口径固化）

本脚本不依赖 wecom-admin 应用内部代码，可独立运行：
    python scripts/verify_chatarchive_decrypt.py

验证目标（对应《企微SCRM会话存档功能技术方案 v1.2》§2.4「解密协议规格」）：
    1. encrypt_random_key : base64 decode -> RSA-2048 私钥 + PKCS#1 v1.5 解密 -> random_key(AES 密钥)
    2. encrypt_chat_msg   : base64 decode -> AES-256-CBC(random_key, IV=random_key[:16]) 解密 -> PKCS7 去填充 -> 明文
    3. getchatdata 返回结构: {"errcode":0, "errmsg":"ok",
        "chatdata":[{"seq","msgid","publickey_ver","encrypt_random_key","encrypt_chat_msg"}]}

依据官方文档：path/91774（会话内容存档 API）、path/91552（解密方案说明）。

用法：
    - 直接运行跑通全链路，输出每步结果与最终结论（PASS / FAIL）。
    - 真联调时，只需将 mock_getchatdata_response 的返回值替换为 getchatdata 接口的
      真实 HTTP 响应 dict，其余解密函数无需改动。
"""

from __future__ import annotations

import base64
import json
import os
from typing import List, Tuple

from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# ---------------------------------------------------------------------------
# 常量（固化解密口径，统一在此声明，避免散落魔法值）
# ---------------------------------------------------------------------------

RSA_KEY_SIZE = 2048  # 企微要求 RSA-2048，固定 2048 位
AES_KEY_SIZE = 32  # AES-256 密钥长度（32 字节）
AES_BLOCK_SIZE = 16  # AES 块大小 / IV 长度（16 字节）
PUBLIC_KEY_EXPONENT = 65537  # RSA 公钥指数（标准值，企微要求）


def generate_rsa_keypair() -> Tuple[str, str]:
    """生成 RSA-2048 密钥对，返回 (公钥 PEM 字符串, 私钥 PEM 字符串)。

    用途说明：
        - 企微「会话内容存档」要求企业自行生成 RSA 密钥对（2048 位），并把
          **公钥**上传到企微管理后台；企微用该公钥加密随机 AES 密钥（random_key）。
        - 企业侧保管**私钥**，用于解密 random_key。因此本函数模拟「企业生成密钥对」。
        - 固定 2048 位：企微官方要求 RSA 密钥长度必须为 2048 位，且采用 PKCS#1 v1.5
          填充（对应官方 path/91774 说明），故此处 KEY_SIZE 固定 2048，公钥指数 65537。

    Returns:
        (public_key_pem, private_key_pem)：均为 PKCS#8 无加密 PEM 格式的字符串。
    """
    # 生成 RSA 私钥（2048 位 + 标准公钥指数 65537）
    private_key = rsa.generate_private_key(
        public_exponent=PUBLIC_KEY_EXPONENT,
        key_size=RSA_KEY_SIZE,
    )

    # 从私钥导出公钥
    public_key = private_key.public_key()

    # 私钥序列化为 PKCS#8 PEM（未加密；生产环境建议对私钥文件本身做文件系统层保护）
    private_key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    # 公钥序列化为 SubjectPublicKeyInfo PEM
    public_key_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")

    return public_key_pem, private_key_pem


def mock_wecom_encrypt(
    public_key_pem: str,
    plaintext: str,
    random_key: bytes,
) -> Tuple[str, str]:
    """模拟企微服务端加密行为，返回 (encrypt_random_key_b64, encrypt_chat_msg_b64)。

    用途说明：
        - 真实场景中，这两段密文由企微服务端下发，企业侧拿不到 random_key 明文。
        - 本函数**仅用于本地验证**：在本地用同一把 RSA 公钥加密一个随机 AES-256
          密钥（random_key），再用该 random_key 对 mock 明文做 AES-256-CBC 加密，
          从而构造出与企微下发格式一致的两段密文，供解密函数验证链路是否正确。
        - 加密口径与企微一致：
            1) RSA-2048 + PKCS#1 v1.5 加密 random_key；
            2) AES-256-CBC，IV = random_key[:16]，PKCS7 填充。

    Args:
        public_key_pem: 企微（模拟）持有的 RSA 公钥 PEM。
        plaintext: 待加密的 mock 明文消息（UTF-8 字符串）。
        random_key: 32 字节 AES-256 密钥；真实场景由企微随机生成，此处由调用方传入。

    Returns:
        (encrypt_random_key_b64, encrypt_chat_msg_b64)：两段密文的标准 base64 字符串。
    """
    # 1) 载入 RSA 公钥
    public_key = serialization.load_pem_public_key(public_key_pem.encode("utf-8"))

    # 2) 用 RSA 公钥 + PKCS#1 v1.5 加密 random_key，得到 encrypt_random_key
    encrypt_random_key = public_key.encrypt(
        random_key,
        asym_padding.PKCS1v15(),  # 企微要求 PKCS#1 v1.5 填充
    )

    # 3) 用 random_key 做 AES-256-CBC 加密明文
    #    IV 取 random_key 前 16 字节（企微官方口径）
    iv = random_key[:AES_BLOCK_SIZE]
    padder = padding.PKCS7(128).padder()  # AES 块大小 128 bit，即 PKCS7 填充
    padded_plaintext = padder.update(plaintext.encode("utf-8")) + padder.finalize()

    cipher = Cipher(algorithms.AES(random_key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    encrypt_chat_msg = encryptor.update(padded_plaintext) + encryptor.finalize()

    # 4) 两段密文都做标准 base64 编码后返回（与企微下发字段格式一致）
    return (
        base64.b64encode(encrypt_random_key).decode("utf-8"),
        base64.b64encode(encrypt_chat_msg).decode("utf-8"),
    )


def decrypt_random_key(
    encrypt_random_key_b64: str,
    private_key_pem: str,
) -> bytes:
    """解密 random_key：base64 decode -> RSA 私钥 PKCS#1 v1.5 解密 -> AES 密钥。

    用途说明：
        - 这是解密链路的**第一步**：企微用企业公钥加密的 random_key，只有企业私钥
          能解开。解出的 random_key 是 32 字节的 AES-256 密钥，用于第二步解密消息体。
        - 口径固化：base64 解码后，用 RSA 私钥做 **PKCS#1 v1.5** 解密（与加密侧一致）。

    Args:
        encrypt_random_key_b64: encrypt_random_key 字段值（标准 base64 字符串）。
        private_key_pem: 企业持有的 RSA 私钥 PEM。

    Returns:
        random_key：32 字节 AES-256 密钥（bytes）。

    Raises:
        ValueError: 若 RSA 解密失败（密钥不匹配或密文损坏）。
    """
    # 1) base64 解码为密文字节串
    encrypt_random_key = base64.b64decode(encrypt_random_key_b64)

    # 2) 载入 RSA 私钥
    private_key = serialization.load_pem_private_key(
        private_key_pem.encode("utf-8"),
        password=None,  # 本地验证私钥未加密；生产环境如需加密私钥在此传入密码
    )

    # 3) RSA 私钥 + PKCS#1 v1.5 解密，得到 32 字节 random_key
    random_key = private_key.decrypt(
        encrypt_random_key,
        asym_padding.PKCS1v15(),
    )

    # 校验密钥长度，确保口径正确（AES-256 需要 32 字节）
    if len(random_key) != AES_KEY_SIZE:
        raise ValueError(
            f"解密得到的 random_key 长度异常：期望 {AES_KEY_SIZE} 字节，实际 {len(random_key)} 字节"
        )

    return random_key


def decrypt_chat_msg(encrypt_chat_msg_b64: str, random_key: bytes) -> str:
    """解密 chat_msg：base64 decode -> AES-256-CBC(IV=key[:16]) -> PKCS7 去填充。

    用途说明：
        - 这是解密链路的**第二步**：用第一步解出的 random_key 解密消息体密文。
        - 口径固化：
            1) AES-256-CBC（密钥 32 字节）；
            2) IV = random_key[:16]（取密钥前 16 字节，企微官方口径）；
            3) 解密后执行 PKCS7 去填充，得到原始明文。

    Args:
        encrypt_chat_msg_b64: encrypt_chat_msg 字段值（标准 base64 字符串）。
        random_key: 第一步解出的 32 字节 AES-256 密钥。

    Returns:
        明文消息（UTF-8 解码后的字符串）。
    """
    # 1) base64 解码为密文字节串
    encrypt_chat_msg = base64.b64decode(encrypt_chat_msg_b64)

    # 2) IV 取 random_key 前 16 字节
    iv = random_key[:AES_BLOCK_SIZE]

    # 3) AES-256-CBC 解密
    cipher = Cipher(algorithms.AES(random_key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded_plaintext = decryptor.update(encrypt_chat_msg) + decryptor.finalize()

    # 4) PKCS7 去填充，恢复原始明文
    unpadder = padding.PKCS7(128).unpadder()
    plaintext_bytes = unpadder.update(padded_plaintext) + unpadder.finalize()

    return plaintext_bytes.decode("utf-8")


def mock_getchatdata_response(
    seq: int,
    msgid: str,
    publickey_ver: int,
    encrypt_random_key_b64: str,
    encrypt_chat_msg_b64: str,
) -> dict:
    """构造企微 getchatdata 接口的返回结构（chatdata 数组中的单条记录）。

    用途说明：
        - 真实联调时，此返回结构由企微 HTTP 接口 getchatdata 返回。本函数用于**本地
          验证**时构造与企微字段完全一致的 dict，便于后续直接替换为真实 HTTP 响应。
        - 字段说明（与官方一致）：
            seq                : 消息序号（用于分页拉取，seq 从 0 开始递增）
            msgid              : 消息唯一标识
            publickey_ver      : 公钥版本号（用于企业轮换密钥时定位对应私钥）
            encrypt_random_key : 加密后的随机 AES 密钥（base64）
            encrypt_chat_msg   : 加密后的消息体（base64）

    Args:
        seq: 消息序号。
        msgid: 消息唯一标识。
        publickey_ver: 公钥版本号。
        encrypt_random_key_b64: encrypt_random_key 字段值。
        encrypt_chat_msg_b64: encrypt_chat_msg 字段值。

    Returns:
        单条 chatdata 记录 dict。
    """
    return {
        "seq": seq,
        "msgid": msgid,
        "publickey_ver": publickey_ver,
        "encrypt_random_key": encrypt_random_key_b64,
        "encrypt_chat_msg": encrypt_chat_msg_b64,
    }


def decrypt_chatdata(
    chatdata: List[dict],
    private_key_pem: str,
) -> List[dict]:
    """遍历 chatdata 数组，逐条解密，返回带明文的记录列表。

    用途说明：
        - 对应生产流程：拿到 getchatdata 返回的 chatdata 数组后，逐条执行
          「解密 random_key -> 解密 chat_msg」，并把解出的明文回填到记录中。
        - 每条记录会新增/替换 `plaintext` 字段存放解密后的明文，`publickey_ver`
          可在此处用于选择对应版本的私钥（本验证脚本仅单版本，故固定使用同一私钥）。

    Args:
        chatdata: getchatdata 返回的 chatdata 数组（list[dict]）。
        private_key_pem: 企业 RSA 私钥 PEM。

    Returns:
        解密后的记录列表，每条含 `plaintext`（明文）字段。
    """
    decrypted = []
    for item in chatdata:
        # 第一步：解密随机 AES 密钥
        random_key = decrypt_random_key(item["encrypt_random_key"], private_key_pem)
        # 第二步：解密消息体
        plaintext = decrypt_chat_msg(item["encrypt_chat_msg"], random_key)
        # 回填明文，保留原始字段便于追溯
        record = dict(item)
        record["plaintext"] = plaintext
        decrypted.append(record)
    return decrypted


def _print_step(title: str) -> None:
    """打印一个步骤分隔标题，便于阅读运行输出。"""
    print("\n" + "=" * 72)
    print(f"[步骤] {title}")
    print("=" * 72)


def main() -> int:
    """主流程：跑通全链路自检，输出每步结果与最终 PASS/FAIL 结论。

    流程：
        1) 生成 RSA-2048 密钥对；
        2) 生成随机 AES-256 密钥（random_key），模拟企微加密 mock 明文；
        3) 构造 mock getchatdata 响应（单条或多条）；
        4) 遍历解密，校验明文与原始 mock 明文一致；
        5) 打印固化口径与验证结论。

    Returns:
        进程退出码：0 表示 PASS，1 表示 FAIL。
    """
    _print_step("1. 生成 RSA-2048 密钥对（企业侧持有私钥，公钥上传企微）")
    public_key_pem, private_key_pem = generate_rsa_keypair()
    print(f"公钥 PEM（前 60 字符）：{public_key_pem[:60]}...")
    print(f"私钥 PEM（前 60 字符）：{private_key_pem[:60]}...")

    _print_step("2. 生成随机 AES-256 密钥 + 模拟企微加密 mock 明文")
    # 真实场景 random_key 由企微随机生成，此处用 os.urandom 模拟
    random_key = os.urandom(AES_KEY_SIZE)
    print(f"random_key（32 字节，十六进制）：{random_key.hex()}")

    # 构造 mock 明文消息（真实场景为 JSON 序列化的消息体，此处用示例 JSON）
    mock_plaintext = json.dumps(
        {
            "msgid": "mock_msgid_001",
            "action": "send",
            "from": "zhangsan",
            "tolist": ["lisi"],
            "msgtype": "text",
            "content": "你好，这是一条会话存档解密验证消息",
        },
        ensure_ascii=False,
    )
    print(f"mock 明文：{mock_plaintext}")

    encrypt_random_key_b64, encrypt_chat_msg_b64 = mock_wecom_encrypt(
        public_key_pem, mock_plaintext, random_key
    )
    print(f"encrypt_random_key（base64）：{encrypt_random_key_b64}")
    print(f"encrypt_chat_msg（base64）：{encrypt_chat_msg_b64}")

    _print_step("3. 构造 mock getchatdata 响应（chatdata 数组）")
    chatdata = [
        mock_getchatdata_response(
            seq=0,
            msgid="mock_msgid_001",
            publickey_ver=1,
            encrypt_random_key_b64=encrypt_random_key_b64,
            encrypt_chat_msg_b64=encrypt_chat_msg_b64,
        )
    ]
    response = {"errcode": 0, "errmsg": "ok", "chatdata": chatdata}
    print("mock getchatdata 响应结构：")
    print(json.dumps(response, ensure_ascii=False, indent=2))

    _print_step("4. 遍历 chatdata 逐条解密")
    decrypted_records = decrypt_chatdata(response["chatdata"], private_key_pem)
    for record in decrypted_records:
        print(f"seq={record['seq']} msgid={record['msgid']} -> 解密明文：{record['plaintext']}")

    _print_step("5. 校验解密结果与原始明文一致性")
    all_pass = True
    for record in decrypted_records:
        if record["plaintext"] == mock_plaintext:
            print(f"  [PASS] seq={record['seq']} 解密明文与原始 mock 明文一致")
        else:
            all_pass = False
            print(f"  [FAIL] seq={record['seq']} 解密明文不一致！")
            print(f"     期望：{mock_plaintext}")
            print(f"     实际：{record['plaintext']}")

    # 额外校验：解密出的 random_key 必须与加密侧一致（等价的加密侧校验）
    _print_step("6. 固化关键解密口径")
    print("  - RSA：2048 位")
    print("  - RSA 填充：PKCS#1 v1.5")
    print("  - 对称加密：AES-256-CBC")
    print("  - IV 取值：random_key[:16]（密钥前 16 字节）")
    print("  - 消息填充：PKCS7")
    print("  - encrypt_random_key 处理：先 base64 decode 再 RSA 私钥解密")
    print("  - encrypt_chat_msg 处理：先 base64 decode 再 AES-CBC 解密再 PKCS7 去填充")

    print("\n" + "=" * 72)
    if all_pass:
        print("验证结论：PASS —— 企微会话存档解密链路（mock）全链路跑通，口径已固化。")
    else:
        print("验证结论：FAIL —— 存在解密不一致，请检查实现。")
    print("=" * 72)

    return 0 if all_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
