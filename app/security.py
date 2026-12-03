# -*- coding: utf-8 -*-
"""密码哈希与会话凭证工具（W2 登录鉴权）。

规范来源：
- 任务要求 / 评估报告 R4：不透明 Token + 服务端会话（可即时吊销），
  token 为 256 位随机值，落库仅存 SHA-256 摘要（防拖库后伪造会话）
- 密码哈希：标准库 hashlib.pbkdf2_hmac（SHA-256，迭代 24 万，随机盐），
  不引入 passlib 等额外依赖
- 格式：`pbkdf2$<iterations>$<salt_hex>$<hash_hex>`

安全约束：密码与 token 明文绝不落日志；校验使用恒定时间比较（hmac.compare_digest）。
"""
import hashlib
import hmac
import os
import secrets
from typing import Optional

# PBKDF2 迭代次数（≥ 24 万，OWASP 2023 建议 SHA-256 60 万的下限与性能折中取 24 万起步）
PBKDF2_ITERATIONS = 240_000
PBKDF2_ALGO = "sha256"
_SALT_LEN = 16

# 会话 TTL：默认 8 小时，可用环境变量调整（测试加速）
SESSION_TTL_SECONDS = int(os.getenv("SCRM_SESSION_TTL_SECONDS", str(8 * 3600)))
# 滑动续期阈值：剩余不足半程时续到全 TTL
SESSION_RENEW_THRESHOLD = SESSION_TTL_SECONDS / 2

# 登录锁定：同一用户名连续失败 5 次锁 15 分钟（可用环境变量调整，测试加速）
LOGIN_MAX_FAILURES = int(os.getenv("SCRM_LOGIN_MAX_FAILURES", "5"))
LOGIN_LOCKOUT_SECONDS = int(os.getenv("SCRM_LOGIN_LOCKOUT_SECONDS", "900"))

# 密码策略
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 64


def validate_password_complexity(password: str) -> Optional[str]:
    """密码复杂度校验（V1.1 账号安全）：返回 None=通过，否则返回不合规原因文案。

    规则：长度已在调用方校验（PASSWORD_MIN/MAX_LENGTH）；字符类别 ≥ 2 类
    ——字母（含大小写）、数字、其他符号。纯数字/纯字母密码拒绝。
    """
    if not isinstance(password, str) or not password:
        return "密码不能为空"
    has_alpha = any(c.isalpha() for c in password)
    has_digit = any(c.isdigit() for c in password)
    has_other = any((not c.isalpha()) and (not c.isdigit()) for c in password)
    kinds = sum((has_alpha, has_digit, has_other))
    if kinds < 2:
        return "密码需至少包含字母、数字、符号中的两类（不接受纯数字或纯字母）"
    return None


# ---------------------------------------------------------------------------
# 密码哈希
# ---------------------------------------------------------------------------
def hash_password(password: str) -> str:
    """明文密码 -> PBKDF2 哈希串 `pbkdf2$iter$salt_hex$hash_hex`。"""
    if not isinstance(password, str) or not password:
        raise ValueError("密码不能为空")
    salt = os.urandom(_SALT_LEN)
    digest = hashlib.pbkdf2_hmac(PBKDF2_ALGO, password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: Optional[str]) -> bool:
    """校验明文密码与库内哈希串是否匹配（恒定时间比较，格式非法返回 False）。"""
    if not isinstance(password, str) or not password or not stored:
        return False
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    if iterations <= 0 or not salt or not expected:
        return False
    actual = hashlib.pbkdf2_hmac(PBKDF2_ALGO, password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


# ---------------------------------------------------------------------------
# 会话 token
# ---------------------------------------------------------------------------
def new_session_token() -> str:
    """生成不透明 token（256 位随机值 url-safe 编码）。"""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """token -> SHA-256 十六进制摘要（落库形态；明文仅存客户端会话）。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
