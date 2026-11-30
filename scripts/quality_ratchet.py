"""质量棘轮：与基线提交相比，代码质量门禁的规则只能收紧，不能放宽。

main 分支的合入门禁（ADR 0190 第3版）以可读性整改完成时的状态为基线。可读性检查、注释检查等门禁
回答“当前源码是否满足当前规则”；本脚本回答“当前规则是否比基线提交的规则更宽”。两者合起来，
既不能让代码变差，也不能通过改规则（调高阈值、扩大批准清单、关闭检查）让代码“看起来”达标。

比较的对象。基线提交中的文件用 `git show <提交>:<路径>` 读取，当前文件读工作区；Python 文件按 AST
读取字面量，不导入：

1. `governance/readability-policy-v1.json`：阈值（文件、类、函数代码行，函数决策复杂度）
   任何一项调高；三个 `required_*_docstrings` 开关由真变假；超大文件与超限符号的批准条目新增或
   批准值调高；批准的依赖环新增（拆小既有依赖环得到的子环不算）。v1 与 v2 两种策略格式先换算成
   同一口径再比较。
2. 例外清单与检查器的规则集合（`COLLECTION_RULES`）：例外清单新增条目，豁免集合新增成员，
   检查根目录或检查规则减少。
3. `pyproject.toml` 中的 ruff 设置：`line-length` 调高，`select` 中的规则不再被选中，`ignore` 与
   `per-file-ignores` 新增规则，`exclude` 新增路径，`max-*` 上限调高。
4. `pyproject.toml` 中的 mypy 设置：严格性开关变弱（含 `strict = true` 隐含的开关），`overrides`
   中新增 `ignore_errors`、`ignore_missing_imports` 等放宽项，`disable_error_code` 新增错误码，
   `exclude` 新增路径。
5. 新出现的会覆盖 `pyproject.toml` 的配置文件：任意目录下的 `ruff.toml`/`.ruff.toml`、子目录中带
   `[tool.ruff]` 的 `pyproject.toml`，以及仓库根目录的 `mypy.ini`/`.mypy.ini`。

删除条目、调低批准值、调低阈值永远允许。下面两种新增批准条目也不算放宽：

- 阈值在同一次变更中调低：新条目的批准值不超过基线阈值时，它登记的是基线规则下本来就允许、
  只因阈值收紧才需要登记的现状；
- 超限符号或文件改名、搬家或拆分：新条目可以沿用一个被删除条目的批准值（不能更大）。符号须与
  被删除条目种类相同，且在同一模块或同名；文件须在同一目录或同名；新符号或新文件在基线提交中
  必须不存在，已有的符号不能借用别的符号的批准值来变大。

放宽不能靠重新生成策略获得批准。确需放宽时，按 `docs/governance/coding-standard.md` 第 10.3 节
提交 ADR、经产品负责人批准，并在 `governance/quality-exceptions.toml` 中为每一项放宽新增一条
登记；只有本次变更新增的登记才放行对应的放宽，已合入的登记不能再次使用。

用法：

    python scripts/quality_ratchet.py [--base <提交>] [--fallback-ref origin/main]

`--base` 为空、为 40 个 0（新分支第一次推送时 GitHub 给出的 `github.event.before`）或在本地仓库中
找不到时，改与 `git merge-base HEAD <fallback-ref>` 比较。退出码：0 没有放宽；1 有未登记的放宽；
2 无法确定基线或无法解析比较对象。
"""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

# 比较规则在同目录的 `ratchet_comparisons.py` 中，总以 `scripts.ratchet_comparisons` 的名字导入，
# 与测试中的导入是同一个模块对象。作为脚本运行（`python scripts/quality_ratchet.py`）时
# `__package__` 为空，`sys.path[0]` 是 `scripts/`，因此先把仓库根目录加入导入路径。
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ratchet_comparisons import (  # noqa: E402  导入路径须先在上面补齐
    ABSENT,
    COLLECTION_RULES,
    Findings,
    Loosening,
    RatchetError,
    Snapshot,
    compare_collection,
    compare_config_files,
    compare_tool_configuration,
)

# 仓库根目录：本脚本位于 `<根>/scripts/` 下。
ROOT = Path(__file__).resolve().parents[1]
# 可读性策略文件。文件名保留 v1，格式版本以文件内的 `spec_version` 为准。
READABILITY_POLICY_PATH = "governance/readability-policy-v1.json"
# 经产品负责人批准的放宽登记表。
EXCEPTION_LEDGER_PATH = "governance/quality-exceptions.toml"
# 新分支第一次推送时 GitHub 给出的 `github.event.before`：40 个 0，不是真实提交。
NULL_REVISION = "0" * 40
# 可读性策略 v1：阈值为 `file_lines`、`symbol_lines`（类与函数共用）、`decision_complexity`。
READABILITY_POLICY_V1 = "harnessix.readability-policy/v1"
# 可读性策略 v2：阈值按文件、类、函数分开，批准条目带 `kind`。
READABILITY_POLICY_V2 = "harnessix.readability-policy/v2"
# 必须保持为真的文档字符串开关。
REQUIRED_DOCSTRING_FLAGS = (
    "required_module_docstrings",
    "required_public_behavior_docstrings",
    "required_high_risk_callable_docstrings",
)
# 每种符号适用的阈值名：(代码行阈值, 决策复杂度阈值)；类不计决策复杂度，第二项为 `None`。
SYMBOL_THRESHOLD_KEYS: dict[str, tuple[str, str | None]] = {
    "class": ("class_lines", None),
    "function": ("function_lines", "function_decision_complexity"),
}


def run_git(root: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """在仓库根目录运行一条 git 命令并取回文本输出。

    Args:
        root: 仓库根目录。
        *arguments: git 子命令及其参数，例如 `"show", "HEAD:pyproject.toml"`。
        check: 为真时命令失败即抛错；为假时由调用方检查 `returncode`。

    Returns:
        完成的进程；`stdout` 与 `stderr` 按 UTF-8 解码。

    Raises:
        RatchetError: `check` 为真且 git 以非 0 退出码结束时抛出，消息包含 git 的错误输出。
    """
    result = subprocess.run(
        ["git", *arguments], cwd=root, capture_output=True, text=True, encoding="utf-8"
    )
    if check and result.returncode != 0:
        raise RatchetError(f"git {' '.join(arguments)} 失败: {result.stderr.strip()}")
    return result


@dataclass(frozen=True, slots=True)
class GitRevision:
    """基线提交中的文件，用 `git show <提交>:<路径>` 读取，不检出到工作区。

    Attributes:
        root: 仓库根目录。
        revision: 已由 `resolve_base_revision` 确认存在的完整提交号。
    """

    root: Path
    revision: str

    def read(self, path: str) -> str | None:
        """读取提交中的一个文件。

        Args:
            path: 仓库相对路径。

        Returns:
            文件文本；提交中没有这个文件时返回 `None`。提交本身已确认存在，`git show` 失败
            只会是因为路径不存在。
        """
        result = run_git(self.root, "show", f"{self.revision}:{path}", check=False)
        return result.stdout if result.returncode == 0 else None

    def paths(self) -> frozenset[str]:
        """列出提交中的全部文件。

        Returns:
            仓库相对路径的集合。
        """
        listing = run_git(self.root, "ls-tree", "-r", "-z", "--name-only", self.revision).stdout
        return frozenset(path for path in listing.split("\0") if path)


@dataclass(frozen=True, slots=True)
class WorkingTree:
    """当前工作区中的文件，包括尚未提交的修改，让本地运行也能检查未提交的改动。

    Attributes:
        root: 仓库根目录。
    """

    root: Path

    def read(self, path: str) -> str | None:
        """读取工作区中的一个文件。

        Args:
            path: 仓库相对路径。

        Returns:
            文件文本；文件不存在时返回 `None`。
        """
        file = self.root / path
        return file.read_text(encoding="utf-8") if file.is_file() else None

    def paths(self) -> frozenset[str]:
        """列出已跟踪的文件与未被 `.gitignore` 忽略的新文件。

        Returns:
            仓库相对路径的集合。
        """
        listing = run_git(
            self.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"
        ).stdout
        return frozenset(path for path in listing.split("\0") if path)


@dataclass(frozen=True, slots=True)
class SymbolLimit:
    """策略中一个超限类或函数的批准值。

    Attributes:
        kind: `class` 或 `function`。
        max_lines: 批准的代码行上限。
        max_decision_complexity: 批准的决策复杂度上限；类固定为 0。
    """

    kind: str
    max_lines: int
    max_decision_complexity: int

    def render(self) -> str:
        """返回批准值的文字形式。

        Returns:
            类为 `max_lines=N`，函数为 `max_lines=N, max_decision_complexity=M`。
        """
        if self.kind == "class":
            return f"max_lines={self.max_lines}"
        return f"max_lines={self.max_lines}, max_decision_complexity={self.max_decision_complexity}"

    def fits_within(self, other: SymbolLimit) -> bool:
        """判断本批准值是否不大于另一个批准值。

        Args:
            other: 用来比较的批准值。

        Returns:
            代码行与决策复杂度都不大于 `other` 时为真。
        """
        return (
            self.max_lines <= other.max_lines
            and self.max_decision_complexity <= other.max_decision_complexity
        )


@dataclass(frozen=True)
class ReadabilityLimits:
    """一份可读性策略换算到统一口径后的限制，v1 与 v2 两种格式都换算成这个形式再比较。

    Attributes:
        thresholds: 阈值名到数值：`file_lines`、`class_lines`、`function_lines`、
            `function_decision_complexity`，单位分别是代码行与决策复杂度。
        required_flags: `REQUIRED_DOCSTRING_FLAGS` 中每个开关的取值。
        files: 批准的超大文件路径到代码行上限。
        symbols: 批准的超限符号 ID 到批准值。
        cycles: 批准的依赖环，每个环是排序后的一级包名元组。
    """

    thresholds: dict[str, int]
    required_flags: dict[str, bool]
    files: dict[str, int]
    symbols: dict[str, SymbolLimit]
    cycles: frozenset[tuple[str, ...]]


def _symbol_limit(entry: dict[str, Any]) -> SymbolLimit:
    """把策略中的一个符号批准条目换算成 `SymbolLimit`。

    v1 条目没有 `kind`：函数的决策复杂度从 1 起算，类的批准复杂度固定为 0，据此区分两种符号。

    Args:
        entry: 策略 `approved_oversized_symbols` 中的一个值。

    Returns:
        统一口径的批准值。
    """
    complexity = int(entry.get("max_decision_complexity", 0))
    kind = entry.get("kind") or ("function" if complexity > 0 else "class")
    return SymbolLimit(kind, int(entry["max_lines"]), complexity)


def readability_limits(policy: dict[str, Any]) -> ReadabilityLimits:
    """把一份 v1 或 v2 可读性策略换算成统一口径。

    v1 的 `symbol_lines` 同时约束类与函数，换算为相同的 `class_lines` 与 `function_lines`；
    v1 的 `decision_complexity` 只作用于函数，换算为 `function_decision_complexity`。

    Args:
        policy: 策略文件的 JSON 内容。

    Returns:
        统一口径的限制。

    Raises:
        RatchetError: `spec_version` 既不是 v1 也不是 v2 时抛出。
    """
    version = policy.get("spec_version")
    raw_thresholds = policy.get("thresholds", {})
    if version == READABILITY_POLICY_V1:
        thresholds = {
            "file_lines": raw_thresholds["file_lines"],
            "class_lines": raw_thresholds["symbol_lines"],
            "function_lines": raw_thresholds["symbol_lines"],
            "function_decision_complexity": raw_thresholds["decision_complexity"],
        }
    elif version == READABILITY_POLICY_V2:
        thresholds = dict(raw_thresholds)
    else:
        raise RatchetError(f"无法识别的可读性策略版本: {version}")
    return ReadabilityLimits(
        thresholds=thresholds,
        required_flags={flag: bool(policy.get(flag)) for flag in REQUIRED_DOCSTRING_FLAGS},
        files={
            path: int(lines) for path, lines in policy.get("approved_oversized_files", {}).items()
        },
        symbols={
            symbol_id: _symbol_limit(entry)
            for symbol_id, entry in policy.get("approved_oversized_symbols", {}).items()
        },
        cycles=frozenset(tuple(cycle) for cycle in policy.get("approved_dependency_cycles", ())),
    )


def _within_thresholds(limit: SymbolLimit, thresholds: dict[str, int]) -> bool:
    """判断一个批准值是否没有超过某套阈值，即这个大小在那套阈值下不需要批准。

    Args:
        limit: 要判断的批准值。
        thresholds: 统一口径的阈值。

    Returns:
        代码行不超过对应种类的行阈值，且（函数）决策复杂度不超过复杂度阈值时为真。
    """
    lines_key, complexity_key = SYMBOL_THRESHOLD_KEYS[limit.kind]
    if limit.max_lines > thresholds.get(lines_key, 0):
        return False
    return complexity_key is None or limit.max_decision_complexity <= thresholds.get(
        complexity_key, 0
    )


def _defines(tree: ast.Module, qualname: str) -> bool:
    """判断模块中是否定义了某个限定名的类或函数。

    Args:
        tree: 模块的语法树。
        qualname: 点分隔的限定名，例如 `AgentRuntime._drive`。

    Returns:
        沿模块体与类体逐级找得到每一段名字时为真。
    """
    body: list[ast.stmt] = tree.body
    for part in qualname.split("."):
        node = next(
            (
                statement
                for statement in body
                if isinstance(statement, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
                and statement.name == part
            ),
            None,
        )
        if node is None:
            return False
        body = node.body
    return True


def symbol_defined(snapshot: Snapshot, symbol_id: str) -> bool:
    """判断一个可读性符号 ID 指向的类或函数是否存在于某组文件中。

    Args:
        snapshot: 要查找的文件组。
        symbol_id: 形如 `harnessix.agent.runtime:AgentRuntime._drive` 的符号 ID。

    Returns:
        模块文件（`src/<模块路径>.py` 或 `src/<模块路径>/__init__.py`）存在且定义了该限定名时为真。
    """
    module, qualname = symbol_id.split(":", 1)
    relative = module.replace(".", "/")
    for path in (f"src/{relative}.py", f"src/{relative}/__init__.py"):
        text = snapshot.read(path)
        if text is not None:
            return _defines(ast.parse(text), qualname)
    return False


def _take_symbol_donor(
    symbol_id: str, limit: SymbolLimit, removed: dict[str, SymbolLimit], base: Snapshot
) -> str | None:
    """为一个新增的符号批准条目找一个可以沿用的、已被删除的基线条目，找到后把它从候选中取走。

    条件：新符号在基线提交中不存在；候选与它种类相同，且在同一模块或限定名相同；候选的批准值
    不小于新条目。限定名相同（跨模块搬家）的候选优先，其余按符号 ID 排序取第一个。

    Args:
        symbol_id: 新条目的符号 ID。
        limit: 新条目的批准值。
        removed: 基线中有、当前已删除的符号条目；被选中的条目会从中删除，每个条目只能被沿用一次。
        base: 基线提交中的文件。

    Returns:
        被沿用条目的符号 ID；没有可沿用的条目时返回 `None`。
    """
    if symbol_defined(base, symbol_id):
        return None
    module, qualname = symbol_id.split(":", 1)
    candidates = sorted(
        (
            donor_id
            for donor_id, donor in removed.items()
            if donor.kind == limit.kind
            and limit.fits_within(donor)
            and (donor_id.split(":", 1)[0] == module or donor_id.split(":", 1)[1] == qualname)
        ),
        key=lambda donor_id: (donor_id.split(":", 1)[1] != qualname, donor_id),
    )
    if not candidates:
        return None
    del removed[candidates[0]]
    return candidates[0]


def _compare_symbol_approvals(
    base: Snapshot, old: ReadabilityLimits, new: ReadabilityLimits, findings: Findings
) -> None:
    """比较超限符号的批准清单：批准值调高与无法解释的新增条目都是放宽。

    新增条目按顺序尝试两种解释：批准值不超过基线阈值（阈值收紧带来的登记）；沿用一个被删除的
    条目（改名、搬家或拆分，见 `_take_symbol_donor`）。都不成立时记为放宽。

    Args:
        base: 基线提交中的文件，用于确认新符号在基线中是否已经存在。
        old: 基线策略的限制。
        new: 当前策略的限制。
        findings: 接收放宽与说明。
    """
    check = "readability.approved_oversized_symbols"
    removed = {key: value for key, value in old.symbols.items() if key not in new.symbols}
    for symbol_id, limit in sorted(new.symbols.items()):
        previous = old.symbols.get(symbol_id)
        if previous is not None and previous.kind == limit.kind:
            if not limit.fits_within(previous):
                findings.loosen(
                    check, READABILITY_POLICY_PATH, symbol_id, previous.render(), limit.render()
                )
            continue
        if _within_thresholds(limit, old.thresholds):
            findings.notes.append(f"阈值收紧后新增的批准条目（未超过基线阈值）：{symbol_id}")
            continue
        donor = _take_symbol_donor(symbol_id, limit, removed, base)
        if donor is not None:
            findings.notes.append(f"{symbol_id} 沿用改名、搬家或拆分前 {donor} 的批准值")
            continue
        findings.loosen(check, READABILITY_POLICY_PATH, symbol_id, ABSENT, limit.render())


def _take_file_donor(path: str, lines: int, removed: dict[str, int], base: Snapshot) -> str | None:
    """为一个新增的超大文件条目找一个可以沿用的、已被删除的基线条目，找到后把它从候选中取走。

    条件：新文件在基线提交中不存在；候选与它在同一目录或文件名相同；候选的批准值不小于新条目。

    Args:
        path: 新条目的文件路径。
        lines: 新条目的批准代码行数。
        removed: 基线中有、当前已删除的文件条目；被选中的条目会从中删除。
        base: 基线提交中的文件。

    Returns:
        被沿用条目的文件路径；没有可沿用的条目时返回 `None`。
    """
    if base.read(path) is not None:
        return None
    target = PurePosixPath(path)
    candidates = sorted(
        donor
        for donor, donor_lines in removed.items()
        if lines <= donor_lines
        and (
            PurePosixPath(donor).parent == target.parent or PurePosixPath(donor).name == target.name
        )
    )
    if not candidates:
        return None
    del removed[candidates[0]]
    return candidates[0]


def _compare_file_approvals(
    base: Snapshot, old: ReadabilityLimits, new: ReadabilityLimits, findings: Findings
) -> None:
    """比较超大文件的批准清单，规则与 `_compare_symbol_approvals` 相同。

    Args:
        base: 基线提交中的文件，用于确认新文件在基线中是否已经存在。
        old: 基线策略的限制。
        new: 当前策略的限制。
        findings: 接收放宽与说明。
    """
    check = "readability.approved_oversized_files"
    removed = {key: value for key, value in old.files.items() if key not in new.files}
    for path, lines in sorted(new.files.items()):
        previous = old.files.get(path)
        if previous is not None:
            if lines > previous:
                findings.loosen(check, READABILITY_POLICY_PATH, path, previous, lines)
            continue
        if lines <= old.thresholds.get("file_lines", 0):
            findings.notes.append(f"阈值收紧后新增的批准条目（未超过基线阈值）：{path}")
            continue
        donor = _take_file_donor(path, lines, removed, base)
        if donor is not None:
            findings.notes.append(f"{path} 沿用改名、搬家或拆分前 {donor} 的批准值")
            continue
        findings.loosen(check, READABILITY_POLICY_PATH, path, ABSENT, lines)


def _compare_policy_scalars(
    old: ReadabilityLimits, new: ReadabilityLimits, findings: Findings
) -> None:
    """比较阈值、文档字符串开关与依赖环。

    阈值缺失视同取消限制；依赖环只有在不是任何基线依赖环的子集时才算新增。

    Args:
        old: 基线策略的限制。
        new: 当前策略的限制。
        findings: 接收放宽与说明。
    """
    for name, old_value in sorted(old.thresholds.items()):
        new_value = new.thresholds.get(name)
        if new_value is None or new_value > old_value:
            current = ABSENT if new_value is None else new_value
            findings.loosen(
                "readability.thresholds", READABILITY_POLICY_PATH, name, old_value, current
            )
    for flag in REQUIRED_DOCSTRING_FLAGS:
        if old.required_flags[flag] and not new.required_flags[flag]:
            findings.loosen(
                "readability.required_docstrings", READABILITY_POLICY_PATH, flag, True, False
            )
    for cycle in sorted(new.cycles - old.cycles):
        if any(set(cycle) <= set(approved) for approved in old.cycles):
            findings.notes.append(f"拆小既有依赖环得到的子环：{'/'.join(cycle)}")
            continue
        name = "/".join(cycle)
        findings.loosen(
            "readability.approved_dependency_cycles", READABILITY_POLICY_PATH, name, ABSENT, name
        )


def compare_readability_policy(base: Snapshot, head: Snapshot, findings: Findings) -> None:
    """比较可读性策略：阈值、文档开关、超大文件与超限符号的批准清单、依赖环。

    依赖边（`approved_package_dependencies`）与公共导出快照不在比较范围内：新功能可能合理地引入新的
    包依赖或公共名字，由可读性检查要求显式更新策略、由评审判断；依赖环则只减不增。

    Args:
        base: 基线提交中的文件。基线中没有策略文件时跳过比较并记一条说明。
        head: 当前的文件。当前没有策略文件时记为放宽。
        findings: 接收放宽与说明。

    Raises:
        RatchetError: 任一策略的格式版本无法识别时由 `readability_limits` 抛出。
    """
    base_text = base.read(READABILITY_POLICY_PATH)
    if base_text is None:
        findings.notes.append(f"基线中没有 {READABILITY_POLICY_PATH}，跳过可读性策略比较")
        return
    head_text = head.read(READABILITY_POLICY_PATH)
    if head_text is None:
        findings.loosen("readability.policy", READABILITY_POLICY_PATH, "文件", "存在", "已删除")
        return
    old = readability_limits(json.loads(base_text))
    new = readability_limits(json.loads(head_text))
    _compare_policy_scalars(old, new, findings)
    _compare_file_approvals(base, old, new, findings)
    _compare_symbol_approvals(base, old, new, findings)


def exception_grants(snapshot: Snapshot) -> set[tuple[str, str, str]]:
    """读取例外登记表中的全部登记。

    Args:
        snapshot: 要读取的文件组。

    Returns:
        `(检查项, 条目, ADR 路径)` 的集合；登记表不存在时为空集合。

    Raises:
        RatchetError: 某条登记缺少 `check`、`entry`、`adr` 或 `approved_by` 中的任何一个时抛出。
    """
    text = snapshot.read(EXCEPTION_LEDGER_PATH)
    if text is None:
        return set()
    grants: set[tuple[str, str, str]] = set()
    for item in tomllib.loads(text).get("exceptions", []):
        missing = [key for key in ("check", "entry", "adr", "approved_by") if not item.get(key)]
        if missing:
            raise RatchetError(f"{EXCEPTION_LEDGER_PATH} 的登记缺少字段: {', '.join(missing)}")
        grants.add((str(item["check"]), str(item["entry"]), str(item["adr"])))
    return grants


def apply_exception_grants(base: Snapshot, head: Snapshot, findings: Findings) -> None:
    """用本次变更新增的例外登记放行对应的放宽。

    一条登记放行一项放宽的条件：登记在当前文件中、不在基线文件中（本次新增）；`check` 与 `entry`
    与放宽项完全相同；`adr` 指向的文件在当前存在。被放行的放宽从结果中移除，改记为说明。

    Args:
        base: 基线提交中的文件。
        head: 当前的文件。
        findings: 比较结果，其中的放宽项会被过滤。

    Raises:
        RatchetError: 登记表格式不完整时由 `exception_grants` 抛出。
    """
    new_grants = sorted(exception_grants(head) - exception_grants(base))
    remaining: list[Loosening] = []
    for loosening in findings.loosenings:
        adr = next(
            (
                adr
                for check, entry, adr in new_grants
                if (check, entry) == (loosening.check, loosening.entry)
                and head.read(adr) is not None
            ),
            None,
        )
        if adr is None:
            remaining.append(loosening)
        else:
            findings.notes.append(f"按例外登记放行（{adr}）：{loosening.render()}")
    findings.loosenings = remaining


def compare_snapshots(base: Snapshot, head: Snapshot) -> Findings:
    """比较基线与当前的全部质量规则。

    流程：
    1. 可读性策略（`compare_readability_policy`）；
    2. `COLLECTION_RULES` 中的每个集合（`compare_collection`）；
    3. `pyproject.toml` 中的 ruff 与 mypy 设置（`compare_tool_configuration`）；
    4. 新出现的覆盖性配置文件（`compare_config_files`）；
    5. 用本次新增的例外登记放行对应的放宽（`apply_exception_grants`）。

    Args:
        base: 基线提交中的文件。
        head: 当前的文件。

    Returns:
        未被放行的放宽与全部说明。

    Raises:
        RatchetError: 任一比较对象无法解析时抛出，比较中止。
    """
    findings = Findings()
    compare_readability_policy(base, head, findings)
    for rule in COLLECTION_RULES:
        compare_collection(rule, base, head, findings)
    compare_tool_configuration(base, head, findings)
    compare_config_files(base, head, findings)
    apply_exception_grants(base, head, findings)
    return findings


def resolve_base_revision(root: Path, requested: str | None, fallback_ref: str) -> tuple[str, str]:
    """确定要比较的基线提交。

    `requested` 非空、不是 `NULL_REVISION` 且能在本地仓库中解析为提交时直接使用；否则改用
    `git merge-base HEAD <fallback_ref>`，即当前提交与主干的分叉点。

    Args:
        root: 仓库根目录。
        requested: 命令行给出的基线（提交号、分支或标签）；`None` 或空字符串表示未给出。
        fallback_ref: 计算分叉点用的引用，通常是 `origin/main`。

    Returns:
        `(完整提交号, 基线来源的文字说明)`。

    Raises:
        RatchetError: 两种方式都无法确定基线时抛出，提示先 `git fetch` 或显式给出 `--base`。
    """
    if requested and requested != NULL_REVISION:
        resolved = run_git(
            root, "rev-parse", "--verify", "--quiet", f"{requested}^{{commit}}", check=False
        )
        if resolved.returncode == 0:
            return resolved.stdout.strip(), f"--base {requested}"
    merge_base = run_git(root, "merge-base", "HEAD", fallback_ref, check=False)
    if merge_base.returncode != 0:
        raise RatchetError(
            f"无法确定基线：--base {requested!r} 不是本地提交，"
            f"且无法计算 HEAD 与 {fallback_ref} 的分叉点；请先 git fetch，或用 --base 指定提交"
        )
    reason = f"HEAD 与 {fallback_ref} 的分叉点"
    if requested:
        reason += f"（--base {requested} 不可用）"
    return merge_base.stdout.strip(), reason


def render_findings(revision: str, source: str, findings: Findings) -> str:
    """把比较结果写成命令行输出。

    Args:
        revision: 基线提交号。
        source: 基线来源的文字说明。
        findings: 比较结果。

    Returns:
        多行文字：基线、说明、放宽项与结论。
    """
    lines = [f"质量棘轮：基线 {revision}（{source}），与当前工作区比较"]
    lines += [f"说明：{note}" for note in findings.notes]
    lines += [f"放宽：{loosening.render()}" for loosening in findings.loosenings]
    if findings.loosenings:
        lines.append(
            f"质量棘轮未通过：{len(findings.loosenings)} 项规则比基线更宽。整改代码，"
            "或按 docs/governance/coding-standard.md 第 10.3 节申请例外。"
        )
    else:
        lines.append("质量棘轮通过：没有规则比基线更宽")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """命令行入口。

    Args:
        argv: 去掉程序名后的命令行参数；`None` 时读取 `sys.argv`。

    Returns:
        进程退出码：0 没有放宽；1 有未登记的放宽；2 无法确定基线或无法解析比较对象。
    """
    parser = argparse.ArgumentParser(description="质量棘轮：规则只能收紧，不能放宽。")
    parser.add_argument("--base", default="", help="基线提交；为空、全零或不存在时使用分叉点")
    parser.add_argument("--fallback-ref", default="origin/main", help="计算分叉点用的引用")
    arguments = parser.parse_args(argv)
    try:
        revision, source = resolve_base_revision(ROOT, arguments.base, arguments.fallback_ref)
        findings = compare_snapshots(GitRevision(ROOT, revision), WorkingTree(ROOT))
    except RatchetError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    print(render_findings(revision, source, findings))
    return 1 if findings.loosenings else 0


if __name__ == "__main__":
    sys.exit(main())
