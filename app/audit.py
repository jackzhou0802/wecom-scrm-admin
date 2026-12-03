# -*- coding: utf-8 -*-
"""操作审计埋点（V1.0 M3，feat/v1-dashboard-audit）。

写 wecom_audit_log（数据访问侧审计），与三套既有日志严格分离：
- system_auth_log：鉴权侧审计（登录/登出/用户管理写操作，app/routers/users.py::_audit）
- wecom_member_oper_log：企微成员外部操作日志（N1，企微侧行为）
- wecom_config_audit：企微接入配置轮换审计（W1 专用）

埋点口径（V1.0 实施计划 M3-1）：
- view    敏感详情页加载**成功后**记（404 防探测/越权路径不记 view）
- export  导出接口返回前记（导出动作自身也进台账，见 app/routers/audit.py::export_audit_logs）
- deny    require_perm 权限拒绝时记（app/rbac.py 内延迟导入本模块，防循环依赖）
- trigger 手动触发暂未埋点（模型 action 字段预留，后续补）

原则：审计是旁路——独立 SessionLocal 立即提交、失败仅告警绝不打断业务链路
（GET 详情路由不 commit 请求会话，审计行若挂在请求会话上会被回滚丢弃，
因此必须独立会话落库）。
"""
import logging
from typing import Optional

from app.db import SessionLocal
from app.models import WeComAuditLog

logger = logging.getLogger("wecom.audit")

# 合法动作类型（与 wecom_audit_log.action 注释一致；写入时截断校验）
ACTIONS = ("view", "export", "deny", "trigger")


def client_ip_of(request) -> Optional[str]:
    """取客户端 IP：优先 X-Forwarded-For 首跳（nginx 反代），回退直连地址。"""
    if request is None:
        return None
    xff = request.headers.get("x-forwarded-for")
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first[:64]
    client = getattr(request, "client", None)
    return (client.host if client else None)


def record_audit(
    action: str,
    *,
    user_id: int,
    username: str,
    target: Optional[str] = None,
    scope: Optional[str] = None,
    ip: Optional[str] = None,
    ua: Optional[str] = None,
    remark: Optional[str] = None,
) -> Optional[int]:
    """追加一条审计记录（独立会话立即提交；失败仅告警，绝不打断业务链路）。

    返回审计行 id（失败返回 None）；字段一律按列宽截断，超长不报错。
    """
    try:
        with SessionLocal() as db:
            row = WeComAuditLog(
                user_id=int(user_id or 0),
                username=(username or "")[:64],
                action=(action or "")[:32],
                target=(target[:64] if target else None),
                scope=(scope[:255] if scope else None),
                client_ip=(ip[:64] if ip else None),
                user_agent=(ua[:255] if ua else None),
                remark=(remark[:255] if remark else None),
            )
            db.add(row)
            db.commit()
            return row.id
    except Exception:  # noqa: BLE001 —— 审计旁路：任何异常都不影响业务
        logger.exception("审计写入失败（已忽略，action=%s target=%s)", action, target)
        return None


def log_access(
    request,
    login,
    action: str,
    target: str,
    *,
    scope: Optional[str] = None,
    remark: Optional[str] = None,
) -> Optional[int]:
    """路由内埋点便捷入口：从 Request/LoginUser 提取 IP/UA/操作人。

    login 按鸭子类型访问 user_id/username（不 import app.rbac，防止
    rbac → audit → rbac 循环导入；rbac 内延迟导入本模块）。
    """
    return record_audit(
        action,
        user_id=getattr(login, "user_id", 0) or 0,
        username=getattr(login, "username", "") or "",
        target=target,
        scope=scope,
        ip=client_ip_of(request),
        ua=(request.headers.get("user-agent") if request is not None else None),
        remark=remark,
    )
