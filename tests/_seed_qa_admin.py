#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""QA 库造一个 admin 账号（仅测试库，幂等）。"""
import os
import sys

sys.path.insert(0, "/tmp/msd_qa/wecom-admin-export")

DSN = "mysql+pymysql://wecom_admin:f7e17aa630f6467bfd6fef4e9f307068@127.0.0.1:3306/wecom_admin_qa_roleperm?charset=utf8mb4"
os.environ["DATABASE_URL"] = DSN

from sqlalchemy import select  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import SystemUser  # noqa: E402
from app.security import hash_password  # noqa: E402

with SessionLocal() as db:
    u = db.execute(
        select(SystemUser).where(SystemUser.username == "qa_admin")
    ).scalar_one_or_none()
    if u is None:
        u = SystemUser(
            username="qa_admin",
            password_hash=hash_password("Qa@20261208"),
            role="admin",
            status=1,
            deleted=0,
            remark="QA 导出中心冒烟账号",
        )
        db.add(u)
        db.commit()
        print(f"已创建 qa_admin id={u.id}")
    else:
        print(f"qa_admin 已存在 id={u.id}")
