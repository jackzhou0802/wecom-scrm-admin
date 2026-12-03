# -*- coding: utf-8 -*-
"""QA 验证脚本：企微接入配置模块（阶段一垂直切片）。

运行方式（在 wecom-admin 目录下）::

    python tests/test_wecom_config.py

脚本自包含、可重复运行：
- 自动生成全新的测试数据库（data/qa_scrm_test.db），不污染工程师自测库 data/scrm.db
- 自动选取空闲端口并以子进程启动服务（SCRM_KEK 取 ../.kek_test）
- 依赖外网企微 API 的用例标注 EXTERNAL，无外网时自动跳过（不视为失败）
- 运行结束自动清理子进程与测试数据库，报告写入 stdout 及 tests/qa_report.txt

用例分类：
  [ENV]    启动与环境（KEK 校验/健康检查）
  [FUNC]   功能回归（保存/脱敏读取/部分更新/轮换/审计分页/边界）
  [SEC]    安全（密文落库/响应与日志无明文/信封加密单元/篡改检测）
  [FE]     前端页面 HTTP 层检查
  [UNIT]   纯本地单元（crypto / fetch_token 网络错误分类），不依赖服务
"""
import base64
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))  # 便于单元级导入 app.* / wecom_client.*（须在 tests.* 导入前）

import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

import httpx  # noqa: E402

# ---------------------------------------------------------------------------
# 测试常量
# ---------------------------------------------------------------------------
KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_scrm_test.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_report.txt"

# 测试用明文 secret（均为假值，仅用于加密/脱敏/泄漏检查）
SECRET_CONTACT = "QAfakeContactSecret_Zx9Km4Lp7Qw3Er8T"
SECRET_APP = "QAfakeAppSecret_Nn6Bv2Cx1Zm5"
SECRET_CONTACT2 = "QAfakeContactSecret2_Jy8Hn3Gd6Fq2W"
SECRET_APP2 = "QAfakeAppSecret2_Mk4Jv7Bx1Cd5"
# [SEC] 全程泄漏检查目标：所有出现过的明文 secret
ALL_PLAINTEXTS = [SECRET_CONTACT, SECRET_APP, SECRET_CONTACT2, SECRET_APP2]

CORP_ID = "wwQACorpId0000000001"
CORP_ID_SQLI = "ww'\"OR 1=1--\");drop"
AGENT_ID = "1000002"

BASE = "/api/v1/wecom/config"
AUTH_BASE = "/api/v1/auth"
# W2 鉴权适配：测试服务固定 admin 密码，请求自动携带 Bearer token
ADMIN_PASSWORD = "QaCfgAdminPass_W2"

results = []          # [(status, name, msg)]  status: PASS/FAIL/SKIP
resp_bodies = []      # 所有 API 响应文本，用于明文泄漏总检
_tokens = {}          # base -> token（按服务实例缓存）


def _ensure_token(base: str) -> str:
    """懒登录取 token（每台测试服务首次 API 调用时登录一次）。"""
    if base not in _tokens:
        r = httpx.post(
            f"{base}{AUTH_BASE}/login",
            json={"username": "admin", "password": ADMIN_PASSWORD},
            timeout=30,
        )
        resp_bodies.append(r.text)
        assert r.status_code == 200, f"测试登录失败: {r.status_code} {r.text[:120]}"
        _tokens[base] = r.json()["token"]
    return _tokens[base]


def record(status: str, name: str, msg: str = "") -> None:
    results.append((status, name, msg))
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}.get(status, "?")
    print(f"  [{mark}] {name}" + (f" —— {msg}" if msg else ""))


class Case:
    """用例注册器。external=True 的用例在外网不可达时自动跳过。"""

    registry = []

    def __init__(self, name: str, fn, external: bool = False, group: str = ""):
        self.name, self.fn, self.external, self.group = name, fn, external, group
        Case.registry.append(self)


# ---------------------------------------------------------------------------
# 服务进程管理
# ---------------------------------------------------------------------------
class Server:
    def __init__(self, env_extra: dict, log_name: str, port: int | None = None):
        self.port = port or _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        env = os.environ.copy()
        env.update(env_extra)
        env["HOST"] = "127.0.0.1"
        env["PORT"] = str(self.port)
        env["PYTHONUNBUFFERED"] = "1"
        self.log_path = LOG_DIR / log_name
        self.log_file = open(self.log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
            stdout=self.log_file, stderr=subprocess.STDOUT,
        )

    def wait_ready(self, timeout: float = 20.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                r = httpx.get(f"{self.url}/healthz", timeout=2)
                if r.status_code == 200:
                    return True
            except httpx.HTTPError:
                time.sleep(0.3)
        return False

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log_file.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _load_kek_b64() -> str:
    return KEK_FILE.read_text(encoding="utf-8").strip()


def _external_ok() -> bool:
    """探测外网企微 API 是否可达（只做 DNS/TCP 级探测）。"""
    try:
        with socket.create_connection(("qyapi.weixin.qq.com", 443), timeout=5):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# HTTP 工具（带响应泄漏记录）
# ---------------------------------------------------------------------------
def call(method: str, path: str, server: Server, **kw):
    headers = kw.pop("headers", {})
    # W2 鉴权适配：业务 API 自动携带 Bearer token
    if path.startswith("/api/") and not path.startswith(f"{AUTH_BASE}/login"):
        headers.setdefault("Authorization", f"Bearer {_ensure_token(server.url)}")
    r = httpx.request(method, f"{server.url}{path}", timeout=kw.pop("timeout", 30),
                      headers=headers, **kw)
    resp_bodies.append(r.text)
    return r


# ===========================================================================
# UNIT：信封加密单元（纯本地，不起服务）
# ===========================================================================
def unit_crypto():
    from app.crypto import CryptoConfigError, DecryptError, EnvelopeCipher, safe_decrypt, _load_kek

    kek = base64.b64decode(_load_kek_b64())
    cipher = EnvelopeCipher(kek=kek)

    # 1. 加解密往返
    enc = cipher.encrypt(SECRET_CONTACT)
    assert cipher.decrypt(enc) == SECRET_CONTACT, "加密往返不一致"

    # 2. 同一明文两次加密 → 密文不同（随机 DEK/nonce，不复用）
    enc2 = cipher.encrypt(SECRET_CONTACT)
    assert enc != enc2, "两次加密密文相同，DEK/nonce 可能被复用"

    # 3. 密文元组结构完整（v/key_version/ciphertext/enc_dek/nonce/dek_nonce）
    payload = json.loads(enc)
    need = {"v", "key_version", "ciphertext", "enc_dek", "nonce", "dek_nonce"}
    assert need <= set(payload), f"密文元组缺少字段: {need - set(payload)}"

    # 4. 篡改检测（GCM 认证）
    bad = json.loads(enc)
    bad["ciphertext"] = base64.b64encode(
        base64.b64decode(bad["ciphertext"])[:-1] + bytes([base64.b64decode(bad["ciphertext"])[-1] ^ 1])
    ).decode()
    try:
        safe_decrypt(cipher, json.dumps(bad))
        raise AssertionError("密文被篡改后解密未报错")
    except DecryptError:
        pass

    # 5. 错误 KEK 解密 → DecryptError（不泄露密文内容）
    wrong = EnvelopeCipher(kek=os.urandom(32))
    try:
        wrong.decrypt(enc)
        raise AssertionError("错误 KEK 解密未报错")
    except Exception as exc:
        assert SECRET_CONTACT not in str(exc), "异常消息泄露明文"
        assert "ciphertext" not in str(exc), "异常消息泄露密文"

    # 6. key_version_of 巡检接口
    assert EnvelopeCipher.key_version_of(enc) == "v1"
    assert EnvelopeCipher.key_version_of(None) is None

    # 7. KEK 校验：缺失 / 非法 base64 / 长度错误
    for env_val, expect in [("", "未设置"), ("!!!not-base64!!!", "base64"),
                            (base64.b64encode(os.urandom(16)).decode(), "32 字节")]:
        os.environ["SCRM_KEK"] = env_val
        try:
            _load_kek()
            raise AssertionError(f"KEK='{env_val[:12]}...' 未被拒绝")
        except CryptoConfigError as exc:
            assert expect in str(exc), f"错误提示不符合预期: {exc}"
    del os.environ["SCRM_KEK"]

    # 8. mask_secret 脱敏规则
    from app import schemas
    assert schemas.mask_secret(None) is None
    assert schemas.mask_secret("") is None
    assert schemas.mask_secret("abc") == "****"
    assert schemas.mask_secret("abcdef") == "****cdef"

    # 9. 工程师已落库密文与 .kek_test KEK 兼容（不打印明文，仅验证可解）
    prod_db = PROJECT_DIR / "data" / "scrm.db"
    if prod_db.exists():
        from tests._qa_db_hook import qa_query
        prod_url = f"sqlite:///{prod_db.as_posix()}"
        rows = qa_query(
            "SELECT contact_secret_enc, app_secret_enc FROM wecom_access_config",
            db_url=prod_url,
        )
        assert rows, "工程师自测库无配置记录"
        for ct, ap in rows:
            assert cipher.decrypt(ct), "已有密文无法用 .kek_test KEK 解密"
            if ap:
                assert cipher.decrypt(ap)


# ===========================================================================
# UNIT：fetch_token 网络错误分类（不依赖外网）
# ===========================================================================
def unit_fetch_token_network():
    import asyncio
    import wecom_client.token as tok

    async def run():
        # 1. 不可达域名 → network_error（DNS 失败）
        orig = tok.WECOM_API_BASE
        tok.WECOM_API_BASE = "https://qa-unreachable.invalid"
        try:
            r = await tok.fetch_token(CORP_ID, SECRET_CONTACT)
        finally:
            tok.WECOM_API_BASE = orig
        return r

    r = asyncio.run(run())
    assert not r.success and r.error_type == "network_error", f"网络异常分类错误: {r.error_type}"
    assert r.errcode is None and r.errmsg, "网络异常应返回 errcode=None 与友好提示"
    assert SECRET_CONTACT not in r.errmsg, "错误信息泄露 secret"

    # 2. errcode 分类字典
    assert tok.classify_error(0) == "success"
    assert tok.classify_error(40013) == "auth_error"
    assert tok.classify_error(40014) == "token_expired"
    assert tok.classify_error(45009) == "rate_limit"
    assert tok.classify_error(99999) == "unknown"


# ===========================================================================
# 端到端场景（fresh DB + 独立服务进程）
# ===========================================================================
def run_e2e(server: Server, has_external: bool):
    # ---------------- FUNC-1: 空库 GET / ----------------
    r = call("GET", f"{BASE}/", server)
    assert r.status_code == 200, f"空库 GET / 状态码 {r.status_code}"
    data = r.json()
    assert data["config"] is None and data["recent_rotations"] == [], "空库应返回 config=null"

    # ---------------- FUNC-2: 缺 corp_id 保存 → 422（S2 复现场景：不得回显明文）----------------
    r = call("POST", f"{BASE}/", server, json={"contact_secret": SECRET_CONTACT})
    assert r.status_code == 422, f"缺 corp_id 应 422，实际 {r.status_code}"
    assert SECRET_CONTACT not in r.text, "422 响应回显明文 secret（S2 复现）"
    assert "input" not in r.text and '"ctx"' not in r.text, "422 响应含 input/ctx 键（S2 修复未生效）"
    err = r.json()["detail"][0]
    assert err.get("type") == "missing" and ["body", "corp_id"] == err.get("loc") and "msg" in err, \
        f"422 应保留 type/loc/msg: {err}"

    # ---------------- FUNC-3: 首次保存缺 contact_secret → 400 ----------------
    r = call("POST", f"{BASE}/", server, json={"corp_id": CORP_ID})
    assert r.status_code == 400 and "首次" in r.json()["detail"], f"首次缺 secret 应 400: {r.text}"

    # ---------------- FUNC-4: 无配置时 test-connection 空请求 → 400 ----------------
    r = call("POST", f"{BASE}/test-connection", server, json={})
    assert r.status_code == 400 and "CorpID" in r.json()["detail"], f"无配置测试应 400: {r.text}"

    # ---------------- FUNC-5: 无 active 配置时 rotate → 400 不崩溃 ----------------
    r = call("POST", f"{BASE}/rotate", server,
             json={"secret_type": "contact", "new_secret": SECRET_CONTACT2})
    assert r.status_code == 400 and "无启用" in r.json()["detail"], f"无配置轮换应 400: {r.text}"

    # ---------------- FUNC-6: 保存完整配置 + 脱敏读取 ----------------
    r = call("POST", f"{BASE}/", server, json={
        "corp_id": CORP_ID, "contact_secret": SECRET_CONTACT,
        "app_secret": SECRET_APP, "agent_id": AGENT_ID,
        "config_name": "QA环境", "remark": "QA 全字段保存",
    })
    assert r.status_code == 200, f"保存失败: {r.text}"
    saved = r.json()
    assert saved["corp_id"] == CORP_ID, "corp_id 应明文返回"
    assert saved["agent_id"] == AGENT_ID, "agent_id 应明文返回"
    assert saved["contact_secret_masked"] == f"****{SECRET_CONTACT[-4:]}", \
        f"contact 脱敏错误: {saved['contact_secret_masked']}"
    assert saved["app_secret_masked"] == f"****{SECRET_APP[-4:]}", \
        f"app 脱敏错误: {saved['app_secret_masked']}"
    assert SECRET_CONTACT not in r.text and SECRET_APP not in r.text, "保存响应泄露明文"
    config_id_1 = saved["id"]

    # GET / 复核
    r = call("GET", f"{BASE}/", server)
    cfg = r.json()["config"]
    assert cfg["corp_id"] == CORP_ID and cfg["agent_id"] == AGENT_ID
    assert cfg["contact_secret_masked"] == f"****{SECRET_CONTACT[-4:]}"
    assert SECRET_CONTACT not in r.text and SECRET_APP not in r.text, "GET / 响应泄露明文"

    # ---------------- FUNC-7: 部分更新（secret/agent_id 留空保留旧值，新语义）----------------
    r = call("POST", f"{BASE}/", server, json={
        "corp_id": CORP_ID, "contact_secret": None, "app_secret": None,
        "agent_id": None, "remark": "部分更新：secret/agent_id 留空",
    })
    assert r.status_code == 200, f"部分更新失败: {r.text}"
    upd = r.json()
    assert upd["id"] == config_id_1, "部分更新应是原记录"
    assert upd["contact_secret_masked"] == f"****{SECRET_CONTACT[-4:]}", \
        "contact secret 留空后应保留旧值（脱敏尾4位不变）"
    assert upd["app_secret_masked"] == f"****{SECRET_APP[-4:]}", \
        "app secret 留空后应保留旧值（脱敏尾4位不变）"
    assert upd["agent_id"] == AGENT_ID, \
        f"agent_id 留空后应保留旧值（新语义），实际: {upd['agent_id']}"
    assert upd["remark"] == "部分更新：secret/agent_id 留空"

    # ---------------- FUNC-8: SQL 注入面输入（ORM 参数化应天然防住）----------------
    r = call("POST", f"{BASE}/", server, json={
        "corp_id": CORP_ID_SQLI, "contact_secret": None, "app_secret": None,
        "agent_id": "' OR '1'='1", "remark": None,
    })
    assert r.status_code == 200, f"含引号输入保存失败: {r.text}"
    r = call("GET", f"{BASE}/", server)
    cfg = r.json()["config"]
    assert cfg["corp_id"] == CORP_ID_SQLI, f"含引号 corp_id 原样存取失败: {cfg['corp_id']}"
    assert cfg["contact_secret_masked"] == f"****{SECRET_CONTACT[-4:]}", "注入输入破坏了 secret 保留"

    # 还原 corp_id 供后续用例
    r = call("POST", f"{BASE}/", server, json={
        "corp_id": CORP_ID, "contact_secret": None, "app_secret": None,
        "agent_id": AGENT_ID, "remark": None,
    })
    assert r.status_code == 200

    # ---------------- FUNC-9 [EXTERNAL]: 真实调企微 gettoken（假 secret）----------------
    if has_external:
        r = call("POST", f"{BASE}/test-connection", server, timeout=40, json={
            "corp_id": CORP_ID, "contact_secret": SECRET_CONTACT,
            "app_secret": SECRET_APP,
        })
        assert r.status_code == 200, f"test-connection 失败: {r.text}"
        tc = r.json()
        assert tc["corp_id"] == CORP_ID
        assert len(tc["items"]) == 2, "配置了双 secret 应测两项"
        item = tc["items"][0]
        assert item["secret_type"] == "contact" and not item["success"]
        assert item["errcode"] in (40013, 40001, 40056), f"假凭证 errcode 异常: {item['errcode']}"
        assert item["error_type"] == "auth_error", f"错误分类异常: {item['error_type']}"
        assert item["elapsed_ms"] > 0 and tc["total_elapsed_ms"] >= item["elapsed_ms"]
        assert SECRET_CONTACT not in r.text and SECRET_APP not in r.text, "连通测试响应泄露明文"
        # 回退已存配置：空请求体 → 用库内密文解密后测试
        r = call("POST", f"{BASE}/test-connection", server, timeout=40, json={})
        assert r.status_code == 200, f"回退已存配置测试失败: {r.text}"
        assert r.json()["corp_id"] == CORP_ID, "空请求应回退到已存 corp_id"
    else:
        record("SKIP", "FUNC-9 真实调企微 gettoken（假 secret→auth_error）", "外网不可达")

    # ---------------- FUNC-10: 未配置 app secret 的回退测试项应 skipped ----------------
    # （当前库已配置双 secret，改为只传 contact_secret 测单项+跳过提示路径已由
    #   FUNC-9 覆盖双项；此处直接传仅 contact 明文，app 留空且库内有 → 仍会测两项，
    #   故通过 rotate 后场景覆盖，见 FUNC-12 之后补充断言）
    # ---------------- FUNC-11: 密钥轮换 contact ----------------
    r = call("POST", f"{BASE}/rotate", server, timeout=40, json={
        "secret_type": "contact", "new_secret": SECRET_CONTACT2, "remark": "QA 轮换 contact",
    })
    assert r.status_code == 200, f"轮换失败: {r.text}"
    rot = r.json()
    assert rot["old_config_id"] == config_id_1, "old_config_id 应为轮换前配置 id"
    new_cfg = rot["config"]
    config_id_2 = new_cfg["id"]
    assert config_id_2 != config_id_1, "轮换应生成新记录"
    assert new_cfg["status"] == 1, "新记录应启用"
    assert new_cfg["contact_secret_masked"] == f"****{SECRET_CONTACT2[-4:]}", \
        "轮换后新 contact secret 未生效"
    assert new_cfg["app_secret_masked"] == f"****{SECRET_APP[-4:]}", \
        "轮换 contact 不应影响 app secret"
    assert SECRET_CONTACT2 not in r.text, "轮换响应泄露明文"

    # GET / 最近轮换记录
    r = call("GET", f"{BASE}/", server)
    cfg = r.json()["config"]
    assert cfg["id"] == config_id_2 and cfg["contact_secret_masked"] == f"****{SECRET_CONTACT2[-4:]}"
    rots = r.json()["recent_rotations"]
    assert rots and rots[0]["action"] == "rotate" and rots[0]["result"] == "success"

    # ---------------- FUNC-12: 轮换 app secret ----------------
    r = call("POST", f"{BASE}/rotate", server, timeout=40, json={
        "secret_type": "app", "new_secret": SECRET_APP2,
    })
    assert r.status_code == 200, f"轮换 app 失败: {r.text}"
    rot2 = r.json()
    config_id_3 = rot2["config"]["id"]
    assert rot2["config"]["app_secret_masked"] == f"****{SECRET_APP2[-4:]}"
    assert rot2["config"]["contact_secret_masked"] == f"****{SECRET_CONTACT2[-4:]}", \
        "轮换 app 不应影响 contact secret"

    # ---------------- FUNC-13: rotate 参数校验（含 S2 同路径抽查）----------------
    r = call("POST", f"{BASE}/rotate", server, json={"secret_type": "bad_type", "new_secret": "x"})
    assert r.status_code == 422, f"非法 secret_type 应 422: {r.status_code}"
    assert "input" not in r.text and '"ctx"' not in r.text, "rotate 422 回显 input/ctx（S2）"
    r = call("POST", f"{BASE}/rotate", server, json={"secret_type": "contact"})
    assert r.status_code == 422, f"缺 new_secret 应 422: {r.status_code}"
    # S2 同路径抽查：超长 new_secret（内嵌被跟踪的明文）→ 422 不得回显
    overlong = "R" * 250 + SECRET_CONTACT2  # 289 字符 > 255
    r = call("POST", f"{BASE}/rotate", server, json={"secret_type": "contact", "new_secret": overlong})
    assert r.status_code == 422, f"超长 new_secret 应 422: {r.status_code}"
    assert SECRET_CONTACT2 not in r.text and "R" * 100 not in r.text, \
        "rotate 超长 new_secret 的 422 响应回显明文（S2 同路径未修复）"
    assert "input" not in r.text and '"ctx"' not in r.text, "rotate 422 回显 input/ctx（S2）"
    # S2 同路径抽查：test-connection 字段类型错误 → 422 不得回显
    r = call("POST", f"{BASE}/test-connection", server, json={"corp_id": 12345, "contact_secret": True})
    assert r.status_code == 422, f"类型错误应 422: {r.status_code}"
    assert "12345" not in r.text and '"input"' not in r.text, "类型错误 422 回显请求值（S2 同路径未修复）"

    # ---------------- FUNC-14: history 审计分页与过滤 ----------------
    r = call("GET", f"{BASE}/history?page=1&page_size=100", server)
    assert r.status_code == 200
    hist = r.json()
    # 至少: 3×save + 1×test(EXTERNAL时) + 2×rotate + 2×disable
    assert hist["total"] >= 7, f"审计记录数异常: {hist['total']}"
    actions = {it["action"] for it in hist["items"]}
    assert {"save", "rotate", "disable"} <= actions, f"审计动作缺失: {actions}"
    for it in hist["items"]:
        assert it["operator"] == "admin" and it["result"] in ("success", "failed")
        for p in ALL_PLAINTEXTS:
            assert p not in json.dumps(it, ensure_ascii=False), "审计记录含明文 secret"

    # 分页
    r = call("GET", f"{BASE}/history?page=1&page_size=3", server)
    assert len(r.json()["items"]) == 3 and r.json()["page_size"] == 3
    page1_ids = [it["id"] for it in r.json()["items"]]
    r = call("GET", f"{BASE}/history?page=2&page_size=3", server)
    page2_ids = [it["id"] for it in r.json()["items"]]
    assert page2_ids and not set(page1_ids) & set(page2_ids), "分页出现重复记录"
    total = call("GET", f"{BASE}/history?page=1&page_size=100", server).json()["total"]
    last_page = (total + 2) // 3
    r = call("GET", f"{BASE}/history?page={last_page + 1}&page_size=3", server)
    assert r.json()["items"] == [], "超界页应为空列表而非报错"
    # 越界参数
    r = call("GET", f"{BASE}/history?page=0", server)
    assert r.status_code == 422
    r = call("GET", f"{BASE}/history?page_size=101", server)
    assert r.status_code == 422
    # action 过滤
    r = call("GET", f"{BASE}/history?action=rotate&page_size=100", server)
    assert all(it["action"] == "rotate" for it in r.json()["items"]), "action 过滤失效"
    assert r.json()["total"] >= 2, "rotate 审计至少 2 条"

    # ---------------- FUNC-15: 保存超长字段 → 422 ----------------
    r = call("POST", f"{BASE}/", server, json={
        "corp_id": "w" * 65, "contact_secret": None,
    })
    assert r.status_code == 422, f"超长 corp_id 应 422: {r.status_code}"
    r = call("POST", f"{BASE}/", server, json={
        "corp_id": CORP_ID, "contact_secret": "x" * 256,
    })
    assert r.status_code == 422, f"超长 secret 应 422: {r.status_code}"


def _sec_db_no_plaintext():
    """SEC-1: 配置表全表无明文 secret，密文元组结构完整。"""
    from tests._qa_db_hook import qa_query
    rows = qa_query(
        "SELECT id, contact_secret_enc, app_secret_enc FROM wecom_access_config"
    )
    assert len(rows) == 3, f"轮换两次后应有 3 条配置记录，实际 {len(rows)}"
    for rid, ct, ap in rows:
        for p in ALL_PLAINTEXTS:
            assert p not in ct and (ap is None or p not in ap), f"配置行 #{rid} 出现明文 secret"
        for enc in (ct, ap):
            if enc is None:
                continue
            payload = json.loads(enc)
            assert {"v", "key_version", "ciphertext", "enc_dek", "nonce", "dek_nonce"} <= set(payload), \
                f"配置行 #{rid} 密文元组字段不完整"
            assert payload["key_version"] == "v1"


def _sec_audit_no_plaintext():
    """SEC-2: 审计表无明文/无密文。"""
    from tests._qa_db_hook import qa_query
    audit_rows = qa_query("SELECT action, remark FROM wecom_config_audit")
    for action, remark in audit_rows:
        for p in ALL_PLAINTEXTS:
            assert remark is None or p not in remark, f"审计({action})含明文 secret"
            assert remark is None or "ciphertext" not in remark, f"审计({action})含密文"


def _sec_grayscale_policy():
    """SEC-3: 轮换灰度策略——唯一 active + 旧记录 status=0 + config_name 唯一。"""
    from tests._qa_db_hook import qa_query
    status_map = dict(qa_query("SELECT id, status FROM wecom_access_config"))
    active = [i for i, s in status_map.items() if s == 1]
    inactive = [i for i, s in status_map.items() if s == 0]
    assert len(active) == 1 and len(inactive) == 2, \
        f"灰度策略错误：active={active}, inactive={inactive}"
    names = dict(qa_query("SELECT id, config_name FROM wecom_access_config"))
    assert len(names) == len(set(names.values())), "config_name 唯一约束被破坏"


def _sec_server_log_clean(server: Server):
    """SEC-4: 服务日志无明文 secret，httpx 出站请求行不再输出（S1 修复验收）。"""
    log_text = server.log_path.read_text(encoding="utf-8", errors="replace")
    for p in ALL_PLAINTEXTS:
        assert p not in log_text, f"服务日志出现明文 secret: {p}"
    assert "corpsecret=" not in log_text, "服务日志出现 corpsecret 查询参数（httpx 降噪未生效）"


def _sec_log_no_regression(server: Server):
    """SEC-5: 日志降噪未引入回归——业务日志（uvicorn/wecom.*）仍正常输出。"""
    log_text = server.log_path.read_text(encoding="utf-8", errors="replace")
    assert "wecom-admin 启动完成" in log_text, "业务日志 wecom.main 未输出（降噪误伤）"
    assert "更新企微接入配置" in log_text, "业务日志 wecom.config 未输出（降噪误伤）"
    assert "Uvicorn running" in log_text or "Application startup complete" in log_text, \
        "uvicorn 启动日志缺失"


def _sec_responses_clean():
    """SEC-6: 全部 API 响应无明文 secret（总检，带上下文定位）。"""
    joined = "\n".join(resp_bodies)
    for p in ALL_PLAINTEXTS:
        pos = joined.find(p)
        if pos >= 0:
            ctx = joined[max(0, pos - 150): pos + 150].replace(p, p[:6] + "***MASKED***")
            raise AssertionError(f"API 响应出现明文 secret（已遮蔽）: {p[:6]}*** | 上下文: ...{ctx}...")


SEC_CHECKS = [
    ("SEC-1 配置表 DB 无明文 secret / 密文元组完整", _sec_db_no_plaintext),
    ("SEC-2 审计表无明文/无密文", _sec_audit_no_plaintext),
    ("SEC-3 轮换灰度策略（唯一启用 + status=0 保留）", _sec_grayscale_policy),
    ("SEC-4 服务日志无明文 secret / httpx 已降噪（S1 修复验收）", _sec_server_log_clean),
    ("SEC-5 日志降噪未引入业务日志回归", _sec_log_no_regression),
    ("SEC-6 全部 API 响应无明文 secret（总检）", _sec_responses_clean),
]


def run_security_checks(server: Server):
    """逐项执行安全检查，每项独立记录，前序失败不掩盖后续发现。"""
    for name, fn in SEC_CHECKS:
        if fn.__code__.co_argcount > 0:
            fn = (lambda f: lambda: f(server))(fn)
        try:
            fn()
            record("PASS", name)
        except AssertionError as exc:
            record("FAIL", name, str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")


def run_frontend_checks(server: Server):
    # FE-1: 根路径重定向（W1 起入口为管理壳 index.html）
    r = call("GET", "/", server)
    assert r.status_code in (307, 302), f"根路径应重定向，实际 {r.status_code}"
    assert "/static/index.html" in r.headers.get("location", "")

    # FE-2: 配置页内容
    r = call("GET", "/static/config.html", server)
    assert r.status_code == 200
    assert "utf-8" in r.headers.get("content-type", "").lower()
    html = r.text
    for key in ['id="cfg-corpid"', 'id="cfg-secret1"', 'id="cfg-secret2"', 'id="cfg-agentid"',
                "测试连通", "btn-rotate", 'id="tb-history"', 'id="rot-secret"']:
        assert key in html, f"配置页缺少关键元素: {key}"
    # JS 引用 API 路径与后端一致
    assert 'API = "/api/v1/wecom/config"' in html
    for path in ['API + "/"', 'API + "/test-connection"', 'API + "/rotate"', 'API + "/history?']:
        assert path in html, f"前端 API 路径引用缺失: {path}"
    for p in ALL_PLAINTEXTS:
        assert p not in html


# ===========================================================================
# ENV：启动期 KEK 强制校验（子进程实测，不静默降级）
# ===========================================================================
def run_env_checks():
    # ENV-1: 无 SCRM_KEK 启动 → 进程退出且提示生成命令
    env = os.environ.copy()
    env.pop("SCRM_KEK", None)
    env["PORT"] = str(_free_port())
    p = subprocess.run([sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
                       capture_output=True, text=True, timeout=30)
    out = (p.stdout or "") + (p.stderr or "")
    assert p.returncode != 0, "无 SCRM_KEK 启动应失败（不能静默降级）"
    assert "SCRM_KEK" in out, "报错未提示 SCRM_KEK"
    assert "base64" in out and "os.urandom(32)" in out, "报错未给出 KEK 生成命令提示"

    # ENV-2: KEK 长度非法 → 启动失败
    env["SCRM_KEK"] = base64.b64encode(os.urandom(16)).decode()
    p2 = subprocess.run([sys.executable, "run.py"], cwd=str(PROJECT_DIR), env=env,
                        capture_output=True, text=True, timeout=30)
    out2 = (p2.stdout or "") + (p2.stderr or "")
    assert p2.returncode != 0 and "32 字节" in out2, f"短 KEK 应报 32 字节错误: {out2[:200]}"


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    if TEST_DB.exists():
        TEST_DB.unlink()  # 保证可重复运行

    # 确保父进程 DATABASE_URL 已设置（供 _qa_db_hook 抽象层直查断言）
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")

    # MySQL 模式：启动前清空 QA 库（保证每次跑都用全新 schema）
    from tests._qa_db_hook import reset_mysql_qa_if_needed
    reset_mysql_qa_if_needed()

    kek_b64 = _load_kek_b64()
    has_external = _external_ok()
    print(f"QA 测试开始 | 外网企微 API: {'可达' if has_external else '不可达（EXTERNAL 用例将跳过）'}")
    print(f"测试库: {TEST_DB}")

    # ---- UNIT ----
    print("\n== UNIT 单元测试（crypto / fetch_token）==")
    for name, fn in [
        ("信封加密：往返/随机性/元组结构/篡改检测/错钥/KEK 校验/脱敏/存量密文兼容", unit_crypto),
        ("fetch_token：网络异常分类 + errcode 字典", unit_fetch_token_network),
    ]:
        try:
            fn()
            record("PASS", name)
        except AssertionError as exc:
            record("FAIL", name, str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

    # ---- ENV ----
    print("\n== ENV 启动与环境 ==")
    try:
        run_env_checks()
        record("PASS", "无/非法 SCRM_KEK 启动即失败，且带生成命令提示（不静默降级）")
    except AssertionError as exc:
        record("FAIL", "无/非法 SCRM_KEK 启动即失败，且带生成命令提示（不静默降级）", str(exc))
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "无/非法 SCRM_KEK 启动即失败，且带生成命令提示（不静默降级）",
               f"非预期异常 {type(exc).__name__}: {exc}")

    # ---- E2E ----
    server = Server(
        env_extra={
            "SCRM_KEK": kek_b64,
            "DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{TEST_DB.as_posix()}",
            "SCRM_ADMIN_PASSWORD": ADMIN_PASSWORD,
        },
        log_name="e2e_server.log",
    )
    try:
        print(f"\n== E2E 端到端（服务 {server.url}，全新测试库）==")
        if not server.wait_ready():
            record("FAIL", "服务启动 + GET /healthz", "20s 内未就绪")
        else:
            record("PASS", "服务启动 + GET /healthz")
            try:
                run_e2e(server, has_external)
                record("PASS", "功能回归全组（保存/脱敏/部分更新/轮换/边界/审计分页/注入面）")
            except AssertionError as exc:
                record("FAIL", "功能回归全组（保存/脱敏/部分更新/轮换/边界/审计分页/注入面）", str(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", "功能回归全组（保存/脱敏/部分更新/轮换/边界/审计分页/注入面）",
                       f"非预期异常 {type(exc).__name__}: {exc}")

            print("\n== SEC 安全验证（测试库/服务日志/全部响应）==")
            run_security_checks(server)

            print("\n== FE 前端页面（HTTP 层）==")
            try:
                run_frontend_checks(server)
                record("PASS", "前端页面：重定向/UTF-8/关键元素/JS API 路径一致")
            except AssertionError as exc:
                record("FAIL", "前端页面：重定向/UTF-8/关键元素/JS API 路径一致", str(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", "前端页面：重定向/UTF-8/关键元素/JS API 路径一致",
                       f"非预期异常 {type(exc).__name__}: {exc}")
    finally:
        server.stop()

    # ---- 报告 ----
    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    n_skip = sum(1 for s, _, _ in results if s == "SKIP")
    lines = ["", "=" * 72, f"QA 测试报告 | 通过 {n_pass} | 失败 {n_fail} | 跳过 {n_skip}",
             "=" * 72]
    for s, name, msg in results:
        lines.append(f"[{s:4}] {name}" + (f"  —— {msg}" if msg else ""))
    report = "\n".join(lines)
    print(report)
    REPORT_FILE.write_text(report + "\n", encoding="utf-8")
    print(f"\n详细服务日志: {LOG_DIR / 'e2e_server.log'} | 报告: {REPORT_FILE}")

    # 清理测试库
    if TEST_DB.exists() and n_fail == 0:
        TEST_DB.unlink()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
