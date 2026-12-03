#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把已插入的 import tests._qa_db_hook 从 PROJECT_DIR 之前移动到 sys.path.insert 之后。"""
import re
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
HOOK = "import tests._qa_db_hook"

def fix_file(path: Path) -> bool:
    content = path.read_text(encoding="utf-8")
    original = content

    # 找到钩子行（可能在 PROJECT_DIR 之前）
    # 模式：钩子行 + 空行/非空行 + PROJECT_DIR = ... \n sys.path.insert(...)
    pattern = (
        r"import tests\._qa_db_hook[^\n]*\n"
        r"(PROJECT_DIR = Path\(__file__\)\.resolve\(\)\.parent\.parent\n"
        r"sys\.path\.insert\(0, str\(PROJECT_DIR\)\)\n)"
    )
    replacement = r"\1import tests._qa_db_hook  # noqa: F401,E402  MySQL 回归钩子（见 _qa_db_hook.py）\n"

    new_content = re.sub(pattern, replacement, content, count=1)

    if new_content != original:
        path.write_text(new_content, encoding="utf-8")
        return True
    return False


def main():
    test_files = sorted(TESTS_DIR.glob("test_*.py"))
    modified = []
    for f in test_files:
        if fix_file(f):
            modified.append(f.name)
            print(f"  [FIXED] {f.name}")
    print(f"\n共修正 {len(modified)} 个文件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
