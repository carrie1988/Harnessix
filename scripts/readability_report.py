"""生成并校验 Harnessix 源码可读性与结构治理基线。"""

from __future__ import annotations

import argparse
import ast
import io
import json
import tokenize
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# 报告格式版本。v3 起阈值按文件、类、函数分开给出（ADR 0190 第3版）；v2 起长度按代码行计。
REPORT_VERSION = "harnessix.readability-report/v3"
# 策略格式版本。v2 起阈值按文件、类、函数分开，批准条目带 `kind`，类条目没有复杂度字段。
# 策略文件名仍是 `readability-policy-v1.json`：多份文档与冻结证据按这个路径引用它，
# 格式以本字段为准。
POLICY_VERSION = "harnessix.readability-policy/v2"
# 默认分析的源码根目录：产品包。
DEFAULT_SOURCE_ROOT = Path("src/harnessix")
# 默认读取与写出的策略文件。
DEFAULT_POLICY = Path("governance/readability-policy-v1.json")
# 单个源码文件的代码行上限（代码行口径见 `_code_line_numbers`）。
FILE_LINE_THRESHOLD = 600
# 一个类（含全部方法）的代码行上限；类不计决策复杂度。
CLASS_LINE_THRESHOLD = 100
# 一个函数或方法的代码行上限：60 行，与可读性整改的目标相同。
FUNCTION_LINE_THRESHOLD = 60
# 一个函数或方法的决策复杂度上限：12，口径见 `_DecisionComplexity`。
FUNCTION_DECISION_COMPLEXITY_THRESHOLD = 12
# 必须写明失败与恢复语义的高风险入口。每组列出同一入口的新旧位置，按顺序取第一个仍存在的符号；
# 一组里的符号全部不存在时报告器失败，防止改名绕过检查。
HIGH_RISK_SYMBOL_GROUPS = (
    ("harnessix.thread.reducer:apply_event",),
    ("harnessix.thread.reducer:replay",),
    (
        "harnessix.thread.item_reducer:_start_item",
        "harnessix.thread.reducer:_start_item",
    ),
    (
        "harnessix.thread.turn_reducer:_change_state",
        "harnessix.thread.reducer:_change_state",
    ),
    ("harnessix.agent.runtime:AgentRuntime",),
    (
        "harnessix.agent.runtime:AgentRuntime._accept",
        "harnessix.agent.turn_admission:TurnAdmission.accept",
    ),
    (
        "harnessix.agent.runtime:AgentRuntime._commit",
        "harnessix.agent.kernel_services:KernelServices.commit",
    ),
    (
        "harnessix.agent.runtime:AgentRuntime._drive",
        "harnessix.agent.turn_drive:TurnDriver.drive",
    ),
    ("harnessix.agent.tool_execution:ToolCallExecutor.execute_calls",),
    ("harnessix.agent.turn_finish:TurnFinisher.finish",),
    (
        "harnessix.agent.runtime:AgentRuntime._recover",
        "harnessix.agent.turn_recovery:TurnRecovery.recover",
    ),
    (
        "harnessix.agent.runtime:AgentRuntime._reply_approval",
        "harnessix.agent.approval_replies:ApprovalReplies._reply_approval",
    ),
    (
        "harnessix.agent.runtime:AgentRuntime._run_compaction",
        "harnessix.agent.compaction_runner:CompactionCoordinator._run_compaction",
    ),
    ("harnessix.agent.model_sampling:ModelSampler._sample_events",),
    ("harnessix.delivery.filesystem:WorkspaceTransactionRuntime.publish",),
    ("harnessix.delivery.filesystem:WorkspaceTransactionRuntime.reconcile",),
    ("harnessix.processes.supervisor:SupervisedProcess.refresh",),
    ("harnessix.processes.supervisor:PosixProcessSupervisor.start",),
    ("harnessix.trusted_actions.router:TrustedActionRouter.execute",),
    ("harnessix.trusted_actions.router:TrustedActionRouter.plan",),
)

_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
_DOCUMENTABLE_NODES = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
_IGNORED_TOKENS = {
    tokenize.ENCODING,
    tokenize.ENDMARKER,
    tokenize.INDENT,
    tokenize.DEDENT,
    tokenize.NEWLINE,
    tokenize.NL,
    tokenize.COMMENT,
}


@dataclass(frozen=True)
class ModuleSource:
    """保存一次静态分析所需的模块路径、源码和语法树。

    `code_lines`是含有代码的行号集合（不含注释、空行和文档字符串），文件与符号的长度都按它计。
    """

    name: str
    path: str
    text: str
    tree: ast.Module
    code_lines: frozenset[int]


class _DecisionComplexity(ast.NodeVisitor):
    """计算不穿透嵌套定义的确定性分支复杂度。"""

    def __init__(self, root: ast.AST) -> None:
        self.root = root
        self.score = 1

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node is self.root:
            self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        if node is self.root:
            self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node is self.root:
            self.generic_visit(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        if node is self.root:
            self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        self.score += 1
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        self.score += 1
        self.generic_visit(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self.score += 1
        self.generic_visit(node)

    def visit_While(self, node: ast.While) -> None:
        self.score += 1
        self.generic_visit(node)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self.score += 1
        self.generic_visit(node)

    def visit_comprehension(self, node: ast.comprehension) -> None:
        self.score += 1 + len(node.ifs)
        self.generic_visit(node)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        self.score += max(0, len(node.values) - 1)
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try) -> None:
        self.score += len(node.handlers) + bool(node.orelse) + bool(node.finalbody)
        self.generic_visit(node)

    def visit_TryStar(self, node: ast.TryStar) -> None:
        self.visit_Try(node)

    def visit_Match(self, node: ast.Match) -> None:
        self.score += sum(
            not (isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None)
            for case in node.cases
        )
        self.generic_visit(node)


def _module_name(source_root: Path, path: Path) -> str:
    parts = [source_root.name, *path.relative_to(source_root).with_suffix("").parts]
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _load_modules(source_root: Path) -> dict[str, ModuleSource]:
    modules: dict[str, ModuleSource] = {}
    for path in sorted(source_root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        name = _module_name(source_root, path)
        stable_path = Path("src") / source_root.name / path.relative_to(source_root)
        tree = ast.parse(text, filename=str(path))
        modules[name] = ModuleSource(
            name=name,
            path=stable_path.as_posix(),
            text=text,
            tree=tree,
            code_lines=_code_line_numbers(text, tree),
        )
    return modules


def _docstring_lines(tree: ast.Module) -> set[int]:
    """模块、类和函数文档字符串占用的行号。"""
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        first = node.body[0] if node.body else None
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            lines.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    return lines


def _code_line_numbers(text: str, tree: ast.Module) -> frozenset[int]:
    """返回含有代码的行号：至少有一个代码Token，且不属于文档字符串。

    长度阈值衡量的是要读懂的代码量。注释和文档字符串不计入，补充说明不会让文件或函数“变长”；
    跨多行的字符串字面量（例如提示词常量）每一行都计入。
    """
    token_lines = {
        line
        for token in tokenize.generate_tokens(io.StringIO(text).readline)
        if token.type not in _IGNORED_TOKENS
        for line in range(token.start[0], token.end[0] + 1)
    }
    return frozenset(token_lines - _docstring_lines(tree))


def _logical_lines(text: str) -> int:
    lines = {
        token.start[0]
        for token in tokenize.generate_tokens(io.StringIO(text).readline)
        if token.type not in _IGNORED_TOKENS
    }
    return len(lines)


def _decision_complexity(node: ast.AST) -> int:
    visitor = _DecisionComplexity(node)
    visitor.visit(node)
    return visitor.score


def _symbol_records(module: ModuleSource) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []

    def visit(nodes: Iterable[ast.stmt], parents: tuple[str, ...] = ()) -> None:
        for node in nodes:
            if not isinstance(node, _DOCUMENTABLE_NODES):
                continue
            qualname = ".".join((*parents, node.name))
            end_line = node.end_lineno or node.lineno
            code_lines = sum(1 for line in module.code_lines if node.lineno <= line <= end_line)
            record: dict[str, Any] = {
                "id": f"{module.name}:{qualname}",
                "module": module.name,
                "path": module.path,
                "qualname": qualname,
                "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                "line": node.lineno,
                "lines": code_lines,
                "physical_lines": end_line - node.lineno + 1,
                "documented": ast.get_docstring(node, clean=False) is not None,
            }
            if isinstance(node, _FUNCTION_NODES):
                record["decision_complexity"] = _decision_complexity(node)
            records.append(record)
            if isinstance(node, ast.ClassDef):
                visit(node.body, (*parents, node.name))

    visit(module.tree.body)
    return records


def _literal_all(module: ModuleSource) -> tuple[str, ...] | None:
    for node in module.tree.body:
        value: ast.expr | None = None
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets
        ):
            value = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
        ):
            value = node.value
        if value is None:
            continue
        try:
            names = ast.literal_eval(value)
        except (ValueError, TypeError, SyntaxError):
            raise ValueError(f"{module.path} 的 __all__ 必须是静态字符串序列") from None
        if not isinstance(names, (list, tuple)) or not all(isinstance(name, str) for name in names):
            raise ValueError(f"{module.path} 的 __all__ 必须是静态字符串序列")
        return tuple(names)
    return None


def _public_api(
    modules: dict[str, ModuleSource], symbol_records: list[dict[str, Any]]
) -> tuple[dict[str, list[str]], list[str], list[str]]:
    definitions: dict[tuple[str, str], dict[str, Any]] = {
        (record["module"], record["qualname"]): record
        for record in symbol_records
        if "." not in record["qualname"]
    }
    definition_nodes: dict[tuple[str, str], ast.AST] = {
        (module.name, node.name): node
        for module in modules.values()
        for node in module.tree.body
        if isinstance(node, _DOCUMENTABLE_NODES)
    }
    imports: dict[tuple[str, str], tuple[str, str]] = {}
    for module in modules.values():
        for node in module.tree.body:
            if not isinstance(node, ast.ImportFrom) or not node.module or node.level:
                continue
            for alias in node.names:
                imports[(module.name, alias.asname or alias.name)] = (node.module, alias.name)

    def resolve(module_name: str, name: str) -> tuple[str, str] | None:
        seen: set[tuple[str, str]] = set()
        current = (module_name, name)
        while current not in seen:
            seen.add(current)
            if current in definitions:
                return current
            target = imports.get(current)
            if target is None:
                return None
            current = target
        return None

    def is_data_contract(key: tuple[str, str], seen: frozenset[tuple[str, str]]) -> bool:
        if key in seen:
            return False
        node = definition_nodes[key]
        if not isinstance(node, ast.ClassDef):
            return False
        for base in node.bases:
            if isinstance(base, ast.Subscript):
                base = base.value
            leaf: str | None = None
            if isinstance(base, ast.Name):
                leaf = base.id
            elif isinstance(base, ast.Attribute):
                leaf = base.attr
            if leaf in {"BaseModel", "RootModel", "Enum", "IntEnum", "StrEnum"}:
                return True
            if leaf is None:
                continue
            target = (
                (key[0], leaf)
                if (key[0], leaf) in definition_nodes
                else imports.get((key[0], leaf))
            )
            if target in definition_nodes and is_data_contract(target, seen | {key}):
                return True
        return False

    exports: dict[str, list[str]] = {}
    undocumented: list[str] = []
    contract_types: list[str] = []
    for module_name, module in sorted(modules.items()):
        names = _literal_all(module)
        if names is None:
            continue
        exports[module_name] = sorted(names)
        for name in names:
            key = resolve(module_name, name)
            if key is None:
                continue
            record = definitions[key]
            if is_data_contract(key, frozenset()):
                contract_types.append(f"{module_name}:{name}->{record['id']}")
            elif not record["documented"]:
                undocumented.append(f"{module_name}:{name}->{record['id']}")
    return exports, sorted(undocumented), sorted(contract_types)


def _package_name(module_name: str) -> str:
    parts = module_name.split(".")
    return parts[1] if len(parts) > 1 else "__root__"


def _package_dependencies(modules: dict[str, ModuleSource]) -> list[str]:
    edges: set[tuple[str, str]] = set()
    for module in modules.values():
        source_package = _package_name(module.name)
        for node in ast.walk(module.tree):
            imported: list[str] = []
            if isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                imported = [node.module]
            for target in imported:
                if target != "harnessix" and not target.startswith("harnessix."):
                    continue
                target_package = _package_name(target)
                if source_package != target_package:
                    edges.add((source_package, target_package))
    return [f"{source}->{target}" for source, target in sorted(edges)]


def _dependency_cycles(edges: list[str]) -> list[list[str]]:
    graph: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        source, target = edge.split("->", 1)
        graph[source].add(target)
        graph.setdefault(target, set())

    index = 0
    indices: dict[str, int] = {}
    low_links: dict[str, int] = {}
    stack: list[str] = []
    stacked: set[str] = set()
    components: list[list[str]] = []

    def connect(node: str) -> None:
        nonlocal index
        indices[node] = low_links[node] = index
        index += 1
        stack.append(node)
        stacked.add(node)
        for target in sorted(graph[node]):
            if target not in indices:
                connect(target)
                low_links[node] = min(low_links[node], low_links[target])
            elif target in stacked:
                low_links[node] = min(low_links[node], indices[target])
        if low_links[node] != indices[node]:
            return
        component: list[str] = []
        while True:
            member = stack.pop()
            stacked.remove(member)
            component.append(member)
            if member == node:
                break
        if len(component) > 1:
            components.append(sorted(component))

    for node in sorted(graph):
        if node not in indices:
            connect(node)
    return sorted(components)


def build_report(source_root: Path, *, revision: str | None = None) -> dict[str, Any]:
    """只读取源码并返回排序稳定、与平台无关的治理报告。

    超限判定按种类分开：文件超过 `FILE_LINE_THRESHOLD`，类超过 `CLASS_LINE_THRESHOLD`，函数超过
    `FUNCTION_LINE_THRESHOLD` 或 `FUNCTION_DECISION_COMPLEXITY_THRESHOLD`
    （见 `_is_oversized_symbol`）。

    Args:
        source_root: 要分析的包目录，通常是 `src/harnessix`。
        revision: 写入报告 `source_revision` 的提交号；为 `None` 时报告不带这个字段。

    Returns:
        报告对象：指标定义、阈值、汇总、缺失说明的清单、超限文件与符号、依赖边与依赖环、公共导出快照。

    Raises:
        ValueError: `HIGH_RISK_SYMBOL_GROUPS` 中某一组的符号全部不存在，或某个 `__all__`
            不是静态字符串序列时抛出。
    """
    modules = _load_modules(source_root)
    symbols = [record for module in modules.values() for record in _symbol_records(module)]
    exports, undocumented_exports, public_contract_types = _public_api(modules, symbols)
    symbols_by_id = {record["id"]: record for record in symbols}
    high_risk_symbols = tuple(
        next((symbol_id for symbol_id in group if symbol_id in symbols_by_id), "")
        for group in HIGH_RISK_SYMBOL_GROUPS
    )
    absent_high_risk = [
        " | ".join(group)
        for group, found in zip(HIGH_RISK_SYMBOL_GROUPS, high_risk_symbols, strict=True)
        if not found
    ]
    if absent_high_risk:
        raise ValueError("高风险入口不存在或已改名: " + ", ".join(absent_high_risk))
    undocumented_high_risk = sorted(
        symbol_id for symbol_id in high_risk_symbols if not symbols_by_id[symbol_id]["documented"]
    )
    module_rows = [
        {
            "module": module.name,
            "path": module.path,
            "physical_lines": len(module.text.splitlines()),
            "code_lines": len(module.code_lines),
            "logical_lines": _logical_lines(module.text),
            "documented": ast.get_docstring(module.tree, clean=False) is not None,
        }
        for module in modules.values()
    ]
    package_edges = _package_dependencies(modules)
    report: dict[str, Any] = {
        "spec_version": REPORT_VERSION,
        "metric_definition": {
            "physical_lines": "splitlines 后的源码行数",
            "code_lines": (
                "含有代码Token的行数，不含注释、空行和文档字符串；文件、类与函数的长度阈值按此计"
            ),
            "logical_lines": "至少包含一个非注释、非布局 Token 的源码行数",
            "decision_complexity": (
                "函数基础值1，加 if/for/while/条件表达式/推导式、布尔分支、"
                "try分支和非默认match分支；不穿透嵌套定义"
            ),
            "symbols": "模块顶层类、函数及类方法；不重复统计函数内的嵌套定义",
            "public_api": "源码中静态 __all__ 导出的名称快照",
            "public_behavior": "__all__ 导出且不是Pydantic合同或Enum的可解析类与函数",
            "public_contract_type": (
                "__all__ 导出的Pydantic合同或Enum；语义由字段、校验器及冻结Schema记录"
            ),
            "dependency_cycle": "harnessix 一级包静态导入图的强连通分量",
        },
        "thresholds": {
            "file_lines": FILE_LINE_THRESHOLD,
            "class_lines": CLASS_LINE_THRESHOLD,
            "function_lines": FUNCTION_LINE_THRESHOLD,
            "function_decision_complexity": FUNCTION_DECISION_COMPLEXITY_THRESHOLD,
        },
        "summary": {
            "source_files": len(module_rows),
            "physical_lines": sum(row["physical_lines"] for row in module_rows),
            "code_lines": sum(row["code_lines"] for row in module_rows),
            "logical_lines": sum(row["logical_lines"] for row in module_rows),
            "documented_modules": sum(row["documented"] for row in module_rows),
            "classes": sum(record["kind"] == "class" for record in symbols),
            "documented_classes": sum(
                record["kind"] == "class" and record["documented"] for record in symbols
            ),
            "functions": sum(record["kind"] == "function" for record in symbols),
            "documented_functions": sum(
                record["kind"] == "function" and record["documented"] for record in symbols
            ),
            "public_exports": sum(len(names) for names in exports.values()),
            "public_contract_types": len(public_contract_types),
            "undocumented_public_behavior": len(undocumented_exports),
            "high_risk_callables": len(high_risk_symbols),
            "undocumented_high_risk_callables": len(undocumented_high_risk),
            "package_dependency_edges": len(package_edges),
        },
        "missing_module_docstrings": sorted(
            row["path"] for row in module_rows if not row["documented"]
        ),
        "public_contract_types": public_contract_types,
        "undocumented_public_behavior": undocumented_exports,
        "undocumented_high_risk_callables": undocumented_high_risk,
        "oversized_files": sorted(
            (
                {"path": row["path"], "lines": row["code_lines"]}
                for row in module_rows
                if row["code_lines"] > FILE_LINE_THRESHOLD
            ),
            key=lambda row: row["path"],
        ),
        "oversized_symbols": sorted(
            (record for record in symbols if _is_oversized_symbol(record)),
            key=lambda record: record["id"],
        ),
        "package_dependencies": package_edges,
        "dependency_cycles": _dependency_cycles(package_edges),
        "public_api": exports,
    }
    if revision is not None:
        report["source_revision"] = revision
    return report


def _is_oversized_symbol(record: dict[str, Any]) -> bool:
    """判断一个类或函数是否超过它所属种类的阈值。

    Args:
        record: `_symbol_records` 产出的一条符号记录；`kind` 为 `class` 或 `function`，函数记录带
            `decision_complexity`。

    Returns:
        类超过 `CLASS_LINE_THRESHOLD` 行代码、或函数超过 `FUNCTION_LINE_THRESHOLD` 行代码或
        `FUNCTION_DECISION_COMPLEXITY_THRESHOLD` 决策复杂度时为真。
    """
    if record["kind"] == "class":
        return bool(record["lines"] > CLASS_LINE_THRESHOLD)
    return bool(
        record["lines"] > FUNCTION_LINE_THRESHOLD
        or record["decision_complexity"] > FUNCTION_DECISION_COMPLEXITY_THRESHOLD
    )


def _symbol_approval(record: dict[str, Any]) -> dict[str, Any]:
    """把一个超限符号的当前大小写成策略中的批准条目。

    Args:
        record: 报告 `oversized_symbols` 中的一条记录。

    Returns:
        类为 `{"kind": "class", "max_lines": 当前代码行}`；函数另带
        `"max_decision_complexity": 当前决策复杂度`。批准值就是当前值，之后只能变小。
    """
    if record["kind"] == "class":
        return {"kind": "class", "max_lines": record["lines"]}
    return {
        "kind": "function",
        "max_lines": record["lines"],
        "max_decision_complexity": record["decision_complexity"],
    }


def build_policy(report: dict[str, Any]) -> dict[str, Any]:
    """把已评审的报告转换为只允许债务收敛的精确策略。

    每个超限文件与符号按当前大小批准；批准清单与阈值此后只能收紧，由
    `scripts/quality_ratchet.py` 与基线提交比较后强制执行（ADR 0190 第3版）。

    Args:
        report: `build_report` 返回的报告。

    Returns:
        可直接写入 `governance/readability-policy-v1.json` 的策略对象。
    """
    return {
        "spec_version": POLICY_VERSION,
        "report_spec_version": report["spec_version"],
        "thresholds": report["thresholds"],
        "required_module_docstrings": True,
        "required_public_behavior_docstrings": True,
        "required_high_risk_callable_docstrings": True,
        "approved_oversized_files": {
            item["path"]: item["lines"] for item in report["oversized_files"]
        },
        "approved_oversized_symbols": {
            item["id"]: _symbol_approval(item) for item in report["oversized_symbols"]
        },
        "approved_package_dependencies": report["package_dependencies"],
        "approved_dependency_cycles": report["dependency_cycles"],
        "public_api": report["public_api"],
    }


def _check_documentation(report: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    """检查策略要求的三类文档字符串是否齐全。

    Args:
        report: 当前源码的报告。
        policy: 已接受的策略。

    Returns:
        每类缺失一条错误；策略对应的 `required_*` 开关为假时不检查该类。
    """
    errors: list[str] = []
    if policy.get("required_module_docstrings") and report["missing_module_docstrings"]:
        errors.append("存在无模块说明的源码文件: " + ", ".join(report["missing_module_docstrings"]))
    if policy.get("required_public_behavior_docstrings") and report["undocumented_public_behavior"]:
        errors.append(
            "存在无语义说明的公共行为类或函数: " + ", ".join(report["undocumented_public_behavior"])
        )
    if (
        policy.get("required_high_risk_callable_docstrings")
        and report["undocumented_high_risk_callables"]
    ):
        errors.append(
            "存在无失败/恢复语义说明的高风险入口: "
            + ", ".join(report["undocumented_high_risk_callables"])
        )
    return errors


def _check_oversized_files(report: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    """检查超限文件：未批准的新增、超过批准值的增长，以及已不需要的批准条目。

    Args:
        report: 当前源码的报告。
        policy: 已接受的策略。

    Returns:
        每个问题一条错误。批准条目对应的文件已删除或已降到阈值以内时，要求从策略中删除该条目，
        批准清单因此只会随整改缩小。
    """
    errors: list[str] = []
    approved_files: dict[str, int] = policy.get("approved_oversized_files", {})
    for item in report["oversized_files"]:
        limit = approved_files.get(item["path"])
        if limit is None:
            errors.append(f"新增超大文件: {item['path']} ({item['lines']}行)")
        elif item["lines"] > limit:
            errors.append(f"超大文件继续增长: {item['path']} ({item['lines']}>{limit})")
    stale = sorted(set(approved_files) - {item["path"] for item in report["oversized_files"]})
    if stale:
        errors.append("批准的超大文件已删除或已不超限，请从策略中删除: " + ", ".join(stale))
    return errors


def _symbol_growth_errors(item: dict[str, Any], limit: dict[str, Any]) -> list[str]:
    """比较一个已批准符号的当前大小与批准值。

    Args:
        item: 报告 `oversized_symbols` 中的一条记录。
        limit: 策略中同一符号的批准条目（`_symbol_approval` 的格式）。

    Returns:
        种类不一致时一条“新增”错误（类与函数的批准互不通用）；否则代码行或决策复杂度超过批准值时
        各一条错误；都没有超过时为空列表。
    """
    if limit.get("kind") != item["kind"]:
        return [f"新增超大或高复杂度符号: {item['id']} (种类与批准条目不同)"]
    errors: list[str] = []
    if item["lines"] > limit["max_lines"]:
        errors.append(f"既有热点长度增长: {item['id']} ({item['lines']}>{limit['max_lines']})")
    if item["kind"] == "function" and (
        item["decision_complexity"] > limit["max_decision_complexity"]
    ):
        errors.append(
            f"既有热点复杂度增长: {item['id']} "
            f"({item['decision_complexity']}>{limit['max_decision_complexity']})"
        )
    return errors


def _check_oversized_symbols(report: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    """检查超限的类与函数：未批准的新增、超过批准值的增长，以及已不需要的批准条目。

    Args:
        report: 当前源码的报告。
        policy: 已接受的策略。

    Returns:
        每个问题一条错误。批准条目对应的符号已删除、改名或已降到阈值以内时，要求从策略中删除该条目。
    """
    errors: list[str] = []
    approved_symbols: dict[str, dict[str, Any]] = policy.get("approved_oversized_symbols", {})
    for item in report["oversized_symbols"]:
        limit = approved_symbols.get(item["id"])
        if limit is None:
            errors.append(f"新增超大或高复杂度符号: {item['id']}")
        else:
            errors.extend(_symbol_growth_errors(item, limit))
    stale = sorted(set(approved_symbols) - {item["id"] for item in report["oversized_symbols"]})
    if stale:
        errors.append("批准的超限符号已删除、改名或已不超限，请从策略中删除: " + ", ".join(stale))
    return errors


def _check_dependencies(report: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    """检查一级包依赖边与依赖环是否都在策略批准的范围内。

    Args:
        report: 当前源码的报告。
        policy: 已接受的策略。

    Returns:
        出现未批准的依赖边时一条错误，出现未批准的依赖环时一条错误。
    """
    errors: list[str] = []
    approved_edges = set(policy.get("approved_package_dependencies", ()))
    new_edges = sorted(set(report["package_dependencies"]) - approved_edges)
    if new_edges:
        errors.append("新增一级包依赖边: " + ", ".join(new_edges))
    approved_cycles = {tuple(cycle) for cycle in policy.get("approved_dependency_cycles", ())}
    new_cycles = sorted(
        tuple(cycle) for cycle in report["dependency_cycles"] if tuple(cycle) not in approved_cycles
    )
    if new_cycles:
        errors.append("新增一级包依赖环: " + ", ".join("/".join(cycle) for cycle in new_cycles))
    return errors


def check_report(report: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    """按策略检查报告，一次返回全部违例，避免开发者逐次修复才能看见下一项。

    检查顺序：策略版本 → 阈值 → 文档字符串 → 超限文件 → 超限符号 → 依赖边与依赖环 → 公共导出快照。
    策略版本不是 `POLICY_VERSION` 时只返回这一条错误，其余检查依赖策略格式，不再进行。

    Args:
        report: `build_report` 对当前源码生成的报告。
        policy: 已接受的策略（`governance/readability-policy-v1.json` 的内容）。

    Returns:
        错误描述列表；源码满足策略时为空列表。
    """
    if policy.get("spec_version") != POLICY_VERSION:
        return ["可读性策略版本不受支持"]
    errors: list[str] = []
    if report["thresholds"] != policy.get("thresholds"):
        errors.append("指标阈值与已接受策略不一致")
    errors.extend(_check_documentation(report, policy))
    errors.extend(_check_oversized_files(report, policy))
    errors.extend(_check_oversized_symbols(report, policy))
    errors.extend(_check_dependencies(report, policy))
    if report["public_api"] != policy.get("public_api"):
        errors.append("公共 __all__ 快照变化；必须经独立契约评审并更新策略")
    return errors


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--revision")
    parser.add_argument("--write-report", type=Path)
    parser.add_argument("--write-policy", type=Path)
    parser.add_argument("--policy", type=Path, default=DEFAULT_POLICY)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args()


def main() -> None:
    arguments = _parse_args()
    report = build_report(arguments.source_root, revision=arguments.revision)
    if arguments.write_report is not None:
        _write_json(arguments.write_report, report)
    if arguments.write_policy is not None:
        _write_json(arguments.write_policy, build_policy(report))

    errors: list[str] = []
    if arguments.check:
        policy = json.loads(arguments.policy.read_text(encoding="utf-8"))
        errors.extend(check_report(report, policy))
    if errors:
        for error in errors:
            print(f"ERROR: {error}")
        raise SystemExit(1)
    if not arguments.quiet:
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
