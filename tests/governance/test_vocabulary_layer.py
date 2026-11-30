"""移动过的模块只有一个位置：公共词汇在`harnessix.domain`，Thread模型与归约规则在`harnessix.thread`，
product_config的功能簇在各自的子包。旧模块名不保留别名，导入旧名直接失败。"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src"
_SCANNED_TREES = ("src", "tests", "scripts", "examples", "integrations", "packages")
# 旧名只允许出现在本测试的映射表里。
_ALLOWED = {"tests/governance/test_vocabulary_layer.py"}

# 公共词汇由内核包移入`harnessix.domain`（ADR 0193）：旧名 → 新名。
MOVED_VOCABULARY_MODULES = {
    f"harnessix.agent.{name}": f"harnessix.domain.{name}"
    for name in ("errors", "cancellation", "ids", "usage", "billing", "publication", "host_stall")
}
# product_config里收进子包的模块（ADR 0195）：旧名是`<子包>_<成员>`，新名是`<子包>.<成员>`。
# 旧名与新子包同名的五个入口模块（如session_key）不在表内。
_PRODUCT_CONFIG_SUBPACKAGES = {
    "preflight": {
        "actions": "actions",
        "configuration": "configuration",
        "environment": "environment",
        "support": "support",
    },
    "session_key": {
        "codec": "codec",
        "dpapi": "dpapi",
        "posix": "posix",
        "store": "loader",
        "windows": "windows",
        "windows_files": "windows_files",
        "windows_security": "windows_security",
    },
    "state_backup": {
        "cli": "cli",
        "contracts": "contracts",
        "files": "files",
        "records": "records",
        "validation": "validation",
        "windows": "windows",
    },
    "state_owner": {"posix": "posix", "windows": "windows"},
    "state_restore": {
        "contracts": "contracts",
        "flow": "flow",
        "journal": "journal",
        "prepare": "prepare",
    },
}
MOVED_PRODUCT_CONFIG_MODULES = {
    f"harnessix.product_config.{package}_{old}": f"harnessix.product_config.{package}.{member}"
    for package, members in _PRODUCT_CONFIG_SUBPACKAGES.items()
    for old, member in members.items()
}
# Thread的状态模型与归约规则由内核包移入`harnessix.thread`（ADR 0198）；两个模块同时改了名。
MOVED_THREAD_MODULES = {
    "harnessix.agent.models": "harnessix.thread.models",
    "harnessix.agent.event_compatibility": "harnessix.thread.event_compatibility",
    "harnessix.agent.reducer": "harnessix.thread.reducer",
    "harnessix.agent.reducer_support": "harnessix.thread.reducer_support",
    "harnessix.agent.item_reducer": "harnessix.thread.item_reducer",
    "harnessix.agent.turn_reducer": "harnessix.thread.turn_reducer",
    "harnessix.agent.compaction_reducer": "harnessix.thread.compaction_reducer",
    "harnessix.agent.trusted_action_reducer": "harnessix.thread.trusted_action_reducer",
    "harnessix.agent.attempt_accounting": "harnessix.thread.attempt_accounting",
    "harnessix.agent.batch_patching": "harnessix.thread.patch_batch_effects",
    "harnessix.agent.approvals": "harnessix.thread.approvals",
    "harnessix.agent.lifecycle": "harnessix.thread.lifecycle",
    "harnessix.agent.execution": "harnessix.thread.execution_scope",
    "harnessix.agent.tool_rejections": "harnessix.thread.tool_rejections",
    "harnessix.agent.trusted_action_contracts": "harnessix.thread.trusted_action_contracts",
}


def _module_file(name: str) -> Path:
    return SOURCE / (name.replace(".", "/") + ".py")


def test_current_code_uses_only_the_new_module_names() -> None:
    old_names = (*MOVED_VOCABULARY_MODULES, *MOVED_PRODUCT_CONFIG_MODULES, *MOVED_THREAD_MODULES)
    old_name = re.compile(
        "|".join(re.escape(name) + r"\b" for name in sorted(old_names, key=len, reverse=True))
    )
    offenders = []
    for tree in _SCANNED_TREES:
        for path in sorted((ROOT / tree).rglob("*.py")):
            name = path.relative_to(ROOT).as_posix()
            # fixtures目录保存逐字节冻结的历史原件，不随当前布局改写。
            if "__pycache__" in path.parts or "fixtures" in path.parts or name in _ALLOWED:
                continue
            if old_name.search(path.read_text(encoding="utf-8")):
                offenders.append(name)
    assert offenders == []


def test_every_moved_module_exists_only_at_its_new_location() -> None:
    assert len(MOVED_VOCABULARY_MODULES) == 7 and len(MOVED_PRODUCT_CONFIG_MODULES) == 23
    assert len(MOVED_THREAD_MODULES) == 15
    for moved in (MOVED_VOCABULARY_MODULES, MOVED_PRODUCT_CONFIG_MODULES, MOVED_THREAD_MODULES):
        for old, current in moved.items():
            assert not _module_file(old).exists(), old
            assert _module_file(current).is_file(), current
