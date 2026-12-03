# -*- coding: utf-8 -*-
"""独立 QA 验证脚本（W1 通讯录同步 + 门店映射）—— 严过关（Yan）。

与工程师自测脚本（tests/test_wecom_sync.py）互补，聚焦其未覆盖的场景：

UNIT（内存库 + mock 客户端，不依赖外网）：
  U1  门店映射本地字段跨同步保留（含企微侧名称变更、部门被删除两个维度）
  U2  同步失败 remark / error_msg 脱敏（含 access_token= / corpsecret= 模式注入）
  U3  mask_mobile 边界（None / 空 / <7 位 / 恰 7 位 / 11 位）
  U4  call_with_retry 重试耗尽（可重试错误持续失败 → 达上限后抛出）

E2E（独立子进程服务 + 独立测试库 + 空闲端口，绝不触碰 8300 与 data/scrm.db）：
  E1  无任何配置触发 → 400（未配置提示）
  E2  仅配置 contact secret（无 app_secret）触发 → 400（需自建应用 Secret）
  E3  补齐 app_secret 后触发 → 200 running；假凭证 → 优雅 failed（含错误码）
  E4  运行中任务重复触发 → 409（DB 级 running 判定，确定性复现）
  E5  running 任务详情进度字段（progress / elapsed_seconds 计算）
  E6  门店映射维护：开/关/改名/空白名默认/422 非法类型且不回显
  E7  成员分页筛选：keyword 姓名与账号 / 部门 / 状态 / 组合 / 分页边界 422
  E8  日志筛选：object_type / status；不存在任务 404
  E9  前端管理壳：/ 重定向、index.html 资源与关键元素、JS API 路径一致
  E10 孤儿部门（parent 指向不存在行）→ 部门树接口不崩溃且提升为根

SEC / COMPAT：
  S1  全部响应无明文 secret；服务日志无 corpsecret=/明文（httpx 降噪回归）
  C1  存量 scrm.db 兼容：create_all 增量建 5 张新表、旧配置数据完好可解密

运行方式（在 wecom-admin 目录下）::

    python tests/test_w1_qa.py

EXTERNAL（真实企微 API）用例在外网不可达时自动跳过，不算失败。
"""
import asyncio
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）

KEK_FILE = PROJECT_DIR.parent / ".kek_test"
TEST_DB = PROJECT_DIR / "data" / "qa_w1_indep.db"
LEGACY_SRC = PROJECT_DIR / "data" / "scrm.db"
LEGACY_DB = PROJECT_DIR / "data" / "qa_w1_legacy.db"
LOG_DIR = PROJECT_DIR / "tests" / "qa_logs"
REPORT_FILE = PROJECT_DIR / "tests" / "qa_w1_report.txt"

# 假凭证（仅用于加密落库与泄漏检查，绝不出现在断言之外的输出中）
SECRET_CONTACT = "QA_W1_ContactSecret_Kt7Rd2Xw"
SECRET_APP = "QA_W1_AppSecret_Vb4Nm9Qz"
ALL_PLAINTEXTS = [SECRET_CONTACT, SECRET_APP]
CORP_ID = "wwQAW1Corp000000009"

SYNC_BASE = "/api/v1/wecom/sync"
CONFIG_BASE = "/api/v1/wecom/config"
AUTH_BASE = "/api/v1/auth"
# W2 鉴权适配：测试服务固定 admin 密码，请求自动携带 Bearer token
ADMIN_PASSWORD = "QaW1AdminPass_W2"

results: list = []
resp_bodies: list = []
_tokens: dict = {}  # base -> token


def _ensure_token(base: str) -> str:
    """懒登录取 token（每台测试服务首次 API 调用时登录一次）。"""
    import httpx as _hx

    if base not in _tokens:
        r = _hx.post(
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


def run_async(coro):
    return asyncio.run(coro)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _external_ok() -> bool:
    try:
        with socket.create_connection(("qyapi.weixin.qq.com", 443), timeout=5):
            return True
    except OSError:
        return False


def call(method: str, path: str, base: str, **kw):
    import httpx

    headers = kw.pop("headers", {})
    # W2 鉴权适配：业务 API 自动携带 Bearer token
    if path.startswith("/api/") and not path.startswith(f"{AUTH_BASE}/login"):
        headers.setdefault("Authorization", f"Bearer {_ensure_token(base)}")
    r = httpx.request(method, f"{base}{path}", timeout=kw.pop("timeout", 30),
                      headers=headers, **kw)
    resp_bodies.append(r.text)
    return r


# ===========================================================================
# 内存库 + mock 客户端（UNIT）
# ===========================================================================
def _unit_session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    import app.models  # noqa: F401

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)()


class FakeContactsClient:
    """可注入失败场景的假通讯录客户端（duck-typing 对齐 ContactsClient）。"""

    def __init__(self, depts, dept_users, raise_on_list=None):
        self.depts = depts
        self.dept_users = dept_users
        self.raise_on_list = raise_on_list  # list_departments 抛出的异常

    async def list_departments(self):
        if self.raise_on_list is not None:
            raise self.raise_on_list
        return self.depts

    async def list_dept_user_detail(self, dept_id):
        return self.dept_users.get(dept_id, [])


FAKE_DEPTS = [
    {"id": 1, "name": "总部", "parentid": 0, "order": 1},
    {"id": 10, "name": "成都宝悦（新）", "parentid": 1, "order": 2},  # 名称有变更
    {"id": 11, "name": "成都宝创", "parentid": 1, "order": 3},
]
FAKE_USERS = {
    1: [{"userid": "zhangsan", "name": "张三", "department": [1, 10], "mobile": "13812345678",
         "main_department": 10}],
    10: [{"userid": "zhangsan", "name": "张三", "department": [1, 10], "mobile": "13812345678",
          "main_department": 10}],
    11: [],
}


def unit_store_mapping_preserved():
    """U1：门店映射本地字段跨同步保留。

    - 部门 10：本地已标记 is_store=1/store_name=宝悦4S店；同步带来名称变更 →
      企微字段（name）应更新，本地字段（is_store/store_name）必须保持
    - 部门 999：本地已标记门店，企微侧已删除 → status 置 0 但 is_store 不清
    """
    from sqlalchemy import select

    from app.models import WeComDepartment, WeComMember, WeComSyncTask
    from app.sync.contacts import run_contacts_sync

    db = _unit_session()
    # 预置：部门 10（门店标记 + 旧名称）与部门 999（门店标记，企微侧已删）
    d10 = WeComDepartment(wecom_dept_id=10, name="成都宝悦", parent_id=None, wecom_parent_id=1,
                          order_no=2, is_store=1, store_name="宝悦4S店", status=1,
                          sync_time=datetime.now(), creator="t", updater="t")
    d999 = WeComDepartment(wecom_dept_id=999, name="旧门店部", parent_id=None, wecom_parent_id=None,
                           order_no=9, is_store=1, store_name="旧门店", status=1,
                           sync_time=datetime.now(), creator="t", updater="t")
    db.add_all([d10, d999])
    db.commit()

    task = WeComSyncTask(task_type="contact", trigger_type="manual", status="running",
                         creator="t", updater="t")
    db.add(task)
    db.commit()
    db.refresh(task)

    status = run_async(run_contacts_sync(db, FakeContactsClient(FAKE_DEPTS, FAKE_USERS), task.id))
    db.expire_all()
    assert status == "success", f"任务状态异常: {status}"

    depts = {d.wecom_dept_id: d for d in db.execute(select(WeComDepartment)).scalars()}
    # 企微字段更新了
    assert depts[10].name == "成都宝悦（新）", f"企微侧名称未更新: {depts[10].name}"
    # 本地门店字段原样保留（核心断言）
    assert depts[10].is_store == 1, "同步覆盖了本地 is_store 标记！"
    assert depts[10].store_name == "宝悦4S店", f"同步覆盖了本地 store_name: {depts[10].store_name}"
    # 企微侧删除 → 软失效但门店字段保留
    assert 999 not in {d for d in depts} or depts[999].status == 0, "失效部门未标记 status=0"
    assert depts[999].is_store == 1 and depts[999].store_name == "旧门店", \
        "失效部门的门店字段不应被清除"
    # 成员同步成功（顺带冒烟）
    m = db.execute(select(WeComMember)).scalars().first()
    assert m is not None and m.wecom_userid == "zhangsan"
    assert m.mobile == "13812345678", "成员 mobile 应原样落库（脱敏只在接口层）"


def unit_errmsg_sanitized():
    """U2：同步失败任务 remark / 日志 error_msg 的脱敏（token/secret 模式注入）。"""
    from sqlalchemy import select

    from app.models import WeComSyncTask, WeComSyncLog
    from app.sync.contacts import run_contacts_sync
    from wecom_client.contacts import WeComApiError

    RAW_TOKEN = "AbCdEfGh123456789"
    RAW_SECRET = "LeakMeSecretValue42"
    poisoned = (f"invalid corpid, hint: access_token={RAW_TOKEN} "
                f"corpsecret={RAW_SECRET} see doc")

    db = _unit_session()
    task = WeComSyncTask(task_type="contact", trigger_type="manual", status="running",
                         creator="t", updater="t")
    db.add(task)
    db.commit()
    db.refresh(task)

    client = FakeContactsClient([], {}, raise_on_list=WeComApiError(40013, poisoned, "auth_error"))
    status = run_async(run_contacts_sync(db, client, task.id))
    db.expire_all()
    task = db.get(WeComSyncTask, task.id)
    assert status == "failed", f"注入毒化 errmsg 的任务应 failed: {status}"
    remark = task.remark or ""
    assert "40013" in remark, f"remark 应含错误码: {remark}"
    assert RAW_TOKEN not in remark and RAW_SECRET not in remark, f"remark 泄露敏感值: {remark}"
    assert "access_token=***" in remark, f"token 形态未替换: {remark}"
    assert "corpsecret=***" in remark, f"secret 形态未替换: {remark}"

    logs = db.execute(select(WeComSyncLog).where(WeComSyncLog.sync_task_id == task.id)).scalars().all()
    assert logs, "任务级失败应补写对象日志（object_key=*）"
    for lg in logs:
        msg = lg.error_msg or ""
        assert RAW_TOKEN not in msg and RAW_SECRET not in msg, f"日志 error_msg 泄露: {msg}"
        assert "access_token=***" in msg and "corpsecret=***" in msg, f"日志未脱敏: {msg}"


def unit_mask_mobile():
    """U3：mask_mobile 边界。"""
    from app.schemas import mask_mobile

    assert mask_mobile(None) is None
    assert mask_mobile("") is None
    assert mask_mobile("123456") == "****", "不足 7 位应整体遮蔽"
    assert mask_mobile("1234567") == "123****4567", "恰 7 位应前三后四"
    assert mask_mobile("13812345678") == "138****5678"
    # 明文绝不出现在脱敏结果中
    masked = mask_mobile("13812345678")
    assert "123456" not in masked, f"脱敏结果含明文中段: {masked}"


def unit_retry_exhaustion():
    """U4：可重试错误持续失败 → 达重试上限后抛出（含尝试次数统计）。"""
    from app.sync.retry import call_with_retry
    from wecom_client.contacts import WeComApiError

    state = {"n": 0}

    async def always_rate_limited():
        state["n"] += 1
        raise WeComApiError(45009, "api freq out of limit", "rate_limit")

    t0 = time.perf_counter()
    try:
        run_async(call_with_retry(always_rate_limited, max_retries=2, base_delay=0.02))
        raise AssertionError("持续频控应在重试耗尽后抛出")
    except WeComApiError as exc:
        assert exc.errcode == 45009
    # 1 次首发 + 2 次重试 = 3 次
    assert state["n"] == 3, f"尝试次数异常: {state['n']}（应为 3）"
    assert time.perf_counter() - t0 < 5, "退避时延异常放大"


# ===========================================================================
# 服务子进程（E2E）
# ===========================================================================
class Server:
    def __init__(self, db_path: Path, log_name: str):
        import httpx

        self.httpx = httpx
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        # MySQL 模式：启动前清空 QA 库（保证每次跑都用全新 schema）
        from tests._qa_db_hook import reset_mysql_qa_if_needed
        reset_mysql_qa_if_needed()
        env = os.environ.copy()
        env.update({
            "SCRM_KEK": KEK_FILE.read_text(encoding="utf-8").strip(),
            # legacy/兼容性子进程：仅外部显式注入 MySQL DSN 时继承，
            # 否则强制用本用例独立库（避免 main() setdefault 的主库 env 泄漏到 legacy 子进程）
            "DATABASE_URL": os.environ.get("SCRM_TEST_DATABASE_URL") or f"sqlite:///{db_path.as_posix()}",
            "SCRM_SYNC_RETRY_BASE": "0.05",
            "SCRM_SYNC_RETRY_MAX": "2",
            "HOST": "127.0.0.1",
            "PORT": str(self.port),
            "PYTHONUNBUFFERED": "1",
        })
        LOG_DIR.mkdir(parents=True, exist_ok=True)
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
                if self.httpx.get(f"{self.url}/healthz", timeout=2).status_code == 200:
                    return True
            except self.httpx.HTTPError:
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


def _wait_task_terminal(base: str, task_id: int, timeout: float = 90.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        r = call("GET", f"{SYNC_BASE}/tasks/{task_id}", base)
        if r.status_code == 200:
            last = r.json()
            if last["status"] != "running":
                return last
        time.sleep(0.5)
    raise AssertionError(f"任务 #{task_id} 在 {timeout}s 内未结束: {last}")


def _wait_all_drained(base: str, timeout: float = 120.0) -> None:
    """等待全部 contact 任务离开 running（E3 竞争二次触发可能再起一个真任务）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = call("GET", f"{SYNC_BASE}/tasks?task_type=contact&status=running&page_size=100", base)
        assert r.status_code == 200
        if r.json()["total"] == 0:
            return
        time.sleep(0.5)
    raise AssertionError(f"存在 running 任务在 {timeout}s 内未排空")


def _exec_sql(db_path: Path, sql: str, params=()):
    """写库 helper：MySQL 模式走注入 DSN，sqlite 模式走 db_path 文件。"""
    from tests._qa_db_hook import qa_execute
    db_url = os.environ.get("DATABASE_URL", "")
    if db_url.startswith("mysql"):
        qa_execute(sql, params, db_url=db_url)
    else:
        qa_execute(sql, params, db_url=f"sqlite:///{db_path.as_posix()}")


def _query_sql(db_path: Path, sql: str, params=()):
    """只读 helper：MySQL 模式走注入 DSN，sqlite 模式走 db_path 文件。"""
    from tests._qa_db_hook import qa_query
    db_url = os.environ.get("DATABASE_URL", "")
    if db_url.startswith("mysql"):
        return qa_query(sql, params, db_url=db_url)
    return qa_query(sql, params, db_url=f"sqlite:///{db_path.as_posix()}")


def _seed_org_data(db_path: Path):
    """直插部门/成员/关系数据（模拟一次成功同步后的本地态）。"""
    now = "2026-11-21 12:00:00"
    _exec_sql(db_path,
        "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,order_no,"
        "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES (1,'总部',NULL,NULL,1,0,NULL,1,?, 'admin',?,'admin',?,0)", (now, now, now))
    _exec_sql(db_path,
        "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,order_no,"
        "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES (10,'成都宝悦',1,1,2,0,NULL,1,?, 'admin',?,'admin',?,0)", (now, now, now))
    _exec_sql(db_path,
        "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,order_no,"
        "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES (11,'成都宝创',1,1,3,0,NULL,1,?, 'admin',?,'admin',?,0)", (now, now, now))
    _exec_sql(db_path,
        "INSERT INTO wecom_department (wecom_dept_id,name,parent_id,wecom_parent_id,order_no,"
        "is_store,store_name,status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES (12,'孤儿部门',77,77,4,0,NULL,1,?, 'admin',?,'admin',?,0)", (now, now, now))
    _exec_sql(db_path,
        "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,is_leader,"
        "status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES ('zhangsan','张三','13812345678',2,'销售',1,1,?, 'admin',?,'admin',?,0)",
        (now, now, now))
    _exec_sql(db_path,
        "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,is_leader,"
        "status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES ('lisi','李四',NULL,3,'顾问',0,1,?, 'admin',?,'admin',?,0)", (now, now, now))
    _exec_sql(db_path,
        "INSERT INTO wecom_member (wecom_userid,name,mobile,department_id,position,is_leader,"
        "status,sync_time,creator,create_time,updater,update_time,deleted)"
        " VALUES ('wangwu','王五','123456',4,'前台',0,0,?, 'admin',?,'admin',?,0)",
        (now, now, now))
    _exec_sql(db_path, "INSERT INTO wecom_member_dept (member_id,department_id) VALUES (1,2),(1,1),(2,3)")


def run_e2e(base: str, has_external: bool):
    # ---------------- E1: 无任何配置触发 → 400 ----------------
    r = call("POST", f"{SYNC_BASE}/contacts", base, json={})
    assert r.status_code == 400, f"无配置触发应 400: {r.status_code} {r.text}"
    assert "配置" in r.json()["detail"], f"提示语异常: {r.text}"

    # ---------------- E2: 仅 contact secret（无 app_secret）触发 → 400 ----------------
    r = call("POST", f"{CONFIG_BASE}/", base, json={
        "corp_id": CORP_ID, "contact_secret": SECRET_CONTACT, "agent_id": "1000002",
    })
    assert r.status_code == 200, f"配置保存失败: {r.text}"
    r = call("POST", f"{SYNC_BASE}/contacts", base, json={})
    assert r.status_code == 400, f"无 app_secret 触发应 400: {r.status_code} {r.text}"
    assert "自建应用" in r.json()["detail"], f"提示语应指向自建应用 Secret: {r.text}"

    # ---------------- E3: 补齐 app_secret → 触发 → running → 假凭证优雅 failed ----------------
    r = call("POST", f"{CONFIG_BASE}/", base, json={
        "corp_id": CORP_ID, "contact_secret": None, "app_secret": SECRET_APP, "agent_id": None,
    })
    assert r.status_code == 200, f"补齐 app_secret 失败: {r.text}"
    assert r.json()["app_secret_masked"] == f"****{SECRET_APP[-4:]}", "app secret 脱敏异常"

    r = call("POST", f"{SYNC_BASE}/contacts", base, json={})
    assert r.status_code == 200, f"触发失败: {r.text}"
    trig = r.json()
    task_id = trig["task_id"]
    assert isinstance(task_id, int) and task_id > 0, f"task_id 类型异常: {task_id}"
    assert trig["status"] == "running" and trig["task_type"] == "contact"

    # 触发后立刻查询详情（running 或已终态均可，字段必须齐全）
    r = call("GET", f"{SYNC_BASE}/tasks/{task_id}", base)
    assert r.status_code == 200, f"任务详情查询失败: {r.text}"
    d = r.json()
    for field in ("id", "status", "total", "success", "fail", "start_time",
                  "elapsed_seconds", "remark", "logs_total"):
        assert field in d, f"任务详情缺字段 {field}: {d}"

    # 真实竞争场景：触发后立即再触发（若任务仍在 running 应 409；已终态则允许 200）
    r2 = call("POST", f"{SYNC_BASE}/contacts", base, json={})
    assert r2.status_code in (200, 409), f"紧接二次触发状态码异常: {r2.status_code} {r2.text}"
    if r2.status_code == 409:
        assert "正在执行" in r2.json()["detail"], f"409 提示语异常: {r2.text}"

    # 等待终态：假凭证 → failed
    if has_external:
        detail = _wait_task_terminal(base, task_id)
        assert detail["status"] == "failed", f"假凭证任务应为 failed: {detail['status']}"
        remark = detail.get("remark") or ""
        assert remark.startswith("["), f"remark 应含错误码前缀: {remark}"
        assert any(c in remark for c in ("40013", "40001", "40056", "WECOM", "INTERNAL", "DECRYPT")), \
            f"remark 应含错误分类: {remark}"
        for p in ALL_PLAINTEXTS:
            assert p not in remark, "remark 泄露 secret"
        assert detail["end_time"] is not None and detail["elapsed_seconds"] is not None
        assert detail["logs_total"] >= 1, "失败任务应至少有 1 条日志"
    else:
        record("SKIP", "E3 假凭证真实失败链路（外网不可达）", "任务等待外网依赖")
    # 排空全部 running（竞争二次触发可能再起一个真任务，避免污染后续用例）
    _wait_all_drained(base)

    # ---------------- E4: 运行中任务重复触发 → 409（DB 级判定，确定性）----------------
    # 注入行带 remark 标记，避免与真实任务混淆
    _exec_sql(TEST_DB,
              "INSERT INTO wecom_sync_task (task_type,trigger_type,status,total,success,fail,"
              "start_time,remark,creator,create_time,updater,update_time,deleted)"
              " VALUES ('contact','manual','running',10,3,2,?,'QA_INJECTED_RUNNING',"
              "'qa',?,'qa',?,0)",
              (datetime.now().isoformat(sep=" ")[:19],
               datetime.now().isoformat(sep=" ")[:19],
               datetime.now().isoformat(sep=" ")[:19]))
    running_ids = [row[0] for row in _query_sql(
        TEST_DB, "SELECT id FROM wecom_sync_task WHERE remark='QA_INJECTED_RUNNING'")]
    assert running_ids, "预置 running 任务失败"
    r = call("POST", f"{SYNC_BASE}/contacts", base, json={})
    assert r.status_code == 409, f"存在 running 任务时触发应 409: {r.status_code} {r.text}"
    assert "正在执行" in r.json()["detail"], f"409 提示语异常: {r.text}"

    # ---------------- E5: running 任务详情进度字段 ----------------
    rid = running_ids[0]
    r = call("GET", f"{SYNC_BASE}/tasks/{rid}", base)
    assert r.status_code == 200, f"running 任务详情查询失败: {r.text}"
    d = r.json()
    assert d["status"] == "running"
    # total=10, done=3+2=5 → progress=50
    assert d["progress"] == 50, f"progress 计算错误: {d['progress']}（应为 50）"
    assert d["elapsed_seconds"] is not None and d["elapsed_seconds"] >= 0, "耗时字段异常"
    # 列表接口同口径（running 时才回 progress）
    r = call("GET", f"{SYNC_BASE}/tasks?status=running", base)
    assert r.status_code == 200
    items = [it for it in r.json()["items"] if it["id"] == rid]
    assert items and items[0]["progress"] == 50, "任务列表 running 过滤/进度异常"
    # 收尾：把预置 running 任务置 failed，解除 409 拦截，避免污染后续用例
    _exec_sql(TEST_DB, "UPDATE wecom_sync_task SET status='failed' WHERE id=?", (rid,))
    r = call("GET", f"{SYNC_BASE}/tasks/{rid}", base)
    assert r.json()["status"] == "failed" and r.json()["progress"] is None, \
        "终态任务 progress 应为 None"

    # ---------------- E6: 门店映射维护 ----------------
    _seed_org_data(TEST_DB)
    # 平铺口径走 store-mapping 列表；/departments 为树（顶层仅根节点）
    r = call("GET", f"{SYNC_BASE}/departments/store-mapping", base)
    assert r.status_code == 200
    flat = {it["wecom_dept_id"]: it for it in r.json()["items"]}
    assert set(flat) == {1, 10, 11, 12}, f"部门集合异常: {set(flat)}"
    dept10 = flat[10]

    # E10: 孤儿部门（parent_id 指向不存在的行）→ 提升为根，不崩溃
    r = call("GET", f"{SYNC_BASE}/departments", base)
    tree_ids = set()

    def _walk(nodes):
        for n in nodes:
            tree_ids.add(n["wecom_dept_id"])
            _walk(n["children"])

    _walk(r.json()["items"])
    assert tree_ids == {1, 10, 11, 12}, f"孤儿部门导致树结构缺失: {tree_ids}"

    # 开启门店（store_name 留空 → 默认部门名）
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": dept10["id"], "is_store": True, "store_name": None})
    assert r.status_code == 200, f"开启门店失败: {r.text}"
    upd = r.json()
    assert upd["is_store"] == 1 and upd["store_name"] == "成都宝悦", upd

    # 空白名（仅空格）→ 视为空 → 默认部门名
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": dept10["id"], "is_store": True, "store_name": "   "})
    assert r.status_code == 200 and r.json()["store_name"] == "成都宝悦", \
        f"空白门店名应回退默认: {r.text}"

    # 改名
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": dept10["id"], "is_store": True, "store_name": "宝悦4S店"})
    assert r.status_code == 200 and r.json()["store_name"] == "宝悦4S店"

    # 关闭 → 清空
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": dept10["id"], "is_store": False, "store_name": "宝悦4S店"})
    assert r.status_code == 200
    assert r.json()["is_store"] == 0 and r.json()["store_name"] is None, "关闭门店应清空名称"

    # 422：非法 is_store 类型 / 非法 department_id 类型 / 超长 store_name —— 均不回显
    # 注：Pydantic v2 lax 模式会把字符串 "yes"/"true"/"1" 与 int 1/0 接受为 bool，
    #     按验收口径「非法 is_store 类型 → 422」应拒绝，此处独立记录为发现项（不中断后续用例）
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": dept10["id"], "is_store": "yes"})
    if r.status_code == 422 and "yes" not in r.text:
        record("PASS", "E6b 非法 is_store 字符串类型 → 422 且不回显")
    else:
        record("FAIL", "E6b 非法 is_store 字符串类型应 422（Pydantic lax 把 'yes' 接受为 True）",
               f"实际 {r.status_code}: {r.text[:120]}")
        # 复原被 lax 转换意外写入的门店标记
        call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": dept10["id"], "is_store": False})
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": dept10["id"], "is_store": "abc"})
    assert r.status_code == 422, f"明确非法 is_store 字符串应 422: {r.status_code} {r.text}"
    # 全局 422 处理器剔除 input/ctx 键（msg 内合法出现 "input" 字样不算回显）
    for e in r.json()["detail"]:
        assert set(e.keys()) <= {"type", "loc", "msg"}, f"422 错误项含回显键: {e}"
    assert "abc" not in r.text, "422 回显了非法输入值"
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": dept10["id"], "is_store": None})
    assert r.status_code == 422, f"is_store=null 应 422: {r.status_code}"
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": "abc", "is_store": True})
    assert r.status_code == 422 and "abc" not in r.text, "非法 department_id 应 422 且不回显"
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": dept10["id"], "is_store": True, "store_name": "超" * 129})
    assert r.status_code == 422, f"超长 store_name 应 422: {r.status_code}"
    assert "超" * 50 not in r.text, "超长 store_name 422 回显"

    # 404：不存在的部门
    r = call("PUT", f"{SYNC_BASE}/departments/store-mapping", base,
             json={"department_id": 99999, "is_store": True})
    assert r.status_code == 404, f"不存在部门应 404: {r.status_code}"

    # 同步后本地映射不被覆盖（真实 failed 同步不写部门数据，此断言验证数据面未被污染）
    r = call("GET", f"{SYNC_BASE}/departments/store-mapping", base)
    after = {it["wecom_dept_id"]: it for it in r.json()["items"]}
    assert after[12]["is_store"] == 0, "门店标记状态异常"

    # ---------------- E7: 成员分页筛选 ----------------
    r = call("GET", f"{SYNC_BASE}/members?page=1&page_size=10", base)
    assert r.status_code == 200
    ml = r.json()
    assert ml["total"] == 3, f"成员总数异常: {ml['total']}"
    items = {m["wecom_userid"]: m for m in ml["items"]}
    # 脱敏：11 位前三后四 / 6 位整体遮蔽 / NULL → None
    assert items["zhangsan"]["mobile_masked"] == "138****5678", items["zhangsan"]
    assert "13812345678" not in r.text, "成员接口泄露手机号明文"
    assert items["wangwu"]["mobile_masked"] == "****", f"短号脱敏异常: {items['wangwu']}"
    assert items["lisi"]["mobile_masked"] is None, "无手机号应为 None"
    assert items["zhangsan"]["department_names"] == ["总部", "成都宝悦"], \
        f"部门名列表（按 order 排序）异常: {items['zhangsan']['department_names']}"

    # keyword：姓名 / 账号
    r = call("GET", f"{SYNC_BASE}/members?keyword=张", base)
    assert r.json()["total"] == 1 and r.json()["items"][0]["wecom_userid"] == "zhangsan"
    r = call("GET", f"{SYNC_BASE}/members?keyword=zhang", base)
    assert r.json()["total"] == 1, "keyword 按 userid 匹配失败"
    # status 筛选
    r = call("GET", f"{SYNC_BASE}/members?status=0", base)
    assert r.json()["total"] == 1 and r.json()["items"][0]["wecom_userid"] == "wangwu"
    r = call("GET", f"{SYNC_BASE}/members?status=1", base)
    assert r.json()["total"] == 2
    # department_id 筛选（多部门归属）
    r = call("GET", f"{SYNC_BASE}/members?department_id={dept10['id']}", base)
    assert r.json()["total"] == 1, "部门筛选异常"
    # 组合筛选：部门 + 状态
    r = call("GET", f"{SYNC_BASE}/members?department_id={dept10['id']}&status=0", base)
    assert r.json()["total"] == 0, "组合筛选异常"
    # 分页边界
    r = call("GET", f"{SYNC_BASE}/members?page=0", base)
    assert r.status_code == 422, "page=0 应 422"
    r = call("GET", f"{SYNC_BASE}/members?page_size=101", base)
    assert r.status_code == 422, "page_size=101 应 422"
    r = call("GET", f"{SYNC_BASE}/members?status=9", base)
    assert r.status_code == 422, "status=9 应 422"

    # ---------------- E8: 日志筛选与 404 ----------------
    r = call("GET", f"{SYNC_BASE}/logs?object_type=department", base)
    assert r.status_code == 200, "object_type 筛选应可用"
    r = call("GET", f"{SYNC_BASE}/logs?status=0", base)
    assert r.status_code == 200, "status=0 筛选应可用"
    r = call("GET", f"{SYNC_BASE}/logs?task_id={task_id}&status=0", base)
    assert r.status_code == 200 and r.json()["total"] >= 1, "失败日志筛选异常"
    for lg in r.json()["items"]:
        assert lg["status"] == 0
        assert lg["object_key"] == "*" and lg["action"] == "skip", "任务级失败日志形态异常"
    r = call("GET", f"{SYNC_BASE}/tasks/999999", base)
    assert r.status_code == 404, "不存在任务应 404"
    r = call("GET", f"{SYNC_BASE}/logs?page=0", base)
    assert r.status_code == 422, "logs page=0 应 422"

    # ---------------- E9: 前端管理壳 ----------------
    r = call("GET", "/", base)
    assert r.status_code in (307, 302), f"根路径应重定向: {r.status_code}"
    assert "/static/index.html" in r.headers.get("location", "")

    r = call("GET", "/static/index.html", base)
    assert r.status_code == 200 and "utf-8" in r.headers.get("content-type", "").lower()
    html = r.text
    for key in ('id="btn-sync-contact"', 'id="tb-synctask"', 'id="tb-dept"', 'id="tb-member"',
                'id="m-storemap"', 'id="m-synclog"', 'id="page-config"', 'id="cfg-corpid"',
                'id="cfg-secret1"', 'id="cfg-secret2"', 'id="rot-secret"', 'id="tb-history"',
                'id="map-isstore"', 'id="map-store"', 'id="synclog-body"', 'id="flt-status"'):
        assert key in html, f"管理壳缺少关键元素: {key}"
    for p in ALL_PLAINTEXTS:
        assert p not in html, "前端页面含明文 secret"

    for asset in ("/static/css/admin.css", "/static/js/admin.js", "/static/js/config-page.js"):
        r = call("GET", asset, base)
        assert r.status_code == 200, f"静态资源缺失: {asset}"

    # JS 引用 API 路径与后端一致
    js = call("GET", "/static/js/admin.js", base).text
    assert 'var SYNC_API = "/api/v1/wecom/sync"' in js, "admin.js SYNC_API 路径不一致"
    for path in ('SYNC_API + "/departments"', 'SYNC_API + "/departments/store-mapping"',
                 'SYNC_API + "/members', 'SYNC_API + "/tasks', 'SYNC_API + "/contacts"',
                 'SYNC_API + "/logs'):
        assert path in js, f"admin.js 缺少 API 引用: {path}"
    js2 = call("GET", "/static/js/config-page.js", base).text
    assert 'var CONFIG_API = "/api/v1/wecom/config"' in js2, "config-page.js CONFIG_API 路径不一致"


def _sec_checks(server_log: Path):
    """S1：响应与日志无明文 secret（httpx 降噪回归）。"""
    joined = "\n".join(resp_bodies)
    for p in ALL_PLAINTEXTS:
        assert p not in joined, f"API 响应出现明文 secret: {p[:10]}***"
    log_text = server_log.read_text(encoding="utf-8", errors="replace")
    for p in ALL_PLAINTEXTS:
        assert p not in log_text, f"服务日志出现明文 secret: {p[:10]}***"
    assert "corpsecret=" not in log_text, "服务日志出现 corpsecret 查询参数（httpx 降噪失效）"
    assert "access_token=" not in log_text, "服务日志出现 access_token 查询参数"


def _legacy_compat():
    """C1：存量 scrm.db 兼容——create_all 增量建 5 张新表，旧配置数据完好可解密。

    注意：本用例为 sqlite 文件级专项（复制 scrm.db 副本做增量升级验证），
    MySQL 回归模式下语义不适用，直接 SKIP。
    """
    if os.environ.get("DATABASE_URL", "").startswith("mysql"):
        record("SKIP", "C1 存量库兼容（sqlite 文件专项，MySQL 模式不适用）")
        return
    assert LEGACY_SRC.exists(), "存量 data/scrm.db 不存在，无法做兼容验证"
    shutil.copy2(LEGACY_SRC, LEGACY_DB)
    # 记录启动前的旧表数据指纹（sqlite 文件直读，不走方言 helper）
    def _q_legacy(sql, params=()):
        con = sqlite3.connect(f"file:{LEGACY_DB.as_posix()}?mode=ro", uri=True)
        rows = con.execute(sql, params).fetchall()
        con.close()
        return rows
    before = _q_legacy("SELECT id, corp_id, status, contact_secret_enc, app_secret_enc "
                       "FROM wecom_access_config ORDER BY id")
    assert before, "存量库无配置记录"
    # C1 自包含修复：主库随 W2+ 迭代已含全部新表，前置断言失效。
    # 改为复制后主动裁剪回 W1 时代的旧 schema（仅保留两张旧配置表），
    # 验证目标不变：create_all 对旧库增量补建缺失表、不破坏旧数据。
    drop_tabs = [r[0] for r in _q_legacy(
        "SELECT name FROM sqlite_master WHERE type='table'")
        if r[0] not in ("wecom_access_config", "wecom_config_audit")]
    assert drop_tabs, "裁剪前置异常：主库未发现可删除的新表"
    con = sqlite3.connect(LEGACY_DB.as_posix())
    try:
        for t in drop_tabs:
            con.execute(f"DROP TABLE IF EXISTS [{t}]")
        con.commit()
    finally:
        con.close()
    old_tabs = {r[0] for r in _query_sql(
        LEGACY_DB, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "wecom_department" not in old_tabs, "前置条件异常：裁剪后仍含新表（测试假设失效）"

    server = Server(LEGACY_DB, log_name="w1_legacy_server.log")
    try:
        assert server.wait_ready(), "存量库服务启动失败"
        # 1) 新表增量创建，旧表不动
        tabs = {r[0] for r in _query_sql(
            LEGACY_DB, "SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("wecom_department", "wecom_member", "wecom_member_dept",
                  "wecom_sync_task", "wecom_sync_log"):
            assert t in tabs, f"增量建表缺失: {t}"
        assert {"wecom_access_config", "wecom_config_audit"} <= tabs, "旧表丢失！"
        # 2) 旧配置数据行数/字段未破坏
        after = _query_sql(LEGACY_DB,
                           "SELECT id, corp_id, status, contact_secret_enc, app_secret_enc "
                           "FROM wecom_access_config ORDER BY id")
        assert after == before, "启动期建表破坏了存量配置数据"
        # 3) 配置 API 正常（密文可用 .kek_test 解密 → 脱敏回显）
        r = call("GET", f"{CONFIG_BASE}/", server.url)
        assert r.status_code == 200, f"存量库配置 API 失败: {r.text}"
        cfg = r.json()["config"]
        assert cfg is not None, "存量库应能读到启用配置"
        assert cfg["corp_id"] == before[-1][1] and cfg["status"] == 1
        assert cfg["contact_secret_masked"].startswith("****") and len(cfg["contact_secret_masked"]) == 8, \
            f"存量密文解密/脱敏异常: {cfg['contact_secret_masked']}"
        assert cfg["app_secret_masked"] and cfg["app_secret_masked"].startswith("****"), \
            "存量 app secret 密文解密异常"
        # 4) 新同步 API 在存量库上可用（空表分页）
        r = call("GET", f"{SYNC_BASE}/tasks", server.url)
        assert r.status_code == 200 and r.json()["total"] == 0
        r = call("GET", f"{SYNC_BASE}/departments", server.url)
        assert r.status_code == 200 and r.json()["items"] == []
        # 5) 部门树等只读接口对存量库无副作用
        assert _query_sql(LEGACY_DB, "SELECT COUNT(*) FROM wecom_department")[0][0] == 0
    finally:
        server.stop()


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    (PROJECT_DIR / "data").mkdir(parents=True, exist_ok=True)
    for p in (TEST_DB, LEGACY_DB):
        if p.exists():
            p.unlink()
    has_external = _external_ok()
    print(f"独立 QA（W1）开始 | 外网企微 API: {'可达' if has_external else '不可达（EXTERNAL 用例将跳过）'}")
    print(f"独立测试库: {TEST_DB}")

    os.environ["SCRM_KEK"] = KEK_FILE.read_text(encoding="utf-8").strip()
    os.environ["SCRM_SYNC_RETRY_BASE"] = "0.05"
    os.environ["SCRM_SYNC_RETRY_MAX"] = "2"
    os.environ["SCRM_ADMIN_PASSWORD"] = ADMIN_PASSWORD
    os.environ.setdefault("DATABASE_URL", "sqlite:///" + TEST_DB.as_posix())

    # ---- UNIT ----
    print("\n== UNIT 独立单测（内存库 + mock 客户端）==")
    for name, fn in [
        ("U1 门店映射本地字段跨同步保留（含企微改名/部门删除）", unit_store_mapping_preserved),
        ("U2 同步失败 remark/日志脱敏（token/secret 模式注入）", unit_errmsg_sanitized),
        ("U3 mask_mobile 边界（None/短号/恰7位/11位）", unit_mask_mobile),
        ("U4 重试耗尽：持续频控达上限后抛出", unit_retry_exhaustion),
    ]:
        try:
            fn()
            record("PASS", name)
        except AssertionError as exc:
            record("FAIL", name, str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", name, f"非预期异常 {type(exc).__name__}: {exc}")

    # ---- E2E ----
    server = Server(TEST_DB, log_name="w1_indep_server.log")
    try:
        print(f"\n== E2E 独立端到端（服务 {server.url}，独立测试库）==")
        if not server.wait_ready():
            record("FAIL", "服务启动 + GET /healthz", "20s 内未就绪")
        else:
            record("PASS", "服务启动 + GET /healthz（空闲端口，非 8300）")
            try:
                run_e2e(server.url, has_external)
                record("PASS", "E2E 全组：400/409 拦截/进度字段/门店映射/成员筛选/日志/前端壳")
            except AssertionError as exc:
                record("FAIL", "E2E 全组：400/409 拦截/进度字段/门店映射/成员筛选/日志/前端壳", str(exc))
            except Exception as exc:  # noqa: BLE001
                record("FAIL", "E2E 全组：400/409 拦截/进度字段/门店映射/成员筛选/日志/前端壳",
                       f"非预期异常 {type(exc).__name__}: {exc}")

            print("\n== SEC 安全验证 ==")
            try:
                _sec_checks(server.log_path)
                record("PASS", "S1 响应/日志无明文 secret（含 httpx 降噪回归）")
            except AssertionError as exc:
                record("FAIL", "S1 响应/日志无明文 secret（含 httpx 降噪回归）", str(exc))
    finally:
        server.stop()

    # ---- COMPAT：存量库 ----
    print("\n== COMPAT 存量 scrm.db 兼容 ==")
    # C1 在 MySQL 模式下由 _legacy_compat 内部 SKIP（sqlite 文件专项），此处跳过重复记录
    if not os.environ.get("DATABASE_URL", "").startswith("mysql"):
        try:
            _legacy_compat()
            record("PASS", "C1 存量库增量建 5 张新表 / 旧配置数据完好 / 密文可解密 / 新 API 可用")
        except AssertionError as exc:
            record("FAIL", "C1 存量库增量建 5 张新表 / 旧配置数据完好 / 密文可解密 / 新 API 可用", str(exc))
        except Exception as exc:  # noqa: BLE001
            record("FAIL", "C1 存量库增量建 5 张新表 / 旧配置数据完好 / 密文可解密 / 新 API 可用",
                   f"非预期异常 {type(exc).__name__}: {exc}")

    # ---- 报告 ----
    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    n_skip = sum(1 for s, _, _ in results if s == "SKIP")
    lines = ["", "=" * 72,
             f"独立 QA（W1）测试报告 | 通过 {n_pass} | 失败 {n_fail} | 跳过 {n_skip}",
             "=" * 72]
    for s, name, msg in results:
        lines.append(f"[{s:4}] {name}" + (f"  —— {msg}" if msg else ""))
    report = "\n".join(lines)
    print(report)
    REPORT_FILE.write_text(report + "\n", encoding="utf-8")
    print(f"\n服务日志: {LOG_DIR} | 报告: {REPORT_FILE}")

    for p in (TEST_DB, LEGACY_DB):
        if p.exists() and n_fail == 0:
            p.unlink()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
