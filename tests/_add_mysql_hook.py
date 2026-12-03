#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量为 QA 测试脚本添加 MySQL 回归钩子。

用法：python tests/_add_mysql_hook.py

行为：
  1. 在 PROJECT_DIR = ... 之前插入 import tests._qa_db_hook
  2. 将 os.environ["DATABASE_URL"] = "sqlite:///..." 改为
     os.environ.setdefault("DATABASE_URL", "sqlite:///...")
  3. 将 start_server 中硬编码的 DATABASE_URL 改为尊重 env 的版本

默认 sqlite 行为完全保留（SCRM_TEST_DATABASE_URL 未设置时一切照旧）。
"""
import re
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent

HOOK_LINE = "import tests._qa_db_hook  # noqa: F401  MySQL 回归钩子（见 _qa_db_hook.py）\n"

def patch_file(path: Path) -> bool:
    """为单个测试文件添加钩子。返回是否有修改。"""
    content = path.read_text(encoding="utf-8")
    original = content

    # 1. 在 sys.path.insert(0, str(PROJECT_DIR)) 之后插入钩子
    #    （必须先 sys.path.insert，否则找不到 tests 包）
    if "import tests._qa_db_hook" not in content:
        pattern = r"(sys\.path\.insert\(0, str\(PROJECT_DIR\)\)\n)"
        if re.search(pattern, content):
            content = re.sub(pattern, r"\1" + HOOK_LINE, content, count=1)
        else:
            print(f"  [WARN] {path.name}: 未找到 sys.path.insert 行，跳过钩子插入")

    # 2. 修改顶部 os.environ["DATABASE_URL"] = "sqlite:///..."
    #    改为 setdefault
    content = re.sub(
        r'os\.environ\["DATABASE_URL"\] = ("sqlite:///" \+ TEST_DB\.as_posix\(\))',
        r'os.environ.setdefault("DATABASE_URL", \1)',
        content,
    )
    content = re.sub(
        r'os\.environ\["DATABASE_URL"\] = ("sqlite:///" \+ TEST_DB_LEGACY\.as_posix\(\))',
        r'os.environ.setdefault("DATABASE_URL", \1)',
        content,
    )

    # 3. 修改 start_server 中 env dict 的 DATABASE_URL
    #    将 "DATABASE_URL": f"sqlite:///{TEST_DB.as_posix()}",
    #    改为 "DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{TEST_DB.as_posix()}",
    content = re.sub(
        r'"DATABASE_URL": f"sqlite:///\{TEST_DB\.as_posix\(\)\}"',
        r'"DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{TEST_DB.as_posix()}"',
        content,
    )
    content = re.sub(
        r'"DATABASE_URL": f"sqlite:///\{db_path\.as_posix\(\)\}"',
        r'"DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{db_path.as_posix()}"',
        content,
    )
    content = re.sub(
        r'"DATABASE_URL": f"sqlite:///\{TEST_DB_LEGACY\.as_posix\(\)\}"',
        r'"DATABASE_URL": os.environ.get("DATABASE_URL") or f"sqlite:///{TEST_DB_LEGACY.as_posix()}"',
        content,
    )

    if content != original:
        path.write_text(content, encoding="utf-8")
        return True
    return False


def main():
    test_files = sorted(TESTS_DIR.glob("test_*.py")) + [TESTS_DIR / "qa_w7_round2_spot.py"]
    modified = []
    for f in test_files:
        if not f.exists():
            continue
        if patch_file(f):
            modified.append(f.name)
            print(f"  [OK] {f.name}")
        else:
            print(f"  [SKIP] {f.name} (无需修改)")
    print(f"\n共修改 {len(modified)} 个文件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
