"""移动过的模块只有一个位置：公共词汇在`harnessix.domain`，Thread模型与归约规则在`harnessix.thread`，
product_config的功能簇在各自的子包。"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

from tests.conftest import (
    LEGACY_MODULE_NAMES,
    LEGACY_PRODUCT_CONFIG_MODULES,
    LEGACY_THREAD_MODULES,
    LEGACY_VOCABULARY_MODULES,
)

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src"
_SCANNED_TREES = ("src", "tests", "scripts", "examples", "integrations", "packages")
_LEGACY_NAME = re.compile(
    "|".join(re.escape(name) + r"\b" for name in sorted(LEGACY_MODULE_NAMES, key=len, reverse=True))
)
# 旧名只允许出现在：别名表本身、本测试、以及针对旧版本源码运行的程序文本。
_ALLOWED = {
    "tests/conftest.py",
    "tests/governance/test_vocabulary_layer.py",
    "tests/trusted_actions/test_custom_success_legacy_binary.py",
}


def _module_file(name: str) -> Path:
    return SOURCE / (name.replace(".", "/") + ".py")


def test_current_code_uses_only_the_new_module_names() -> None:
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


def test_every_moved_module_exists_only_at_its_new_location() -> None:
    assert len(LEGACY_VOCABULARY_MODULES) == 7 and len(LEGACY_PRODUCT_CONFIG_MODULES) == 23
    assert len(LEGACY_THREAD_MODULES) == 14
    for legacy, current in LEGACY_MODULE_NAMES.items():
        assert not _module_file(legacy).exists(), legacy
        assert _module_file(current).is_file(), current


def test_frozen_historical_sources_still_resolve_the_old_names_in_tests() -> None:
    for legacy, current in LEGACY_MODULE_NAMES.items():
        try:
            module = importlib.import_module(current)
        except (ImportError, AttributeError):
            # 只在其他平台可导入的实现没有别名：缺少平台依赖时抛ImportError，模块级代码读取本平台
            # 没有的常量时抛AttributeError（例如POSIX实现在Windows上读取`os.O_DIRECTORY`）。
            continue
        assert importlib.import_module(legacy) is module
