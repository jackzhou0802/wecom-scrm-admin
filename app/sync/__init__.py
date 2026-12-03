# -*- coding: utf-8 -*-
"""同步引擎模块（W1 起承接通讯录/客户/群等同步任务）。

模块边界按「可拆分为独立 worker 进程」设计（评估报告 R1）：
- runner.py     触发器与后台执行壳（当前与 api 同进程，未来可平移到 worker 进程）
- contacts.py   通讯录全量同步流程（同步引擎设计 §3.1）
- retry.py      指数退避重试（同步引擎设计 §4.2）
- scheduler.py  APScheduler 定时任务注册点（挂载点，后续 W 包接入）

对外入口：`from app.sync import sync_runner`
"""
from app.sync.contacts import run_contacts_sync  # noqa: F401
from app.sync.retry import call_with_retry  # noqa: F401
from app.sync.runner import SyncRunner, sync_runner  # noqa: F401
