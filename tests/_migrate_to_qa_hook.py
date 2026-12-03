#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量将测试脚本中的 sqlite3.connect 直写替换为 _qa_db_hook 抽象层。

用法：python tests/_migrate_to_qa_hook.py <file1> [file2 ...]

替换规则：
  1. sqlite3.connect(TEST_DB.as_posix()) → _qa_db_hook._get_connection()
  2. sqlite3.connect(f"file:{TEST_DB.as_posix()}?mode=ro", uri=True) → _qa_db_hook._get_connection()
  3. con.execute(sql, params) → _qa_db_hook.qa_query(sql, params) （只读场景）
     或 _qa_db_hook.qa_execute(sql, params) （写入场景）
  4. 自动在文件顶部添加 from tests._qa_db_hook import ...（若尚未导入）

注意：本脚本只做机械替换，替换后必须逐套件验证。
"""
import re
import sys
from pathlib import Path


def patch_file(path: Path) -> bool:
    content = path.read_text(encoding="utf-8")
    original = content

    # 确保 import 存在
    if "from tests._qa_db_hook import" not in content and "import tests._qa_db_hook" not in content:
        # 在 PROJECT_DIR 之后插入
        pattern = r"(sys\.path\.insert\(0, str\(PROJECT_DIR\)\)\n)"
        if re.search(pattern, content):
            content = re.sub(
                pattern,
                r"\1from tests._qa_db_hook import qa_execute, qa_query, qa_query_one, qa_scalar, qa_executemany, _get_connection\n",
                content,
                count=1,
            )
        else:
            print(f"  [WARN] {path.name}: 未找到 sys.path.insert，跳过 import 注入")

    # 替换 sqlite3.connect(...) 为 _get_connection()
    # 模式1: sqlite3.connect(TEST_DB.as_posix())
    content = re.sub(
        r"sqlite3\.connect\(TEST_DB\.as_posix\(\)\)",
        "_get_connection()",
        content,
    )
    # 模式2: sqlite3.connect(f"file:{TEST_DB.as_posix()}?mode=ro", uri=True)
    content = re.sub(
        r"sqlite3\.connect\(f\"file:\{TEST_DB\.as_posix\(\)\}\?mode=ro\",\s*uri=True\)",
        "_get_connection()",
        content,
    )
    # 模式3: sqlite3.connect(TEST_DB_LEGACY.as_posix())
    content = re.sub(
        r"sqlite3\.connect\(TEST_DB_LEGACY\.as_posix\(\)\)",
        "_get_connection()",
        content,
    )
    # 模式4: sqlite3.connect(f"file:{TEST_DB_LEGACY.as_posix()}?mode=ro", uri=True)
    content = re.sub(
        r"sqlite3\.connect\(f\"file:\{TEST_DB_LEGACY\.as_posix\(\)\}\?mode=ro\",\s*uri=True\)",
        "_get_connection()",
        content,
    )

    # 替换 con.execute(...) 为 qa_query / qa_execute
    # 这个需要人工判断读写，脚本只标记位置
    # 简单策略：SELECT/WITH → qa_query；INSERT/UPDATE/DELETE/CREATE/DROP/ALTER → qa_execute

    # 由于 con.execute 返回 cursor，而 qa_query 返回 list[tuple]，
    # 需要把 con.execute(...).fetchall() 改为 qa_query(...)
    # 把 con.execute(...).fetchone() 改为 qa_query_one(...)

    # 模式: con.execute(sql, params).fetchall()
    content = re.sub(
        r"(\w+)\.execute\(([^)]+)\)\.fetchall\(\)",
        r"qa_query(\2)",
        content,
    )
    # 模式: con.execute(sql).fetchall()
    content = re.sub(
        r"(\w+)\.execute\(([^)]+)\)\.fetchall\(\)",
        r"qa_query(\2)",
        content,
    )
    # 模式: con.execute(sql, params).fetchone()
    content = re.sub(
        r"(\w+)\.execute\(([^)]+)\)\.fetchone\(\)",
        r"qa_query_one(\2)",
        content,
    )
    # 模式: con.execute(sql).fetchone()
    content = re.sub(
        r"(\w+)\.execute\(([^)]+)\)\.fetchone\(\)",
        r"qa_query_one(\2)",
        content,
    )

    # 对于没有 .fetchall()/.fetchone() 的 con.execute，保留原样并标记
    # 这些通常是写入操作，需要人工确认

    if content != original:
        path.write_text(content, encoding="utf-8")
        return True
    return False


def main():
    if len(sys.argv) < 2:
        print("用法: python tests/_migrate_to_qa_hook.py <file1> [file2 ...]")
        return 1

    for arg in sys.argv[1:]:
        path = Path(arg)
        if not path.exists():
            print(f"  [SKIP] {path} 不存在")
            continue
        if patch_file(path):
            print(f"  [OK] {path.name}")
        else:
            print(f"  [SKIP] {path.name} (无需修改)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
