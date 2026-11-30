"""词汇模块只依赖词汇模块：合同与纯模型不能反过来依赖运行时实现。

词汇模块是`harnessix.domain`与`harnessix.thread`的全部模块，以及任何名为`contracts`或以`_contracts`结尾的
模块。它们被存储、工具和内核共同依赖；一旦它们导入运行时模块，依赖方向就反了，包之间会形成环。

已知的例外逐条登记在`APPROVED_EXCEPTIONS`里，只减不增：新增违例、或登记的例外已经不存在，都会失败。
例外的含义是“这条边应当解开”：被导入的通常是一个纯函数或常量，留在了运行时模块里。
只统计运行期导入；`if TYPE_CHECKING:`下的导入不计。
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src"

# (词汇模块, 被导入的运行时模块): 被导入的内容。
APPROVED_EXCEPTIONS: dict[tuple[str, str], str] = {
    ("harnessix.delivery.contracts", "harnessix.workspace.paths"): "Workspace路径规范化与比较键",
    (
        "harnessix.delivery.trusted_action_contracts",
        "harnessix.delivery.review_jsonl",
    ): "Review文档的JSONL编码",
    ("harnessix.patches.contracts", "harnessix.tools.workspace"): "受限相对路径解析`_parts`",
    (
        "harnessix.product_config.action_contracts",
        "harnessix.product_config.native_shells",
    ): "原生Shell枚举",
    (
        "harnessix.product_config.action_contracts",
        "harnessix.sandbox.native_policy",
    ): "原生沙箱策略取值",
    ("harnessix.product_config.contracts", "harnessix.models.config"): "模型Provider配置",
    (
        "harnessix.product_config.contracts",
        "harnessix.product_config.profile_options",
    ): "Profile选项",
    ("harnessix.product_config.contracts", "harnessix.product_config.runtime_options"): "运行选项",
    ("harnessix.product_config.product_contracts", "harnessix.models.config"): "模型Provider配置",
    (
        "harnessix.product_config.product_contracts",
        "harnessix.product_config.profile_options",
    ): "Profile选项",
    (
        "harnessix.product_config.product_contracts",
        "harnessix.product_config.runtime_options",
    ): "运行选项",
    (
        "harnessix.product_config.workspace_patch_source_contracts",
        "harnessix.workspace.paths",
    ): "Workspace路径规范化与比较键",
    ("harnessix.smoke.contracts", "harnessix.models.config"): "模型Provider配置",
    (
        "harnessix.thread.compaction_reducer",
        "harnessix.context.compaction",
    ): "Compaction计划与候选的重放",
    (
        "harnessix.thread.compaction_reducer",
        "harnessix.context.compaction_window",
    ): "活动摘要窗口内的历史来源",
    ("harnessix.thread.item_reducer", "harnessix.context.tool_result_view"): "模型视图上的历史条目",
    (
        "harnessix.thread.lifecycle",
        "harnessix.context.compaction_window",
    ): "活动摘要窗口内的历史来源",
    ("harnessix.thread.lifecycle", "harnessix.context.tool_result_view"): "模型视图上的历史条目",
    ("harnessix.thread.reducer", "harnessix.context.tool_result_view"): "模型视图上的历史条目",
    (
        "harnessix.thread.turn_reducer",
        "harnessix.context.compaction_window",
    ): "模型历史视图的重算",
    ("harnessix.thread.turn_reducer", "harnessix.context.tool_result_view"): "模型视图上的历史条目",
    ("harnessix.workspace.contracts", "harnessix.workspace.snapshot_fields"): "快照资源字段校验",
    (
        "harnessix.workspace.parent_closure_contracts",
        "harnessix.workspace.parent_closure_paths",
    ): "父目录闭包的路径编码",
    (
        "harnessix.workspace.parent_closure_contracts",
        "harnessix.workspace.parent_closure_wire",
    ): "父目录闭包的规范编码",
    (
        "harnessix.workspace.snapshot_contracts",
        "harnessix.workspace.parent_closure_paths",
    ): "父目录闭包的路径编码",
    (
        "harnessix.workspace.snapshot_contracts",
        "harnessix.workspace.parent_closure_wire",
    ): "父目录闭包的规范编码",
    (
        "harnessix.workspace.snapshot_contracts",
        "harnessix.workspace.snapshot_fields",
    ): "快照资源字段校验",
}


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(SOURCE).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _is_vocabulary(name: str) -> bool:
    parts = name.split(".")
    return (len(parts) >= 2 and parts[1] in {"domain", "thread"}) or (
        parts[-1] == "contracts" or parts[-1].endswith("_contracts")
    )


def _violations() -> set[tuple[str, str]]:
    modules = {
        _module_name(path): path for path in SOURCE.rglob("*.py") if "__pycache__" not in path.parts
    }

    def resolve(target: str) -> str | None:
        parts = target.split(".")
        for size in range(len(parts), 0, -1):
            candidate = ".".join(parts[:size])
            if candidate in modules:
                return candidate
        return None

    found: set[tuple[str, str]] = set()
    for name, path in modules.items():
        if not _is_vocabulary(name):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        typing_only = {
            id(child)
            for node in ast.walk(tree)
            if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test)
            for child in ast.walk(node)
        }
        for node in ast.walk(tree):
            if id(node) in typing_only:
                continue
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("harnessix"):
                targets = [f"{node.module}.{alias.name}" for alias in node.names]
            elif isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names if alias.name.startswith("harnessix")]
            else:
                continue
            for target in targets:
                resolved = resolve(target)
                # 包的`__init__`只做导出，不算运行时实现。
                if (
                    resolved is not None
                    and modules[resolved].name != "__init__.py"
                    and not _is_vocabulary(resolved)
                ):
                    found.add((name, resolved))
    return found


def test_vocabulary_modules_import_only_vocabulary_modules() -> None:
    violations = _violations()
    new = sorted(violations - set(APPROVED_EXCEPTIONS))
    stale = sorted(set(APPROVED_EXCEPTIONS) - violations)
    assert new == [], "词汇模块新增了对运行时模块的导入"
    assert stale == [], "例外已经解开，请从APPROVED_EXCEPTIONS中删除"


def test_the_rule_sees_a_vocabulary_module_importing_a_runtime_module() -> None:
    """规则本身的正控：已登记的例外确实被检测到，说明扫描覆盖了这些模块。"""
    assert set(APPROVED_EXCEPTIONS) <= _violations()
    assert _is_vocabulary("harnessix.thread.reducer")
    assert _is_vocabulary("harnessix.tools.contracts")
    assert not _is_vocabulary("harnessix.tools.workspace")
