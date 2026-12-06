"""质量棘轮门禁：与基线相比，质量规则只能收紧；放宽必须有本次新增的例外登记。

检查器见 `scripts/quality_ratchet.py` 与 `scripts/ratchet_comparisons.py`，规则见 ADR 0190 第3版与
`docs/governance/coding-standard.md`。每类规则都用小的合成基线与当前文件验证两个方向：放宽被报告，
收紧与删除不被报告。
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import quality_ratchet as ratchet
from scripts import ratchet_comparisons as comparisons

# 仓库根目录。
ROOT = Path(__file__).parents[2]
# 基线提交（ADR 0190 第3版）：b64 发布的代码内容，即可读性整改完成并合入发布前修复后的状态；
# 当前规则不得比它更宽。
BASELINE_REVISION = "7a9386e0d58a238d1bfbae6bcc8ff62ea7d57e1e"
# 可读性策略文件的仓库相对路径。
POLICY = ratchet.READABILITY_POLICY_PATH
# 例外登记表的仓库相对路径。
LEDGER = ratchet.EXCEPTION_LEDGER_PATH
# v2 策略的阈值，与当前 `governance/readability-policy-v1.json` 相同。
V2_THRESHOLDS = {
    "file_lines": 600,
    "class_lines": 100,
    "function_lines": 60,
    "function_decision_complexity": 12,
}
# 三个文档字符串开关都为真。
REQUIRED_FLAGS = dict.fromkeys(ratchet.REQUIRED_DOCSTRING_FLAGS, True)


class Files:
    """测试用的一组内存文件，实现 `Snapshot` 协议。

    Attributes:
        files: 仓库相对路径到文件文本。
    """

    def __init__(self, files: dict[str, str]) -> None:
        """保存文件。

        Args:
            files: 仓库相对路径到文件文本。
        """
        self.files = files

    def read(self, path: str) -> str | None:
        """读取一个文件。

        Args:
            path: 仓库相对路径。

        Returns:
            文件文本；没有这个文件时返回 `None`。
        """
        return self.files.get(path)

    def paths(self) -> frozenset[str]:
        """列出全部文件。

        Returns:
            仓库相对路径的集合。
        """
        return frozenset(self.files)


def _policy(**fields: object) -> str:
    """生成一份 v2 可读性策略的 JSON 文本。

    Args:
        **fields: 覆盖默认值的策略字段，例如 `thresholds`、`approved_oversized_symbols`。

    Returns:
        JSON 文本；未给出的字段取 v2 阈值、全部开关为真、空的批准清单。
    """
    policy: dict[str, object] = {
        "spec_version": ratchet.READABILITY_POLICY_V2,
        "thresholds": V2_THRESHOLDS,
        **REQUIRED_FLAGS,
        "approved_oversized_files": {},
        "approved_oversized_symbols": {},
        "approved_dependency_cycles": [],
    }
    policy.update(fields)
    return json.dumps(policy)


def _function(lines: int, complexity: int) -> dict[str, object]:
    """生成一个函数的批准条目。

    Args:
        lines: 批准的代码行数。
        complexity: 批准的决策复杂度。

    Returns:
        v2 格式的函数批准条目。
    """
    return {"kind": "function", "max_lines": lines, "max_decision_complexity": complexity}


def _class(lines: int) -> dict[str, object]:
    """生成一个类的批准条目。

    Args:
        lines: 批准的代码行数。

    Returns:
        v2 格式的类批准条目。
    """
    return {"kind": "class", "max_lines": lines}


def _loosenings(base: dict[str, str], head: dict[str, str]) -> list[str]:
    """比较两组内存文件并返回放宽项。

    Args:
        base: 基线文件。
        head: 当前文件。

    Returns:
        每项放宽一行，形如 `检查项 条目: 旧值 → 新值`。
    """
    findings = ratchet.compare_snapshots(Files(base), Files(head))
    return [f"{item.check} {item.entry}: {item.old} → {item.new}" for item in findings.loosenings]


def test_raising_a_threshold_is_a_loosening_and_lowering_one_is_not() -> None:
    base = {POLICY: _policy()}
    raised = {POLICY: _policy(thresholds={**V2_THRESHOLDS, "function_lines": 80})}
    dropped = {POLICY: _policy(thresholds={"file_lines": 600})}
    lowered = {POLICY: _policy(thresholds={**V2_THRESHOLDS, "function_lines": 50})}

    assert _loosenings(base, raised) == ["readability.thresholds function_lines: 60 → 80"]
    assert _loosenings(base, dropped) == [
        "readability.thresholds class_lines: 100 → （无）",
        "readability.thresholds function_decision_complexity: 12 → （无）",
        "readability.thresholds function_lines: 60 → （无）",
    ]
    assert _loosenings(base, lowered) == []


def test_turning_off_a_required_docstring_flag_is_a_loosening() -> None:
    base = {POLICY: _policy()}
    head = {POLICY: _policy(required_module_docstrings=False)}

    assert _loosenings(base, head) == [
        "readability.required_docstrings required_module_docstrings: True → False"
    ]
    assert _loosenings(head, base) == []


def test_raising_an_approval_is_a_loosening_and_shrinking_or_removing_is_not() -> None:
    base = {
        POLICY: _policy(
            approved_oversized_files={"src/harnessix/big.py": 700},
            approved_oversized_symbols={
                "harnessix.big:run": _function(80, 10),
                "harnessix.big:Engine": _class(150),
            },
        )
    }
    grown = {
        POLICY: _policy(
            approved_oversized_files={"src/harnessix/big.py": 701},
            approved_oversized_symbols={
                "harnessix.big:run": _function(80, 11),
                "harnessix.big:Engine": _class(150),
            },
        )
    }
    shrunk = {POLICY: _policy(approved_oversized_symbols={"harnessix.big:run": _function(70, 9)})}

    assert _loosenings(base, grown) == [
        "readability.approved_oversized_files src/harnessix/big.py: 700 → 701",
        "readability.approved_oversized_symbols harnessix.big:run: "
        "max_lines=80, max_decision_complexity=10 → max_lines=80, max_decision_complexity=11",
    ]
    assert _loosenings(base, shrunk) == []


def test_entries_needed_only_because_a_threshold_was_lowered_are_allowed() -> None:
    """v1 基线（符号 100 行、复杂度 20）换成 v2 收紧阈值：没超过旧阈值的新条目不算放宽。"""
    base_policy = {
        "spec_version": ratchet.READABILITY_POLICY_V1,
        "thresholds": {"file_lines": 600, "symbol_lines": 100, "decision_complexity": 20},
        **REQUIRED_FLAGS,
        "approved_oversized_files": {},
        "approved_oversized_symbols": {
            "harnessix.big:Engine": {"max_lines": 150, "max_decision_complexity": 0}
        },
        "approved_dependency_cycles": [],
    }
    head = {
        POLICY: _policy(
            approved_oversized_symbols={
                "harnessix.big:Engine": _class(150),
                "harnessix.big:plan": _function(90, 15),
                "harnessix.big:grown": _function(101, 5),
            }
        )
    }

    assert _loosenings({POLICY: json.dumps(base_policy)}, head) == [
        "readability.approved_oversized_symbols harnessix.big:grown: （无） → "
        "max_lines=101, max_decision_complexity=5"
    ]


def test_moved_or_renamed_symbols_keep_their_approval_but_existing_ones_cannot_borrow() -> None:
    base = {
        POLICY: _policy(approved_oversized_symbols={"harnessix.old:Runner": _class(300)}),
        "src/harnessix/old.py": "class Runner:\n    pass\n\n\nclass Helper:\n    pass\n",
    }
    moved = {POLICY: _policy(approved_oversized_symbols={"harnessix.new:Runner": _class(300)})}
    renamed = {POLICY: _policy(approved_oversized_symbols={"harnessix.old:Worker": _class(250)})}
    moved_and_grown = {
        POLICY: _policy(approved_oversized_symbols={"harnessix.new:Runner": _class(301)})
    }
    borrowed = {POLICY: _policy(approved_oversized_symbols={"harnessix.old:Helper": _class(200)})}
    unrelated = {POLICY: _policy(approved_oversized_symbols={"harnessix.new:Other": _class(200)})}

    assert _loosenings(base, moved) == []
    assert _loosenings(base, renamed) == []
    assert _loosenings(base, moved_and_grown) == [
        "readability.approved_oversized_symbols harnessix.new:Runner: （无） → max_lines=301"
    ]
    assert _loosenings(base, borrowed) == [
        "readability.approved_oversized_symbols harnessix.old:Helper: （无） → max_lines=200"
    ]
    assert _loosenings(base, unrelated) == [
        "readability.approved_oversized_symbols harnessix.new:Other: （无） → max_lines=200"
    ]


def test_moved_files_keep_their_approval_but_new_large_files_do_not() -> None:
    base = {
        POLICY: _policy(approved_oversized_files={"src/harnessix/agent/runtime.py": 900}),
        "src/harnessix/agent/runtime.py": "",
        "src/harnessix/agent/steps.py": "",
    }
    renamed = {POLICY: _policy(approved_oversized_files={"src/harnessix/agent/kernel.py": 880})}
    existing_grew = {
        POLICY: _policy(approved_oversized_files={"src/harnessix/agent/steps.py": 700})
    }

    assert _loosenings(base, renamed) == []
    assert _loosenings(base, existing_grew) == [
        "readability.approved_oversized_files src/harnessix/agent/steps.py: （无） → 700"
    ]


def test_only_new_dependency_cycles_are_loosenings() -> None:
    base = {POLICY: _policy(approved_dependency_cycles=[["agent", "context", "tools"]])}
    split = {POLICY: _policy(approved_dependency_cycles=[["agent", "context"]])}
    widened = {
        POLICY: _policy(approved_dependency_cycles=[["agent", "context", "thread", "tools"]])
    }

    assert _loosenings(base, split) == []
    assert _loosenings(base, widened) == [
        "readability.approved_dependency_cycles agent/context/thread/tools: "
        "（无） → agent/context/thread/tools"
    ]


def test_exception_lists_may_only_shrink() -> None:
    path = "tests/governance/test_module_layers.py"
    base = {
        path: (
            "APPROVED_EXCEPTIONS: dict[tuple[str, str], str] = {\n"
            '    ("harnessix.a.contracts", "harnessix.a.runtime"): "原因",\n'
            '    ("harnessix.b.contracts", "harnessix.b.runtime"): "原因",\n'
            "}\n"
        )
    }
    added = {
        path: base[path].replace(
            "}\n", '    ("harnessix.c.contracts", "harnessix.c.runtime"): "原因",\n}\n'
        )
    }
    removed = {
        path: (
            "APPROVED_EXCEPTIONS: dict[tuple[str, str], str] = {\n"
            '    ("harnessix.a.contracts", "harnessix.a.runtime"): "改写过的原因",\n'
            "}\n"
        )
    }

    assert _loosenings(base, added) == [
        "module_layers.APPROVED_EXCEPTIONS ('harnessix.c.contracts', 'harnessix.c.runtime'): "
        "（无） → 新增"
    ]
    assert _loosenings(base, removed) == []
    assert _loosenings(base, {}) == [
        "module_layers.APPROVED_EXCEPTIONS APPROVED_EXCEPTIONS: 存在 → 已删除"
    ]


def test_checker_exemptions_may_only_shrink_and_checked_roots_may_only_grow() -> None:
    comment_checker = "scripts/code_comment_check.py"
    unit_checker = "scripts/unit_name_check.py"
    base = {
        comment_checker: (
            'DEFAULT_ROOTS = (ROOT / "src", ROOT / "packages")\n'
            'DUNDERS_WITH_FIXED_MEANING = frozenset({"__repr__", "__eq__"})\n'
        ),
        unit_checker: 'INCOMPATIBLE_UNITS = {"tokens": frozenset({"bytes", "chars"})}\n',
    }
    looser = {
        comment_checker: (
            'DEFAULT_ROOTS = (ROOT / "src",)\n'
            'DUNDERS_WITH_FIXED_MEANING = frozenset({"__repr__", "__eq__", "__call__"})\n'
        ),
        unit_checker: 'INCOMPATIBLE_UNITS = {"tokens": frozenset({"bytes"})}\n',
    }
    stricter = {
        comment_checker: (
            'DEFAULT_ROOTS = (ROOT / "src", ROOT / "packages", ROOT / "scripts")\n'
            'DUNDERS_WITH_FIXED_MEANING = frozenset({"__repr__"})\n'
        ),
        unit_checker: (
            'INCOMPATIBLE_UNITS = {"tokens": frozenset({"bytes", "chars"}), '
            '"bytes": frozenset({"chars"})}\n'
        ),
    }

    assert _loosenings(base, looser) == [
        "comment_check.DUNDERS_WITH_FIXED_MEANING __call__: （无） → 新增",
        "comment_check.DEFAULT_ROOTS ROOT / 'packages': 存在 → 已删除",
        "unit_check.INCOMPATIBLE_UNITS tokens: chars: 存在 → 已删除",
    ]
    assert _loosenings(base, stricter) == []


def test_ruff_selector_coverage_follows_linter_prefixes() -> None:
    covers = comparisons.selector_covers

    assert covers("E", "E501") and covers("E5", "E501") and covers("C90", "C901")
    assert covers("PL", "PLR0913") and covers("ALL", "ASYNC100")
    assert not covers("B", "BLE001")
    assert not covers("C4", "C901")
    assert not covers("E5", "E")


def test_ruff_settings_may_only_get_stricter() -> None:
    base = {
        "pyproject.toml": (
            "[tool.ruff]\nline-length = 100\nextend-exclude = ['frozen/*.py']\n"
            "[tool.ruff.lint]\nselect = ['B', 'E', 'PL']\nignore = ['E501']\n"
            "[tool.ruff.lint.per-file-ignores]\n'tests/*' = ['B011']\n"
        )
    }
    looser = {
        "pyproject.toml": (
            "[tool.ruff]\nline-length = 120\nextend-exclude = ['frozen/*.py', 'src/*.py']\n"
            "[tool.ruff.lint]\nselect = ['B', 'E5', 'PLR']\nignore = ['E501', 'B904']\n"
            "[tool.ruff.lint.per-file-ignores]\n'tests/*' = ['B011', 'E741']\n"
            "'src/x.py' = ['F401']\n"
        )
    }
    stricter = {
        "pyproject.toml": (
            "[tool.ruff]\nline-length = 90\nextend-exclude = []\n"
            "[tool.ruff.lint]\nselect = ['ALL']\nignore = ['E501']\n"
            "[tool.ruff.lint.pycodestyle]\nmax-line-length = 95\n"
        )
    }

    assert _loosenings(base, looser) == [
        "ruff.select E: 选中 → 不再选中",
        "ruff.select PL: 选中 → 不再选中",
        "ruff.ignore B904: （无） → 忽略",
        "ruff.per-file-ignores src/x.py: F401: （无） → 忽略",
        "ruff.per-file-ignores tests/*: E741: （无） → 忽略",
        "ruff.exclude src/*.py: （无） → 排除",
        "ruff.limits line-length: 100 → 120",
    ]
    assert _loosenings(base, stricter) == []


def test_mypy_settings_may_only_get_stricter() -> None:
    base = {
        "pyproject.toml": (
            "[tool.mypy]\nstrict = true\n"
            "[[tool.mypy.overrides]]\nmodule = ['aiosqlite.*']\nignore_missing_imports = true\n"
        )
    }
    looser = {
        "pyproject.toml": (
            "[tool.mypy]\nstrict = true\nwarn_return_any = false\n"
            "disable_error_code = ['override']\n"
            "[[tool.mypy.overrides]]\nmodule = ['aiosqlite.*', 'yaml.*']\n"
            "ignore_missing_imports = true\n"
            "[[tool.mypy.overrides]]\nmodule = 'harnessix.legacy'\nignore_errors = true\n"
        )
    }
    stricter = {"pyproject.toml": "[tool.mypy]\nstrict = true\nwarn_unreachable = true\n"}
    not_strict = {"pyproject.toml": "[tool.mypy]\nstrict = false\n"}

    assert _loosenings(base, looser) == [
        "mypy.flags warn_return_any: True → False",
        "mypy.disable_error_code override: （无） → 新增",
        "mypy.overrides harnessix.legacy: ignore_errors = true: （无） → 新增",
        "mypy.overrides yaml.*: ignore_missing_imports = true: （无） → 新增",
    ]
    assert _loosenings(base, stricter) == []
    weakened = _loosenings(base, not_strict)
    assert weakened[0] == "mypy.flags strict: True → False"
    assert "mypy.flags disallow_untyped_defs: True → False" in weakened
    assert "mypy.flags implicit_reexport: False → True" in weakened


def test_new_config_files_that_override_pyproject_are_loosenings() -> None:
    base = {"pyproject.toml": "", "tests/fixtures/ruff.toml": "", "packages/x/pyproject.toml": ""}
    head = {
        **base,
        "src/harnessix/ruff.toml": "",
        "mypy.ini": "",
        "docs/mypy.ini": "",
        "packages/x/pyproject.toml": "[tool.ruff]\nline-length = 200\n",
    }

    assert _loosenings(base, head) == [
        "lint.config_files mypy.ini: （无） → 新增",
        "lint.config_files packages/x/pyproject.toml: （无） → 新增",
        "lint.config_files src/harnessix/ruff.toml: （无） → 新增",
    ]
    assert _loosenings(head, base) == []


def test_a_loosening_passes_only_with_a_grant_added_in_the_same_change() -> None:
    adr = "docs/adr/0300-example.md"
    grant = (
        "[[exceptions]]\n"
        'check = "readability.thresholds"\n'
        'entry = "function_lines"\n'
        f'adr = "{adr}"\n'
        'approved_by = "产品负责人"\n'
    )
    base = {POLICY: _policy()}
    raised = {POLICY: _policy(thresholds={**V2_THRESHOLDS, "function_lines": 80})}
    expected = ["readability.thresholds function_lines: 60 → 80"]

    granted = ratchet.compare_snapshots(Files(base), Files({**raised, LEDGER: grant, adr: "#"}))
    assert granted.loosenings == []
    assert any(note.startswith(f"按例外登记放行（{adr}）") for note in granted.notes)
    assert _loosenings({**base, LEDGER: grant}, {**raised, LEDGER: grant, adr: "#"}) == expected
    assert _loosenings(base, {**raised, LEDGER: grant}) == expected
    incomplete = grant.replace('approved_by = "产品负责人"\n', "")
    with pytest.raises(comparisons.RatchetError, match="approved_by"):
        ratchet.compare_snapshots(Files(base), Files({**raised, LEDGER: incomplete, adr: "#"}))


def _git(repository: Path, *arguments: str) -> str:
    """在临时仓库中运行 git 并返回去掉首尾空白的输出。

    Args:
        repository: 临时仓库目录。
        *arguments: git 子命令及其参数。

    Returns:
        标准输出。
    """
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    command += ["-c", "commit.gpgsign=false", *arguments]
    return subprocess.run(
        command, cwd=repository, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_base_falls_back_to_the_fork_point_for_null_or_unknown_revisions(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "fork point")
    fork_point = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "change")
    head = _git(tmp_path, "rev-parse", "HEAD")
    resolve = ratchet.resolve_base_revision

    assert resolve(tmp_path, head, "main") == (head, f"--base {head}")
    assert resolve(tmp_path, "", "main")[0] == fork_point
    assert resolve(tmp_path, ratchet.NULL_REVISION, "main")[0] == fork_point
    missing = "1" * 40
    assert resolve(tmp_path, missing, "main") == (
        fork_point,
        f"HEAD 与 main 的分叉点（--base {missing} 不可用）",
    )
    with pytest.raises(comparisons.RatchetError, match="无法确定基线"):
        resolve(tmp_path, "", "origin/main")


def _make_target_commands(makefile: str, target: str) -> list[str]:
    """取出 Makefile 中一个目标及其全部前置目标的配方命令。

    Args:
        makefile: Makefile 全文。
        target: 目标名。

    Returns:
        按执行顺序排列的命令（去掉行首 Tab）。
    """
    match = re.search(rf"^{re.escape(target)}:([^\n]*)\n((?:\t[^\n]*\n)*)", makefile, re.MULTILINE)
    assert match is not None, target
    commands: list[str] = []
    for prerequisite in match.group(1).split():
        commands += _make_target_commands(makefile, prerequisite)
    return commands + [line[1:] for line in match.group(2).splitlines()]


def test_the_lint_job_and_make_quality_run_the_same_gates() -> None:
    """CI 的 `lint` 任务是 main 的必需检查，本地 `make quality` 必须运行同一组门禁。"""
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["lint"]["steps"]
    ci_commands = [step["run"].split(" --base ")[0] for step in steps if "run" in step]
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    local_commands = [
        command.split(" --base ")[0] for command in _make_target_commands(makefile, "quality")
    ]

    assert local_commands
    assert [command for command in ci_commands if command in local_commands] == local_commands
    check = re.search(r"^check:([^\n]*)", makefile, re.MULTILINE)
    assert check is not None and "quality" in check.group(1).split()
    gates = [step for step in steps if step.get("run", "").split(" --base ")[0] in local_commands]
    assert all(step.get("if") == "${{ !cancelled() }}" for step in gates)


def test_current_tree_is_not_looser_than_the_refactor_baseline() -> None:
    present = subprocess.run(
        ["git", "cat-file", "-e", f"{BASELINE_REVISION}^{{commit}}"],
        cwd=ROOT,
        capture_output=True,
    )
    if present.returncode != 0:
        pytest.skip("浅克隆中没有基线提交")
    findings = ratchet.compare_snapshots(
        ratchet.GitRevision(ROOT, BASELINE_REVISION), ratchet.WorkingTree(ROOT)
    )

    assert [loosening.render() for loosening in findings.loosenings] == []
