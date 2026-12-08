# -*- coding: utf-8 -*-
"""异步导出中心（feat/async-export-center，2026-12-08）。

模块划分：
- ``engine``：任务生命周期、线程池执行、流式写盘、进度回写、清理与崩溃恢复
- ``exporters``：各导出类型实现（客户/流失明细/成员排行/群主排行/操作明细/朋友圈日报）

导入本包即完成导出器注册（见 ``exporters`` 模块末尾）。
"""
from app.exports import engine  # noqa: F401
from app.exports import exporters  # noqa: F401  导入即注册导出器

__all__ = ["engine", "exporters"]
