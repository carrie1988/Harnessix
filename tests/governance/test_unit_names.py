"""单位命名门禁：`src/harnessix` 中不得出现语法上直接可见的单位错配。

规则与检查器见 `scripts/unit_name_check.py`：名字以 `_tokens` 结尾的不能接收 UTF-8 字节数、字符数或
字节/字符名字；以 `_bytes` 结尾的不能接收字符数；以 `_chars` 结尾的不能接收字节数。“接收”包括赋值、
关键字参数和字典字面量的字符串键。

只检查直接可见的写法：值经过函数调用、算术运算、`min`/`max` 或中间变量传递时不追踪（例如
`x_tokens = estimate_tokens(text)`、`x_tokens = a_bytes + 1` 都发现不了），名字没有单位后缀的
变量也不检查。这些情况仍由评审按命名规则判断。

已知的例外逐条登记，只减不增：新增错配、或登记的例外已经不存在，都会失败。

`KEPT_CONTRACT_FIELDS`：持久或公开的合同字段，按产品负责人的决定 D1 暂不改名（字段注释已写明
真实单位，改名留给带版本号的格式变更）。登记的是“在哪个文件里把字节数写进这个字段”。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

# 仓库根目录。
ROOT = Path(__file__).parents[2]

# (源文件, 接收值的字段名): 不改名的原因。字段存的是 UTF-8 字节数，名字沿用旧名。
KEPT_CONTRACT_FIELDS: dict[tuple[str, str], str] = {
    (
        "src/harnessix/context/engine.py",
        "available_input_tokens",
    ): "ContextInspection v1–v3 字段，写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/context/engine.py",
        "history_tokens",
    ): "ContextInspection v1–v3 字段，写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/context/engine.py",
        "tool_tokens",
    ): "ContextInspection v1–v3 字段，写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/context/engine.py",
        "instruction_tokens",
    ): "ContextInspection v1–v3 字段，写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/agent/compaction_calibration.py",
        "target_history_tokens",
    ): "CompactionPolicy 字段，随压缩计划写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/agent/compaction_calibration.py",
        "max_summary_input_tokens",
    ): "CompactionPolicy 字段，随压缩计划写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/agent/compaction_calibration.py",
        "trigger_history_tokens",
    ): "CompactionRuntimeConfig 字段，spec compaction-runtime-v1 与公开 API，D1",
    (
        "src/harnessix/product_runtime/context_budget.py",
        "target_history_tokens",
    ): "CompactionPolicy 字段，随压缩计划写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/product_runtime/context_budget.py",
        "summary_reserve_tokens",
    ): "CompactionPolicy 字段，随压缩计划写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/product_runtime/context_budget.py",
        "max_summary_input_tokens",
    ): "CompactionPolicy 字段，随压缩计划写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/product_runtime/context_budget.py",
        "trigger_history_tokens",
    ): "CompactionRuntimeConfig 字段，spec compaction-runtime-v1 与公开 API，D1",
    (
        "src/harnessix/context/compaction.py",
        "source_history_tokens",
    ): "CompactionPlan 字段，随 CompactionPlanned 写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/context/compaction.py",
        "retained_history_tokens",
    ): "CompactionPlan 字段，随 CompactionPlanned 写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/context/compaction.py",
        "summary_input_tokens",
    ): "CompactionPlan 字段，随 CompactionPlanned 写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/context/compaction_window.py",
        "history_tokens",
    ): "CompactionWindow 字段，随 CompactionWindowActivated 写入 sessions.db 与 spec，D1",
    (
        "src/harnessix/agent/compaction_runner.py",
        "candidate_history_tokens",
    ): "CompactionSummarized 事件字段，写入 sessions.db 与 spec，D1",
}


def _checker() -> ModuleType:
    """按文件路径加载 `scripts/unit_name_check.py`（`scripts` 不是可导入的包）。

    Returns:
        已执行的检查器模块。
    """
    path = ROOT / "scripts" / "unit_name_check.py"
    spec = importlib.util.spec_from_file_location("harnessix_unit_name_check", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _found_in(tmp_path: Path, source: str) -> list[str]:
    """检查一段写入临时目录的源码。

    Args:
        tmp_path: pytest 提供的临时目录，作为检查根目录。
        source: 要检查的模块源码。

    Returns:
        每处错配一行，形如 `目标名(目标单位)<-值单位`，按行号排列。
    """
    (tmp_path / "sample.py").write_text(source, encoding="utf-8")
    return [
        f"{item.target}({item.target_unit})<-{item.value_unit}"
        for item in _checker().find_mismatches([tmp_path])
    ]


def test_repository_sources_have_no_unlisted_unit_mismatches() -> None:
    checker = _checker()
    found = {
        (item.path, item.target) for item in checker.find_mismatches(list(checker.DEFAULT_ROOTS))
    }
    listed = set(KEPT_CONTRACT_FIELDS)

    new = sorted(found - listed)
    stale = sorted(listed - found)
    assert new == [], "源码新增了单位错配：改用写明真实单位的名字"
    assert stale == [], "登记的例外已经不存在，请从允许清单中删除"


def test_allow_list_gives_reasons() -> None:
    for reason in KEPT_CONTRACT_FIELDS.values():
        assert reason.strip()


def test_tokens_names_reject_utf8_bytes_and_byte_or_char_names(tmp_path: Path) -> None:
    source = """
history_tokens = len(document.encode())
limit_tokens = budget.max_output_chars
Policy(target_history_tokens=target_utf8_bytes)
policy.model_copy(update={"trigger_history_tokens": trigger_bytes})
used_tokens += added_bytes
text_tokens = len(f"{name}")
"""
    assert _found_in(tmp_path, source) == [
        "history_tokens(tokens)<-bytes",
        "limit_tokens(tokens)<-chars",
        "target_history_tokens(tokens)<-bytes",
        "trigger_history_tokens(tokens)<-bytes",
        "used_tokens(tokens)<-bytes",
        "text_tokens(tokens)<-chars",
    ]


def test_bytes_and_chars_names_reject_each_other(tmp_path: Path) -> None:
    source = """
name_bytes = len(text)
key_bytes = len(raw.decode())
joined_bytes = len("".join(parts))
reply_bytes, reply_chars = len(reply_text), len(reply.encode())
self.body_bytes = limit_chars
"""
    assert _found_in(tmp_path, source) == [
        "name_bytes(bytes)<-chars",
        "key_bytes(bytes)<-chars",
        "joined_bytes(bytes)<-chars",
        "reply_bytes(bytes)<-chars",
        "reply_chars(chars)<-bytes",
        "body_bytes(bytes)<-chars",
    ]


def test_matching_units_and_flows_through_calls_are_not_reported(tmp_path: Path) -> None:
    source = """
history_utf8_bytes = len(document.encode())
body_bytes = len(payload)
text_chars = len(text)
max_tokens = usage.total_tokens
estimated_tokens = estimate(text)
sum_tokens = history_bytes + 1
bound_tokens = min(limit_bytes, 10)
"""
    assert _found_in(tmp_path, source) == []
