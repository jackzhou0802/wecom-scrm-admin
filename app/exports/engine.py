# -*- coding: utf-8 -*-
"""异步导出引擎（feat/async-export-center，2026-12-08）。

职责：把「查询 → 加工 → 文件生成」整体搬到后端异步执行，前端只提交筛选条件、
轮询进度、点击下载。彻底消除改造前「前端循环分页拉取 + 内存 concat + 前端拼
CSV/Excel + Blob 下载」导致的页面卡顿/卡死。

架构要点：
1. **任务表持久化**（wecom_export_task）：进程重启/崩溃后任务不丢，进度可查。
2. **线程池执行**：导出是同步 DB 密集型，用独立 ThreadPoolExecutor 跑，
   不占用 FastAPI 事件循环（否则一个 62 万行导出会拖死全站响应）。
3. **游标分批（keyset）**：按主键游标推进，禁止 OFFSET 深翻页
   （62 万行 OFFSET 60 万会让 MySQL 扫全表，导出越跑越慢直至超时）。
4. **流式写盘**：CSV 逐批 write，不在内存里攒全量行。
5. **进度回写**：每批更新 processed，前端轮询即得进度条。
6. **行级可见域重新解析**：按 user_id 重新计算 scope，**不落库快照**——
   权限被回收后任务立即按新可见域执行，杜绝「提交后越权导出」。
7. **并发闸门**：同时最多 N 个导出（env SCRM_EXPORT_MAX_CONCURRENT，默认 2），
   超出的排队（pending），防止多人导出把 DB 打满。
8. **失败留痕**：异常写 error_msg（脱敏），前端展示失败提示。

扩展方式：新增导出类型只需在 EXPORTERS 注册一个 Exporter（实现
``count`` + ``iter_batches`` + ``headers`` + ``filename``），并在
app/routers/exports.py 的权限映射里登记权限点。
"""
import csv
import io
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from sqlalchemy import Select, and_, or_, select, update
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import WeComExportTask

logger = logging.getLogger("wecom.export")

# ---------------------------------------------------------------------------
# 配置（env 可调）
# ---------------------------------------------------------------------------
# 导出文件根目录：默认 <项目根>/var/exports；生产建议挂独立数据盘
EXPORT_DIR = Path(
    os.getenv("SCRM_EXPORT_DIR", str(Path(__file__).resolve().parent.parent / "var" / "exports"))
)
# 同时执行的任务数上限（超出排队）；导出是 DB 密集型，不宜并发太多
MAX_CONCURRENT = max(1, int(os.getenv("SCRM_EXPORT_MAX_CONCURRENT", "2") or 2))
# 单批取数行数：太小则往返多、太大则单批内存高且进度跳变粗
# 2026-12-08 性能调优：2000 → 5000。生产实测每批固定开销（SQL 往返 + 维度查询 +
# Python 组装）占比高，加大批可摊薄；单批内存仍只 ~5MB 量级。
BATCH_SIZE = max(100, int(os.getenv("SCRM_EXPORT_BATCH_SIZE", "5000") or 5000))
# 单任务最大导出行数（防误操作拖死库；超出即失败并提示缩小范围）
MAX_ROWS = max(1000, int(os.getenv("SCRM_EXPORT_MAX_ROWS", "2000000") or 2000000))
# 文件保留时长（小时）：过期后清理磁盘并置 expired，仍可看历史记录
TTL_HOURS = max(1, int(os.getenv("SCRM_EXPORT_TTL_HOURS", "24") or 24))
# 进度回写最小间隔（秒）：按时间节流而非按批，避免每批一次 commit 的写放大。
# 2026-12-08 性能调优：原「每批 commit」在 43 万行下产生 216 次事务提交；
# 改为时间节流（默认 1s）后降到约 70 次，同时前端轮询（1.5s）仍能拿到平滑进度。
PROGRESS_MIN_INTERVAL = max(0.2, float(os.getenv("SCRM_EXPORT_PROGRESS_INTERVAL", "1.0") or 1.0))

# 僵死判定阈值（分钟）：running/pending 超过此时长无终态即视为中断。
# 实测最大导出（43 万行）12.4s，MAX_ROWS=200 万行约 1 分钟量级，30 分钟有 30 倍余量，
# 不会误杀正常任务。宁可放宽也不误杀——误杀会丢真实导出结果。
STALE_MINUTES = max(5, int(os.getenv("SCRM_EXPORT_STALE_MINUTES", "30") or 30))

# 线程池：独立于 asyncio 默认 executor，避免导出挤占其它同步任务
_EXECUTOR = ThreadPoolExecutor(max_workers=MAX_CONCURRENT, thread_name_prefix="export")
# 入队闸门：已提交未完成的任务数上限（防刷爆磁盘/线程池队列）
MAX_PENDING = max(MAX_CONCURRENT, int(os.getenv("SCRM_EXPORT_MAX_PENDING", "10") or 10))
_PENDING_LOCK = threading.Lock()
_PENDING_COUNT = 0


# ---------------------------------------------------------------------------
# 导出器定义
# ---------------------------------------------------------------------------
@dataclass
class Exporter:
    """一个导出类型的后端实现契约。

    - ``export_type``：类型编码（与 wecom_export_task.export_type 一致）
    - ``label``：中文名（前端展示 / 文件名）
    - ``headers``：CSV 表头
    - ``filename(params)``：生成下载文件名（含扩展名）
    - ``count(db, scope, params)``：预估总行数（提交时算，用于展示范围）
    - ``iter_batches(db, scope, params, batch_size)``：游标分批产出
      ``List[List[str]]``（已加工成字符串单元格），**必须按主键游标推进**
    - ``write_shards(...)``：可选。**并行写 CSV 分片**（无表头），返回
      ``[(分片路径, 行数), ...]``（按输出顺序）。实现后引擎优先走此路径——
      大批量导出靠多连接并行摊薄 MySQL 行传输与 pymysql 解析开销。
      签名：``write_shards(db, scope, params, batch_size, out_dir, prefix, on_rows)``
    - ``perm``：所需权限点（路由层校验；引擎内二次校验防绕过）
    """

    export_type: str
    label: str
    headers: List[str]
    filename: Callable[[Dict[str, Any]], str]
    count: Callable[[Session, Any, Dict[str, Any]], int]
    iter_batches: Callable[[Session, Any, Dict[str, Any], int], Iterator[List[List[str]]]]
    perm: str
    write_shards: Optional[Callable[..., List[Tuple[str, int]]]] = None


EXPORTERS: Dict[str, Exporter] = {}


def register(exporter: Exporter) -> Exporter:
    """注册导出器（模块导入时调用；重复注册同 type 视为编程错误）。"""
    if exporter.export_type in EXPORTERS:
        raise RuntimeError(f"导出类型重复注册：{exporter.export_type}")
    EXPORTERS[exporter.export_type] = exporter
    return exporter


def get_exporter(export_type: str) -> Optional[Exporter]:
    return EXPORTERS.get(export_type)


# ---------------------------------------------------------------------------
# CSV 工具
# ---------------------------------------------------------------------------
def _csv_safe(value: Any) -> str:
    """单元格转字符串（None → 空串；不做 CSV 转义，交给 csv.writer）。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    return str(value)


def fmt_time(value: Any) -> str:
    """时间格式化（对齐前端 fmtTime 口径：空 → 空串）。"""
    if not value:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    return str(value)[:19]


def mask_euid(euid: Optional[str]) -> str:
    """external_userid 脱敏（与前端 maskEuid 完全同口径：前 4 + **** + 后 4）。

    导出文件会落盘并被下载，必须与列表展示同样脱敏，不得输出明文。
    """
    if not euid:
        return "—"
    return euid[:4] + "****" + euid[-4:] if len(euid) > 12 else euid


# 前端 ADD_WAY_LABEL / FOLLOW_STATE_LABEL 的后端镜像（口径必须一致，改一处两边同改）
ADD_WAY_LABEL = {
    1: "扫码添加", 2: "搜索手机号添加", 3: "名片分享",
    4: "从群聊添加", 5: "手机通讯录", 6: "管理员分配",
}
FOLLOW_STATE_LABEL = {0: "正常", 1: "待继承", 2: "已继承", 3: "已离任"}


def add_way_label(v: Any) -> str:
    if v is None or v == "":
        return "—"
    return ADD_WAY_LABEL.get(v, f"来源 {v}")


def follow_state_label(v: Any) -> str:
    if v is None or v == "":
        return "—"
    return FOLLOW_STATE_LABEL.get(v, f"状态 {v}")


# ---------------------------------------------------------------------------
# 任务生命周期
# ---------------------------------------------------------------------------
def _ensure_dir() -> None:
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)


def pending_count() -> int:
    with _PENDING_LOCK:
        return _PENDING_COUNT


def _acquire_slot() -> bool:
    global _PENDING_COUNT
    with _PENDING_LOCK:
        if _PENDING_COUNT >= MAX_PENDING:
            return False
        _PENDING_COUNT += 1
        return True


def _release_slot() -> None:
    global _PENDING_COUNT
    with _PENDING_LOCK:
        _PENDING_COUNT = max(0, _PENDING_COUNT - 1)


def create_task(
    db: Session,
    *,
    user_id: int,
    username: str,
    export_type: str,
    params: Dict[str, Any],
    total: int,
    client_ip: Optional[str] = None,
) -> WeComExportTask:
    """落一条 pending 任务（调用方负责 commit 并触发 submit）。"""
    task = WeComExportTask(
        user_id=user_id,
        username=username[:64],
        export_type=export_type,
        params=_dumps_params(params),
        status="pending",
        total=int(total or 0),
        processed=0,
        client_ip=(client_ip or "")[:64] or None,
        creator=username[:64],
        updater=username[:64],
    )
    db.add(task)
    db.flush()
    return task


def _dumps_params(params: Dict[str, Any]) -> str:
    import json

    def _default(o: Any) -> str:
        if isinstance(o, (datetime, date)):
            return o.isoformat()
        return str(o)

    return json.dumps(params or {}, ensure_ascii=False, default=_default)


def loads_params(raw: Optional[str]) -> Dict[str, Any]:
    import json

    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def submit(task_id: int) -> bool:
    """把任务投递到导出线程池。返回 False 表示队列已满（调用方应拒绝提交）。"""
    if not _acquire_slot():
        return False
    try:
        _EXECUTOR.submit(_run_task, task_id)
        return True
    except Exception:  # noqa: BLE001  投递失败必须归还槽位，否则永久泄漏
        _release_slot()
        logger.exception("导出任务投递失败 task_id=%s", task_id)
        return False


def _resolve_scope(db: Session, user_id: int):
    """按 user_id 重新解析登录态与可见域（**不落库快照**，权限回收即时生效）。

    复用 rbac.require_auth 的同一套解析逻辑（role_service.resolve_login_grants），
    保证导出与页面查询的权限口径完全一致。
    """
    from app import role_service
    from app.data_scope import get_visible_scope
    from app.models import SystemUser
    from app.rbac import LoginUser

    user = db.get(SystemUser, user_id)
    if user is None or user.status != 1 or user.deleted == 1:
        raise PermissionError("账号不可用，导出已中止")
    bundle, effective_level = role_service.resolve_login_grants(db, user)
    login = LoginUser(
        user_id=user.id,
        username=user.username,
        role=user.role,
        role_name=bundle.name,
        data_scope=effective_level,
        data_scope_override=(user.data_scope_override or "ROLE"),
        perms=bundle.perms if bundle.active else frozenset(),
        wecom_userid=user.wecom_userid,
        dept_scope=user.dept_scope,
    )
    return login, get_visible_scope(login, db)


def _run_task(task_id: int) -> None:
    """线程池内执行：查询 → 加工 → 流式写盘 → 回写进度/终态。

    任何异常都落到 error_msg（脱敏），绝不静默吞掉——前端要能展示失败提示。
    """
    try:
        _ensure_dir()
        with SessionLocal() as db:
            task = db.get(WeComExportTask, task_id)
            if task is None:
                logger.warning("导出任务不存在 task_id=%s", task_id)
                return
            if task.deleted == 1:
                # 已被用户删除：不再执行。但若仍停在 pending/running，必须落终态，
                # 否则记录永久「生成中」（reap/recover 虽已不过滤 deleted，这里写一次
                # 可让状态立即收敛，不必等下一次 10 分钟巡检）。已终态的记录不动。
                if task.status in ("pending", "running"):
                    _fail(db, task, "任务已被用户删除，未执行")
                logger.warning("导出任务已删除 task_id=%s", task_id)
                return
            if task.status not in ("pending", "running"):
                logger.info("导出任务已终态，跳过 task_id=%s status=%s", task_id, task.status)
                return
            exporter = get_exporter(task.export_type)
            if exporter is None:
                _fail(db, task, f"未知的导出类型：{task.export_type}")
                return

            task.status = "running"
            task.start_time = datetime.now()
            task.error_msg = None
            db.commit()

            params = loads_params(task.params)
            try:
                login, scope = _resolve_scope(db, task.user_id)
            except PermissionError as exc:
                _fail(db, task, str(exc))
                return
            # 权限点二次校验（防提交后权限被回收 / 防绕过路由层直投任务）
            if exporter.perm not in login.perms:
                _fail(db, task, "导出权限已被回收，任务中止")
                return

            # 精确总数（提交时的预估可能因数据变动偏差；这里以执行时为准）
            try:
                total = int(exporter.count(db, scope, params) or 0)
            except Exception as exc:  # noqa: BLE001
                logger.exception("导出计数失败 task_id=%s", task_id)
                _fail(db, task, f"统计待导出数据量失败：{_brief(exc)}")
                return
            if total > MAX_ROWS:
                _fail(db, task, f"待导出 {total} 行超过上限 {MAX_ROWS} 行，请缩小筛选范围")
                return
            task.total = total
            db.commit()

            stamp = datetime.now().strftime("%Y%m%d%H%M%S")
            tmp_path = EXPORT_DIR / f"export_{task_id}_{stamp}.csv.tmp"
            final_name = exporter.filename(params)
            final_path = EXPORT_DIR / f"export_{task_id}_{stamp}.csv"

            processed = 0
            batch_no = 0
            started = time.monotonic()
            last_report = started
            try:
                if exporter.write_shards is not None:
                    # ---- 并行分片模式：多连接并行取数 + 各写各的分片，最后按序拼接 ----
                    processed = _run_sharded(
                        db, exporter, scope, params, task_id, tmp_path, final_path,
                    )
                else:
                    # buffering=1MB：减少 write 系统调用（43 万行 ≈ 80MB，
                    # 默认 8KB 缓冲会产生上万次 syscall）
                    with open(tmp_path, "w", encoding="utf-8-sig", newline="",
                              buffering=1024 * 1024) as fh:
                        writer = csv.writer(fh)
                        writer.writerow(exporter.headers)
                        for batch in exporter.iter_batches(db, scope, params, BATCH_SIZE):
                            batch_no += 1
                            if not batch:
                                continue
                            # 批量写：writerows 比逐行 writerow 少一次 Python 层循环
                            writer.writerows(batch)
                            processed += len(batch)
                            # 进度回写按时间节流（默认 1s），非每批 commit：
                            # 43 万行下把 216 次事务提交降到约 70 次
                            now = time.monotonic()
                            if now - last_report >= PROGRESS_MIN_INTERVAL:
                                last_report = now
                                _report_progress(task_id, processed)
                            if processed > MAX_ROWS:
                                raise RuntimeError(
                                    f"实际导出行数超过上限 {MAX_ROWS}，已中止（请缩小筛选范围）"
                                )
                os.replace(tmp_path, final_path)
            except Exception as exc:  # noqa: BLE001
                logger.exception("导出执行失败 task_id=%s", task_id)
                _cleanup_file(tmp_path)
                _cleanup_file(final_path)
                _fail(db, task, f"导出失败：{_brief(exc)}")
                return

            elapsed_ms = int((time.monotonic() - started) * 1000)
            file_size = final_path.stat().st_size if final_path.exists() else 0

            # 导出期间用户可能已在页面点了删除（deleted=1）：此时**不得回写产物**，
            # 否则记录已被软删（列表/日志页都过滤 deleted=0），文件却永久滞留在磁盘上
            # 无人可见也无人可删（QA 报告 P2-1 实证）。必须 refresh —— 当前 Session
            # 里的 task 是执行开始时读到的快照，感知不到中途的并发删除。
            db.refresh(task)
            if task.deleted == 1:
                _cleanup_file(final_path)
                _cleanup_file(tmp_path)
                # 必须落终态：只 return 会让记录永久停在 running（reap/recover 虽已
                # 不过滤 deleted，但本分支若不写终态，仍要等下一次巡检才收敛）。
                # 记录已软删、用户不可见，这里只是把状态写干净。
                task.processed = processed
                task.file_path = None
                task.file_size = 0
                _fail(db, task, "任务已被用户删除，产物已丢弃")
                logger.info(
                    "导出任务已被用户删除，产物已丢弃 task_id=%s rows=%s",
                    task_id, processed,
                )
                return

            task.processed = processed
            task.total = processed  # 以实际落盘行数为准，进度收敛到 100%
            task.file_path = str(final_path)
            task.file_name = final_name
            task.file_size = file_size
            task.status = "success"
            task.end_time = datetime.now()
            task.duration_ms = elapsed_ms
            task.result_summary = (
                f"成功导出 {processed:,} 行，文件 {_human_size(file_size)}"
            )[:255]
            task.expire_time = datetime.now() + timedelta(hours=TTL_HOURS)
            db.commit()
            logger.info(
                "导出完成 task_id=%s type=%s rows=%s size=%s 耗时=%.2fs",
                task_id, task.export_type, processed, file_size, elapsed_ms / 1000.0,
            )
    except Exception as exc:  # noqa: BLE001  兜底：绝不让线程池吞掉异常
        logger.exception("导出任务整体异常 task_id=%s", task_id)
        try:
            with SessionLocal() as db:
                task = db.get(WeComExportTask, task_id)
                if task is not None and task.status in ("pending", "running"):
                    _fail(db, task, f"导出异常：{_brief(exc)}")
        except Exception:  # noqa: BLE001
            logger.exception("导出任务失败态回写也失败 task_id=%s", task_id)
    finally:
        _release_slot()


def _fail(db: Session, task: WeComExportTask, message: str) -> None:
    """落失败终态（error_msg 截断脱敏 + 耗时/结果摘要，供导出日志页展示）。"""
    task.status = "failed"
    task.error_msg = (message or "导出失败")[:255]
    task.end_time = datetime.now()
    if task.start_time is not None:
        try:
            task.duration_ms = int(
                (task.end_time - task.start_time).total_seconds() * 1000
            )
        except (TypeError, ValueError):
            task.duration_ms = None
    task.result_summary = f"失败：{(message or '导出失败')[:120]}"[:255]
    db.commit()


def _run_sharded(
    db: Session,
    exporter: Exporter,
    scope,
    params: Dict[str, Any],
    task_id: int,
    tmp_path: Path,
    final_path: Path,
) -> int:
    """并行分片导出：worker 各写分片 → 按序拼接成最终 CSV（含表头）。

    返回落盘总行数。进度由 ``on_rows`` 回调累加回写（时间节流）。
    拼接走 ``shutil.copyfileobj`` 流式复制，内存恒定（80MB 文件也只占 1MB 缓冲）。
    """
    import shutil
    import threading as _threading

    shard_dir = tmp_path.parent
    prefix = f"export_{task_id}_shard"
    lock = _threading.Lock()
    state = {"rows": 0, "last": time.monotonic()}

    def _on_rows(n: int) -> None:
        with lock:
            state["rows"] += n
            now = time.monotonic()
            if now - state["last"] >= PROGRESS_MIN_INTERVAL:
                state["last"] = now
                rows = state["rows"]
            else:
                return
        if rows > MAX_ROWS:
            raise RuntimeError(
                f"实际导出行数超过上限 {MAX_ROWS}，已中止（请缩小筛选范围）"
            )
        _report_progress(task_id, rows)

    shards = exporter.write_shards(
        db, scope, params, BATCH_SIZE, str(shard_dir), prefix, _on_rows,
    )
    try:
        with open(tmp_path, "wb") as out:
            # 表头（BOM + UTF-8）：分片本身不含表头
            out.write("\ufeff".encode("utf-8"))
            buf = io.StringIO()
            csv.writer(buf).writerow(exporter.headers)
            out.write(buf.getvalue().encode("utf-8"))
            for path, _rows in shards:
                with open(path, "rb") as f:
                    shutil.copyfileobj(f, out, length=1024 * 1024)
    finally:
        for path, _rows in shards:
            _cleanup_file(Path(path))
    total = sum(r for _, r in shards)
    logger.info(
        "分片导出拼接完成 task_id=%s shards=%s rows=%s", task_id, len(shards), total
    )
    return total


def _report_progress(task_id: int, processed: int) -> None:
    """进度回写（**独立短会话**）。

    不复用导出主会话的原因：主会话正在跑游标查询与写盘，中途 commit 会让
    读事务反复提交/重开；独立会话只做一次 UPDATE，语义清晰且不干扰取数。
    失败仅告警——进度只是展示信息，不能让导出本身失败。
    """
    try:
        with SessionLocal() as db:
            db.execute(
                update(WeComExportTask)
                .where(WeComExportTask.id == task_id)
                .values(processed=int(processed), update_time=datetime.now())
            )
            db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("导出进度回写失败 task_id=%s（不影响导出本身）", task_id)


def _human_size(num_bytes: int) -> str:
    n = float(num_bytes or 0)
    if n < 1024:
        return f"{int(n)} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def _brief(exc: Exception) -> str:
    """异常摘要（只留类型 + 消息首行，不带堆栈/连接串等敏感信息）。"""
    msg = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    name = type(exc).__name__
    text = f"{name}: {msg}" if msg else name
    return text[:180]


def _cleanup_file(path: Optional[Path]) -> None:
    if path is None:
        return
    try:
        if path.exists():
            path.unlink()
    except OSError:
        logger.warning("清理导出临时文件失败：%s", path.name)


# ---------------------------------------------------------------------------
# 过期清理 / 崩溃恢复
# ---------------------------------------------------------------------------
def cleanup_expired(db: Session, now: Optional[datetime] = None) -> int:
    """清理过期文件并置 expired（保留任务记录供前端展示历史）。返回清理条数。

    **不过滤 deleted**：软删任务的产物同样必须回收。删除接口只清当时已落盘的
    file_path；导出中途被删的任务由 _run_task 丢弃产物，但历史上（或异常路径下）
    仍可能留下「已软删 + success + 有文件」的记录，若按 deleted==0 过滤会永久滞留
    磁盘且用户看不到也删不掉（QA 报告 P2-1 实证）。
    """
    now = now or datetime.now()
    rows = db.execute(
        select(WeComExportTask).where(
            WeComExportTask.status == "success",
            WeComExportTask.expire_time.is_not(None),
            WeComExportTask.expire_time <= now,
        )
    ).scalars().all()
    cleaned = 0
    for task in rows:
        if task.file_path:
            _cleanup_file(Path(task.file_path))
        task.status = "expired"
        task.file_path = None
        cleaned += 1
    if cleaned:
        db.commit()
        logger.info("导出文件过期清理：%s 条", cleaned)
    return cleaned


def recover_crashed(db: Session) -> int:
    """启动期恢复：进程重启后残留 running/pending 的任务置 failed。

    与同步任务 recover_crashed_tasks 同口径——否则前端会永远看到「执行中」。

    **不过滤 deleted**（2026-12-08 修正）：软删只代表「用户不想再看到这条记录」，
    不代表任务还在跑。进程已重启，旧任务必然已死，按 deleted==0 过滤会让软删的
    僵死记录永久停在 running（线上实证 id=1/6/11 存活 6 小时以上）。状态收敛与
    可见性是两件事，可见性由列表/日志页的 deleted==0 过滤负责。
    """
    rows = db.execute(
        select(WeComExportTask).where(
            WeComExportTask.status.in_(("running", "pending")),
        )
    ).scalars().all()
    for task in rows:
        task.status = "failed"
        task.error_msg = "服务重启导致导出中断，请重新提交"
        task.end_time = datetime.now()
        if task.start_time is not None:
            try:
                task.duration_ms = int(
                    (task.end_time - task.start_time).total_seconds() * 1000
                )
            except (TypeError, ValueError):
                task.duration_ms = None
        task.result_summary = "失败：服务重启导致导出中断"
    if rows:
        db.commit()
        logger.warning("启动期恢复：%s 个中断的导出任务已置 failed", len(rows))
    return len(rows)


def reap_stale_tasks(
    db: Session,
    now: Optional[datetime] = None,
    stale_minutes: Optional[int] = None,
) -> int:
    """运行期僵死回收：把长时间停在 running/pending 的任务置 failed。

    背景（2026-12-08 线上实证）：`recover_crashed` 只在服务启动时跑一次，运行期
    卡住的任务（进程被 kill、线程异常、spawn 子进程失败导致父任务挂起）会**永久**
    显示「生成中」，只能靠重启恢复。发布验证时就留下过 2 条这样的记录。

    判定口径：以 start_time 为准（pending 未开始则退回 create_time），超过
    `stale_minutes` 仍无终态即判僵死。阈值默认 30 分钟，相对实测最大导出耗时
    （43 万行 12.4s）有 30 倍以上余量，不会误杀正常任务。

    与 recover_crashed 的差异：后者无条件回收（进程已重启，旧任务必然已死），
    本函数按时间阈值回收（进程仍在跑，必须避免误杀在途任务）。

    **不过滤 deleted**（2026-12-08 修正）：与 recover_crashed 同因——软删任务同样
    会卡死，且卡死状态对运维查库/后续「显示已删除」视图是脏数据。软删任务若其实
    仍在跑，回收后 `_run_task` 收尾时会 refresh 到 deleted==1 并走「产物丢弃」分支，
    两边都只写终态，幂等无冲突。
    """
    now = now or datetime.now()
    minutes = STALE_MINUTES if stale_minutes is None else max(1, int(stale_minutes))
    deadline = now - timedelta(minutes=minutes)
    rows = db.execute(
        select(WeComExportTask).where(
            WeComExportTask.status.in_(("running", "pending")),
            # start_time 有值按 start_time 判；pending 未开始则按 create_time 判
            or_(
                and_(
                    WeComExportTask.start_time.is_not(None),
                    WeComExportTask.start_time <= deadline,
                ),
                and_(
                    WeComExportTask.start_time.is_(None),
                    WeComExportTask.create_time.is_not(None),
                    WeComExportTask.create_time <= deadline,
                ),
            ),
        )
    ).scalars().all()
    for task in rows:
        task.status = "failed"
        task.error_msg = (
            f"导出中断：超过 {minutes} 分钟未完成（任务超时），请重新提交"
        )
        task.end_time = now
        base = task.start_time or task.create_time
        try:
            task.duration_ms = int((now - base).total_seconds() * 1000) if base else None
        except (TypeError, ValueError):
            task.duration_ms = None
        task.result_summary = f"失败：超过 {minutes} 分钟未完成（任务超时）"
        # 僵死任务不会有可用产物，兜底清掉半成品文件，避免占盘
        # 注意：file_size 是 NOT NULL 列（default 0），只能置 0 不能置 None
        if task.file_path:
            _cleanup_file(Path(task.file_path))
            task.file_path = None
            task.file_size = 0
    if rows:
        db.commit()
        logger.warning(
            "运行期僵死回收：%s 个超时导出任务已置 failed（阈值 %s 分钟）",
            len(rows),
            minutes,
        )
    return len(rows)


def register_cleanup_job(scheduler) -> None:
    """注册导出文件过期清理定时任务（每日 03:30，避开同步任务高峰）。"""
    try:
        scheduler.remove_job("export_cleanup")
    except Exception:  # noqa: BLE001  首次注册无此 job
        pass

    def _run() -> None:
        try:
            with SessionLocal() as db:
                cleanup_expired(db)
        except Exception:  # noqa: BLE001
            logger.exception("导出文件过期清理失败")

    scheduler.add_job(
        _run, trigger="cron", hour=3, minute=30,
        id="export_cleanup", name="导出文件过期清理（每日 03:30）",
    )


def register_stale_reap_job(scheduler) -> None:
    """注册运行期僵死回收任务（每 10 分钟）。

    与「每日 03:30 过期清理」并列：那个清文件，这个清卡住的状态。
    间隔取 10 分钟而非更密——回收本身不紧急，且避免无谓的 DB 扫描。
    """
    try:
        scheduler.remove_job("export_stale_reap")
    except Exception:  # noqa: BLE001  首次注册无此 job
        pass

    def _run() -> None:
        try:
            with SessionLocal() as db:
                reap_stale_tasks(db)
        except Exception:  # noqa: BLE001
            logger.exception("导出任务僵死回收失败")

    scheduler.add_job(
        _run, trigger="interval", minutes=10,
        id="export_stale_reap",
        name=f"导出任务僵死回收（每 10 分钟，阈值 {STALE_MINUTES} 分钟）",
    )


# ---------------------------------------------------------------------------
# 游标分批工具（导出器共用）
# ---------------------------------------------------------------------------
def keyset_batches(
    db: Session,
    stmt: Select,
    *,
    id_column,
    batch_size: int,
    order_desc: bool = True,
) -> Iterator[List[Any]]:
    """按主键游标分批取 ORM 行（禁止 OFFSET 深翻页）。

    62 万行导出若用 OFFSET，MySQL 需扫过并丢弃前 N 行，单批耗时随进度线性劣化，
    整体呈 O(n²)。游标（``WHERE id < last_id ORDER BY id DESC LIMIT n``）走主键
    索引，每批恒定毫秒级。

    - stmt：已带全部筛选条件的 ``select(Model)``，**不含排序/分页**
    - id_column：游标列（一般是模型主键）
    - order_desc：True 倒序（默认，与列表「最新在前」观感一致）
    """
    last_id: Optional[int] = None
    while True:
        q = stmt
        if last_id is not None:
            q = q.where(id_column < last_id if order_desc else id_column > last_id)
        q = q.order_by(id_column.desc() if order_desc else id_column.asc()).limit(batch_size)
        rows = list(db.execute(q).scalars().all())
        if not rows:
            break
        yield rows
        last_id = rows[-1].id
        if len(rows) < batch_size:
            break
