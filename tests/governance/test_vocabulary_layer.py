"""公共词汇（错误、取消、ID、用量、计费、公开保护端口等）只在`harnessix.domain`里定义和导入。"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

from tests.conftest import LEGACY_VOCABULARY_MODULES

ROOT = Path(__file__).resolve().parents[2]
_SCANNED_TREES = ("src", "tests", "scripts", "examples", "integrations", "packages")
_LEGACY_NAME = re.compile(
    r"\bharnessix\.agent\.(?:"
    + "|".join(name.rsplit(".", 1)[1] for name in LEGACY_VOCABULARY_MODULES)
    + r")\b"
)
# 旧名只允许出现在：别名表本身、本测试、以及针对旧版本源码运行的程序文本。
_ALLOWED = {
    "tests/conftest.py",
    "tests/governance/test_vocabulary_layer.py",
    "tests/trusted_actions/test_custom_success_legacy_binary.py",
}


def test_current_code_imports_the_vocabulary_from_domain_only() -> None:
    offenders = []
    for tree in _SCANNED_TREES:
        for path in sorted((ROOT / tree).rglob("*.py")):
            name = path.relative_to(ROOT).as_posix()
            # fixtures目录保存逐字节冻结的历史原件，不随当前布局改写。
            if "__pycache__" in path.parts or "fixtures" in path.parts or name in _ALLOWED:
                continue
            if _LEGACY_NAME.search(path.read_text(encoding="utf-8")):
                offenders.append(name)
    assert offenders == []


def test_the_kernel_package_no_longer_holds_the_vocabulary_modules() -> None:
    for legacy, current in LEGACY_VOCABULARY_MODULES.items():
        name = legacy.rsplit(".", 1)[1]
        assert not (ROOT / "src/harnessix/agent" / f"{name}.py").exists()
        assert (ROOT / "src/harnessix/domain" / f"{name}.py").is_file()
        assert current == f"harnessix.domain.{name}"


def test_frozen_historical_sources_still_resolve_the_old_names_in_tests() -> None:
    for legacy, current in LEGACY_VOCABULARY_MODULES.items():
        assert importlib.import_module(legacy) is importlib.import_module(current)
