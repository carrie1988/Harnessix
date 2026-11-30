from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

from harnessix.thread.reducer import apply_event, get_turn, pending_calls, replay, require

ROOT = Path(__file__).parents[2]


def _governance_module() -> ModuleType:
    path = ROOT / "scripts" / "readability_report.py"
    spec = importlib.util.spec_from_file_location("harnessix_readability_report", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _json(path: str) -> dict[str, object]:
    return json.loads((ROOT / path).read_text(encoding="utf-8"))


def test_current_tree_satisfies_the_readability_policy() -> None:
    governance = _governance_module()
    report = governance.build_report(ROOT / "src" / "harnessix")
    policy = _json("governance/readability-policy-v1.json")

    assert governance.check_report(report, policy) == []
    assert report["missing_module_docstrings"] == []
    assert report["undocumented_public_behavior"] == []
    assert report["undocumented_high_risk_callables"] == []

    start = _json("docs/baselines/readability-0.9.0-start.json")
    assert start["source_revision"] == "e15ffaa20142e9f61cf8412b3d4499001a695368"
    assert start["summary"]["source_files"] == 253  # type: ignore[index]
    assert len(start["missing_module_docstrings"]) == 165


def test_readability_policy_reports_independent_regressions_together() -> None:
    governance = _governance_module()
    report = governance.build_report(ROOT / "src" / "harnessix")
    policy = _json("governance/readability-policy-v1.json")
    changed = copy.deepcopy(report)
    changed["missing_module_docstrings"] = ["src/harnessix/new_module.py"]
    changed["undocumented_public_behavior"] = ["harnessix:new_behavior"]
    changed["undocumented_high_risk_callables"] = ["harnessix.agent.runtime:unsafe"]
    changed["oversized_files"].append(  # type: ignore[union-attr]
        {"path": "src/harnessix/new_large.py", "lines": 601}
    )
    changed["package_dependencies"].append("domain->app_server")  # type: ignore[union-attr]
    changed["dependency_cycles"].append(["app_server", "domain"])  # type: ignore[union-attr]
    changed["public_api"]["harnessix"].append("ChangedAPI")  # type: ignore[index,union-attr]

    errors = "\n".join(governance.check_report(changed, policy))
    for expected in (
        "无模块说明",
        "公共行为",
        "高风险入口",
        "新增超大文件",
        "新增一级包依赖边",
        "新增一级包依赖环",
        "公共 __all__ 快照变化",
    ):
        assert expected in errors


def test_reducer_facade_preserves_established_imports_after_split() -> None:
    assert all(
        callable(symbol) for symbol in (apply_event, get_turn, pending_calls, replay, require)
    )
    assert apply_event.__module__ == replay.__module__ == "harnessix.thread.reducer"
    # 归约入口保持精简：按门禁的代码行口径计（不含注释与文档字符串，ADR 0190第2版），
    # 补充说明不算变长。
    import ast

    source = (ROOT / "src/harnessix/thread/reducer.py").read_text(encoding="utf-8")
    code_lines = _governance_module()._code_line_numbers(source, ast.parse(source))
    assert len(code_lines) < 300


def test_size_counts_code_lines_and_ignores_documentation() -> None:
    """长度按代码行计：补充文档字符串、注释和空行不会让文件或函数变长。"""
    import ast

    module = _governance_module()
    bare = (
        "LIMIT = 3\n\n\n"
        "def total(values):\n"
        "    result = 0\n"
        "    for value in values:\n"
        "        result += value\n"
        "    return result\n"
    )
    documented = (
        '"""模块说明。\n\n第二段。\n"""\n\n'
        "# 上限的来由。\n"
        "LIMIT = 3\n\n\n"
        "def total(values):\n"
        '    """求和。\n\n    Args:\n        values: 待求和的数。\n    """\n'
        "    result = 0\n"
        "    # 逐项累加。\n"
        "    for value in values:\n\n"
        "        result += value\n"
        "    return result\n"
    )
    counts = [len(module._code_line_numbers(text, ast.parse(text))) for text in (bare, documented)]
    assert counts == [6, 6]

    multiline = 'PROMPT = """第一行\n第二行\n第三行"""\n'
    assert len(module._code_line_numbers(multiline, ast.parse(multiline))) == 3
