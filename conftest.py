# -*- coding: utf-8 -*-
"""pytest 根 conftest：把项目根加入 sys.path。

2026-12-08 建立。背景：tests/ 下的脚本普遍 `import tests._qa_db_hook` 并 `import app.*`，
若项目根不在 sys.path 里会 ModuleNotFoundError。脚本式 runner 各自在文件顶部做了
sys.path.insert，pytest 收集时没有这层保障，故在此统一注入。
"""
import os
import sys

_PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)
