"""已经删除的包不再出现，代码也不再使用它们的名字。

自研的执行内核由 dcode 与 AgentWeft 取代（ADR 0214）。旧包没有保留别名；重新出现同名的包，说明有人在
重写已经由上游提供的能力。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# `benchmarks/swebench` 保存历次评测当时使用的脚本，属于历史证据，不检查。
_SCANNED_TREES = (
    "src",
    "tests",
    "scripts",
    "benchmarks/engineering",
    "benchmarks/multilingual",
    "integrations",
    "packages",
)
# 旧名只允许出现在本测试的清单里。
_ALLOWED = {"tests/governance/test_vocabulary_layer.py"}

RETIRED_PACKAGES = (
    "agent",
    "artifacts",
    "context",
    "delivery",
    "execution",
    "mcp",
    "observability",
    "patches",
    "processes",
    "product_actions",
    "secrets",
    "session",
    "skills",
    "thread",
    "tools",
    "trusted_actions",
    "workspace",
)


def test_retired_packages_do_not_come_back() -> None:
    source = ROOT / "src" / "harnessix"
    assert [name for name in RETIRED_PACKAGES if [*(source / name).glob("*.py")]] == []


def test_current_code_does_not_name_retired_packages() -> None:
    # 模块名后面是成员名或 `import`；`harnessix.mcp-config/v1` 这类格式名不算。
    retired = re.compile(rf"\bharnessix\.(?:{'|'.join(RETIRED_PACKAGES)})(?=\.\w| import)")
    offenders = [
        name
        for tree in _SCANNED_TREES
        for path in sorted((ROOT / tree).rglob("*.py"))
        # fixtures 目录保存逐字节冻结的历史原件，不随当前布局改写。
        if "__pycache__" not in path.parts and "fixtures" not in path.parts
        if (name := path.relative_to(ROOT).as_posix()) not in _ALLOWED
        if retired.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
