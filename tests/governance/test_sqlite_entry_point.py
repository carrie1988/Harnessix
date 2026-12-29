"""任务、对话与审批都存在 PostgreSQL 中，产品自己只在登记过的地方使用 SQLite。"""

import re
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "src/harnessix"
# 使用 SQLite 的文件与原因。
_ALLOWED = {"product_runtime/cli.py": "保存每次启动使用的配置，供日后核对"}


def test_sqlite_is_used_only_where_registered() -> None:
    used = {
        path.relative_to(SOURCE).as_posix()
        for path in SOURCE.rglob("*.py")
        if re.search(r"\bsqlite3\b", path.read_text(encoding="utf-8"))
    }
    assert used == set(_ALLOWED)
