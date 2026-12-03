# -*- coding: utf-8 -*-
"""报表订阅服务（V1.2-3 FR-REPORT-001：定时邮件报表）。

职责：
- build_daily_kpi_html：T-1 全司 KPI 日报 HTML（口径复用既有统计，不新增口径）：
  ①KPI 快照 5 项（app/sync/kpi_snapshot.py 同源，快照缺失时直查兜底）
  ②离职继承待分配总量（transfers.pending 同口径：离职成员/待继承客户/待继承群）
- send_report：SMTP 发送（env SCRM_SMTP_HOST/PORT/USER/PASSWORD/FROM；
  未配置 host → failed「SMTP 未配置」）；密码明文只进连接、不落日志
- run_due_subscriptions：到期扫描（15 分钟 cron job 共用）——
  enabled=1 且 schedule 命中今天（weekly 仅周一）且 last_run_time 早于当日
  schedule 时刻 → 发送并回写 last_run_*；重复扫描不重发（幂等）

安全约束：收件人/SMTP 密码不落日志；失败原因截断 255 字。
"""
import logging
import os
import smtplib
from datetime import date, datetime, timedelta
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import List, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    WeComCustomerFollow,
    WeComGroupChat,
    WeComKpiSnapshot,
    WeComMember,
    WeComReportSubscription,
)

logger = logging.getLogger("wecom.reports")

REPORT_JOB_ID = "report_subscription"
REPORT_SCAN_INTERVAL_MINUTES = int(os.getenv("SCRM_REPORT_SCAN_MINUTES", "15"))

SMTP_HOST = os.getenv("SCRM_SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SCRM_SMTP_PORT", "465"))
SMTP_USER = os.getenv("SCRM_SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SCRM_SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SCRM_SMTP_FROM", "") or SMTP_USER


def parse_recipients(raw: str) -> List[str]:
    """收件箱列表：逗号/分号/空白分隔，去重去空，保序。"""
    import re

    parts = [p.strip() for p in re.split(r"[,;，；\s]+", raw or "") if p.strip()]
    seen, out = set(), []
    for p in parts:
        if p not in seen and "@" in p:
            seen.add(p)
            out.append(p)
    return out


# ---------------------------------------------------------------------------
# 日报内容（口径复用，不新增口径）
# ---------------------------------------------------------------------------
def _kpi_row(db: Session, snapshot_date: date) -> dict:
    """T-1 KPI：优先读快照表全司行（store_dept_id=0，metric 编码同
    kpi_snapshot.METRIC_LABELS），缺失时按同款口径直查兜底。"""
    rows = db.execute(
        select(WeComKpiSnapshot.metric, WeComKpiSnapshot.value)
        .where(WeComKpiSnapshot.stat_date == snapshot_date,
               WeComKpiSnapshot.store_dept_id == 0)
    ).all()
    m = {k: int(v or 0) for k, v in rows}
    if m:
        return {
            "customer_total": m.get("customer_dedup", 0),
            "follow_total": m.get("follow_relation", 0),
            "group_total": m.get("group_dedup", 0),
            "member_covered": m.get("member_covered", 0),
            "new_contact": None,  # 快照无日新增，下方 stat_daily 补
            "loss": m.get("loss_daily", 0),
        }
    # 兜底直查（快照 job 未跑/缺失；口径同 kpi_snapshot._metric_values）
    from app.models import WeComCustomerFollow, WeComGroupChat, WeComStatDaily

    customer_subq = (
        select(WeComCustomerFollow.customer_id)
        .where(WeComCustomerFollow.status == 1).distinct().subquery()
    )
    customer_total = int(db.execute(
        select(func.count()).select_from(customer_subq)).scalar() or 0)
    follow_total = int(db.execute(
        select(func.count()).select_from(WeComCustomerFollow)
        .where(WeComCustomerFollow.status == 1)).scalar() or 0)
    group_total = int(db.execute(
        select(func.count()).select_from(WeComGroupChat)
        .where(WeComGroupChat.status == 1)).scalar() or 0)
    new_cnt = int(db.execute(
        select(func.coalesce(func.sum(WeComStatDaily.new_contact_cnt), 0))
        .where(WeComStatDaily.stat_date == snapshot_date)).scalar() or 0)
    loss_cnt = int(db.execute(
        select(func.coalesce(func.sum(WeComStatDaily.negative_feedback_cnt), 0))
        .where(WeComStatDaily.stat_date == snapshot_date)).scalar() or 0)
    return {
        "customer_total": customer_total, "follow_total": follow_total,
        "group_total": group_total, "member_covered": None,
        "new_contact": new_cnt, "loss": loss_cnt,
    }


def _pending_transfer_total(db: Session) -> dict:
    """离职继承待分配总量（transfers.pending 同口径）。"""
    resigned = db.execute(
        select(WeComMember.wecom_userid).where(
            WeComMember.status == 0, WeComMember.deleted == 0)
    ).scalars().all()
    uids = [u for u in resigned]
    if not uids:
        return {"resigned": 0, "customers": 0, "groups": 0}
    cust = int(db.execute(
        select(func.count()).select_from(WeComCustomerFollow).where(
            WeComCustomerFollow.wecom_userid.in_(uids),
            WeComCustomerFollow.status == 1,
            WeComCustomerFollow.deleted == 0)).scalar() or 0)
    grp = int(db.execute(
        select(func.count()).select_from(WeComGroupChat).where(
            WeComGroupChat.owner.in_(uids),
            WeComGroupChat.status == 1,
            WeComGroupChat.deleted == 0)).scalar() or 0)
    return {"resigned": len(uids), "customers": cust, "groups": grp}


def build_daily_kpi_html(db: Session, report_date: Optional[date] = None) -> str:
    """T-1 KPI 日报 HTML（B 端风格内联样式，无外链资源，邮件客户端兼容）。"""
    from app.models import WeComStatDaily

    d = report_date or (date.today() - timedelta(days=1))
    kpi = _kpi_row(db, d)
    new_cnt = kpi.get("new_contact")
    if new_cnt is None:  # 快照路径无日新增 → stat_daily 直查（同 stats 口径）
        new_cnt = int(db.execute(
            select(func.coalesce(func.sum(WeComStatDaily.new_contact_cnt), 0))
            .where(WeComStatDaily.stat_date == d)).scalar() or 0)
    loss = kpi.get("loss") or 0
    if not loss:  # 快照 loss_daily=0 与直查等价；兜底路径已直查，此处统一显示
        loss = int(db.execute(
            select(func.coalesce(func.sum(WeComStatDaily.negative_feedback_cnt), 0))
            .where(WeComStatDaily.stat_date == d)).scalar() or 0)
    pt = _pending_transfer_total(db)
    rows = [
        ("客户总数（去重）", f"{kpi.get('customer_total', 0):,}"),
        ("跟进关系数", f"{kpi.get('follow_total', 0):,}"),
        ("去重客户群数", f"{kpi.get('group_total', 0) or 0:,}"),
        (f"{d} 新增客户", f"{new_cnt:,}"),
        (f"{d} 流失（删除/拉黑）", f"{loss:,}"),
        ("离职成员 / 待继承客户 / 待继承群",
         f"{pt['resigned']} / {pt['customers']} / {pt['groups']}"),
    ]
    tr = "".join(
        f"<tr><td style='padding:8px 12px;border-bottom:1px solid #eee;'>{k}</td>"
        f"<td style='padding:8px 12px;border-bottom:1px solid #eee;text-align:right;"
        f"font-weight:600;'>{v}</td></tr>"
        for k, v in rows
    )
    return (
        "<div style='font-family:-apple-system,Segoe UI,Microsoft YaHei,sans-serif;"
        "max-width:560px;margin:0 auto;color:#333;'>"
        "<h2 style='font-size:18px;border-bottom:2px solid #0E7490;padding-bottom:8px;'>"
        "企微 SCRM 运营日报（T-1）</h2>"
        f"<p style='color:#666;font-size:13px;'>数据日期：{d.isoformat()}（企业微信次日出数口径）；"
        "详细看板以系统内「数据统计 / 首页」为准。</p>"
        f"<table style='border-collapse:collapse;width:100%;font-size:14px;'>{tr}</table>"
        "<p style='color:#999;font-size:12px;margin-top:16px;'>"
        "本邮件由企微 SCRM 监控台报表订阅自动发送。</p></div>"
    )


# ---------------------------------------------------------------------------
# 发送与到期扫描
# ---------------------------------------------------------------------------
def send_report(recipients: List[str], html: str, subject: str) -> tuple:
    """SMTP 发送。返回 (success, msg)；msg 不含密码/完整收件人列表。"""
    if not SMTP_HOST:
        return False, "SMTP 未配置（env SCRM_SMTP_HOST 缺失），邮件未发送"
    if not recipients:
        return False, "收件人列表为空"
    try:
        msg = MIMEText(html, "html", "utf-8")
        msg["Subject"] = Header(subject, "utf-8")
        msg["From"] = formataddr((str(Header("企微 SCRM 监控台", "utf-8")), SMTP_FROM))
        msg["To"] = ", ".join(recipients)
        if SMTP_PORT == 465:
            server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15)
        else:
            server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15)
        try:
            if SMTP_USER:
                server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SMTP_FROM, recipients, msg.as_string())
        finally:
            server.quit()
        return True, f"已发送至 {len(recipients)} 个收件箱"
    except Exception as exc:  # noqa: BLE001  发送失败如实回写（截断 255）
        logger.warning("报表邮件发送失败：%s", exc)
        return False, f"发送失败：{str(exc)[:200]}"


def run_due_subscriptions(db: Session, now: Optional[datetime] = None) -> dict:
    """到期扫描（幂等）：发送命中时刻的启用订阅并回写 last_run_*。"""
    now = now or datetime.now()
    today = now.date()
    subs = db.execute(
        select(WeComReportSubscription).where(
            WeComReportSubscription.deleted == 0,
            WeComReportSubscription.enabled == 1,
        )
    ).scalars().all()
    sent, failed, skipped = 0, 0, 0
    for sub in subs:
        # 周期命中：daily 恒真；weekly 仅周一
        if sub.schedule_type == "weekly" and today.weekday() != 0:
            skipped += 1
            continue
        due_at = datetime.combine(today, datetime.min.time()).replace(
            hour=int(sub.schedule_hour), minute=int(sub.schedule_minute))
        if now < due_at:
            skipped += 1
            continue
        # 幂等：今天 schedule 时刻后已发过（成功或失败均不重发当日）
        if sub.last_run_time is not None and sub.last_run_time >= due_at:
            skipped += 1
            continue
        html = build_daily_kpi_html(db, report_date=today - timedelta(days=1))
        subject = f"企微 SCRM 运营日报（{today - timedelta(days=1)}）"
        ok, msg = send_report(parse_recipients(sub.recipients), html, subject)
        sub.last_run_time = now
        sub.last_run_status = "success" if ok else "failed"
        sub.last_run_msg = msg[:255]
        db.add(sub)
        sent += 1 if ok else 0
        failed += 0 if ok else 1
    if sent or failed:
        db.commit()
    return {"sent": sent, "failed": failed, "skipped": skipped}
