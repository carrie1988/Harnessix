"""质量棘轮的比较规则：结果类型、例外清单与检查器集合、ruff 与 mypy 设置。

本模块只做比较，不读 Git：调用方（`scripts/quality_ratchet.py`）把基线提交与当前工作区包装成
`Snapshot` 传进来，比较结果累积在 `Findings` 中。可读性策略的比较与例外登记的放行在入口脚本里。
各项比较规则的完整说明见 `scripts/quality_ratchet.py` 的模块文档字符串与 ADR 0190 第3版。
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Protocol

# ruff 与 mypy 设置所在的文件。
PYPROJECT_PATH = "pyproject.toml"
# 报告中表示“基线里没有这一项”或“当前已没有这一项”的占位文字。
ABSENT = "（无）"
# 解析集合字面量时会被展开的包装调用，例如 `frozenset({...})`。
CONTAINER_CALLS = frozenset({"frozenset", "set", "tuple", "list"})
# ruff 未设置 `select` 时默认选中的规则（ruff 0.x 文档中的默认值）。
RUFF_DEFAULT_SELECT = ("E4", "E7", "E9", "F")
# ruff 未设置 `line-length` 时的默认行宽，单位是字符。
RUFF_DEFAULT_LINE_LENGTH = 88
# ruff 规则码与选择器的形式：大写字母前缀加可选数字，例如 `E`、`E501`、`UP006`、`C90`。
RULE_CODE = re.compile(r"^([A-Z]+)(\d*)$")
# Pylint 规则码在 `PL` 后再接一个类别字母（`C`/`E`/`R`/`W`）；选择器 `PL` 覆盖这里的全部前缀。
PYLINT_CATEGORIES = frozenset({"PL", "PLC", "PLE", "PLR", "PLW"})
# mypy `follow_imports` 取值的宽松程度：数值越大越宽松，`silent` 与 `skip` 会隐藏被导入模块的错误。
FOLLOW_IMPORTS_LOOSENESS = {"normal": 0, "error": 0, "silent": 1, "skip": 2}
# 会覆盖 `pyproject.toml` 中 ruff 设置的文件名：ruff 按目录逐级查找，任何目录中的这些文件都生效。
RUFF_CONFIG_NAMES = frozenset({"ruff.toml", ".ruff.toml"})
# mypy 优先于 `pyproject.toml` 读取的仓库根目录配置文件。
MYPY_CONFIG_PATHS = frozenset({"mypy.ini", ".mypy.ini"})


@dataclass(frozen=True, slots=True)
class MypyFlag:
    """一个布尔型 mypy 开关的严格方向与默认值。

    Attributes:
        stricter: 更严格的取值；从它变为另一个值算放宽。
        default: 未设置、也没有被 `strict = true` 隐含时 mypy 采用的值。
        implied_by_strict: `strict = true` 时是否隐含为 `stricter`。
    """

    stricter: bool
    default: bool
    implied_by_strict: bool


# 参与比较的 mypy 布尔开关（取值含义见 mypy 文档）。`implied_by_strict` 为真的开关由
# `strict = true` 隐含，与 mypy 1.20 `--help` 中 `--strict` 列出的开关一致；其余开关需要单独设置，
# 未设置时取 `default`。
MYPY_FLAGS: dict[str, MypyFlag] = {
    "strict": MypyFlag(stricter=True, default=False, implied_by_strict=False),
    **{
        name: MypyFlag(stricter=True, default=False, implied_by_strict=True)
        for name in (
            "disallow_any_generics",
            "disallow_subclassing_any",
            "disallow_untyped_calls",
            "disallow_untyped_defs",
            "disallow_incomplete_defs",
            "check_untyped_defs",
            "disallow_untyped_decorators",
            "warn_redundant_casts",
            "warn_unused_ignores",
            "warn_return_any",
            "strict_equality",
            "strict_bytes",
            "extra_checks",
        )
    },
    "implicit_reexport": MypyFlag(stricter=False, default=True, implied_by_strict=True),
    "strict_optional": MypyFlag(stricter=True, default=True, implied_by_strict=False),
    "warn_no_return": MypyFlag(stricter=True, default=True, implied_by_strict=False),
    **{
        name: MypyFlag(stricter=True, default=False, implied_by_strict=False)
        for name in (
            "disallow_any_unimported",
            "disallow_any_expr",
            "disallow_any_decorated",
            "disallow_any_explicit",
            "warn_unreachable",
            "local_partial_types",
            "warn_unused_configs",
        )
    },
    **{
        name: MypyFlag(stricter=False, default=False, implied_by_strict=False)
        for name in (
            "implicit_optional",
            "ignore_missing_imports",
            "ignore_errors",
            "allow_untyped_globals",
            "allow_redefinition",
        )
    },
}


class RatchetError(Exception):
    """无法完成比较时抛出：基线无法确定，或比较对象无法解析。

    `scripts/quality_ratchet.py` 的 `main` 捕获它，打印原因并以退出码 2 结束。
    """


class Snapshot(Protocol):
    """一组只读的仓库文件：基线提交中的文件，或当前工作区中的文件。"""

    def read(self, path: str) -> str | None:
        """读取一个文件的文本。

        Args:
            path: 仓库相对路径，使用 `/` 分隔。

        Returns:
            UTF-8 解码后的文本；文件不存在时返回 `None`。
        """
        ...

    def paths(self) -> frozenset[str]:
        """列出全部文件。

        Returns:
            仓库相对路径的集合，使用 `/` 分隔。
        """
        ...


@dataclass(frozen=True, slots=True)
class Loosening:
    """一项放宽：某条规则比基线提交中的同一条规则更宽。

    Attributes:
        check: 检查项标识，例如 `readability.approved_oversized_symbols`、`ruff.ignore`；
            例外登记按它与 `entry` 匹配。
        path: 被放宽的规则所在的文件，仓库相对路径。
        entry: 被放宽的条目，例如符号 ID、阈值名、ruff 规则码。
        old: 基线中的值；基线中没有该条目时为 `ABSENT`。
        new: 当前的值；当前已没有该条目时为 `ABSENT`。
    """

    check: str
    path: str
    entry: str
    old: str
    new: str

    def render(self) -> str:
        """返回一行人可读的描述。

        Returns:
            形如 `文件: 检查项 条目: 旧值 → 新值` 的字符串。
        """
        return f"{self.path}: {self.check} {self.entry}: {self.old} → {self.new}"


@dataclass
class Findings:
    """一次比较的结果，由各项比较依次追加。

    Attributes:
        loosenings: 放宽项，按发现顺序排列；非空时脚本以退出码 1 结束。
        notes: 不阻断的说明：沿用的批准值、阈值收紧后新增的条目、按例外登记放行的放宽、跳过的比较。
    """

    loosenings: list[Loosening] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def loosen(self, check: str, path: str, entry: str, old: object, new: object) -> None:
        """记录一项放宽。

        Args:
            check: 检查项标识。
            path: 规则所在文件。
            entry: 被放宽的条目。
            old: 基线中的值，按 `str` 转成文字。
            new: 当前的值，按 `str` 转成文字。
        """
        self.loosenings.append(Loosening(check, path, entry, str(old), str(new)))


@dataclass(frozen=True, slots=True)
class CollectionRule:
    """一个只能朝一个方向变化的字面量集合：例外清单只能减少，检查范围与检查规则只能增加。

    Attributes:
        check: 检查项标识，例如 `module_layers.APPROVED_EXCEPTIONS`。
        path: 定义集合的 Python 文件，仓库相对路径。
        name: 模块级变量名。
        view: 比较集合的哪一部分：`keys` 为字典的键；`members` 为集合、列表或元组的成员；
            `items` 为字典的键值对，值是集合时展开为“键: 成员”。
        forbidden: 哪个方向算放宽：`additions`（出现新成员）或 `removals`（成员减少）。
    """

    check: str
    path: str
    name: str
    view: str
    forbidden: str


# 参与比较的例外清单与检查器规则集合。例外清单、豁免集合只能减少；检查根目录与单位规则只能增加。
COLLECTION_RULES = (
    # 词汇模块对运行时模块的已知导入例外（词汇层门禁）。
    CollectionRule(
        "module_layers.APPROVED_EXCEPTIONS",
        "tests/governance/test_module_layers.py",
        "APPROVED_EXCEPTIONS",
        "keys",
        "additions",
    ),
    # 暂不改名的单位错配合同字段（单位命名门禁）。
    CollectionRule(
        "unit_names.KEPT_CONTRACT_FIELDS",
        "tests/governance/test_unit_names.py",
        "KEPT_CONTRACT_FIELDS",
        "keys",
        "additions",
    ),
    # 允许直接打开 SQLite 连接的模块（SQLite 单一入口门禁）。
    CollectionRule(
        "sqlite_entry_point._ALLOWED",
        "tests/governance/test_sqlite_entry_point.py",
        "_ALLOWED",
        "keys",
        "additions",
    ),
    # 允许出现旧模块名的文件（模块搬家门禁）。
    CollectionRule(
        "vocabulary_layer._ALLOWED",
        "tests/governance/test_vocabulary_layer.py",
        "_ALLOWED",
        "members",
        "additions",
    ),
    # 注释检查器的四个豁免集合：成员越多，要求完整注释的函数越少。
    *(
        CollectionRule(
            f"comment_check.{name}", "scripts/code_comment_check.py", name, "members", "additions"
        )
        for name in (
            "DUNDERS_WITH_FIXED_MEANING",
            "DOCSTRING_ONLY_DECORATORS",
            "PYDANTIC_HOOK_DECORATORS",
            "NO_VALUE_ANNOTATIONS",
        )
    ),
    # 注释检查器默认检查的源码根目录。
    CollectionRule(
        "comment_check.DEFAULT_ROOTS",
        "scripts/code_comment_check.py",
        "DEFAULT_ROOTS",
        "members",
        "removals",
    ),
    # 单位命名检查器的检查根目录与识别规则：成员越少，能发现的错配越少。
    *(
        CollectionRule(f"unit_check.{name}", "scripts/unit_name_check.py", name, view, "removals")
        for name, view in (
            ("DEFAULT_ROOTS", "members"),
            ("UNIT_SUFFIXES", "items"),
            ("INCOMPATIBLE_UNITS", "items"),
            ("STR_BUILTINS", "members"),
            ("STR_RESULT_METHODS", "members"),
        )
    ),
)


def _assigned_value(tree: ast.Module, name: str) -> ast.expr | None:
    """找到模块体中给某个名字赋值的表达式。

    Args:
        tree: 模块的语法树。
        name: 变量名。

    Returns:
        第一条 `name = ...` 或 `name: T = ...` 语句右侧的表达式；没有时返回 `None`。
    """
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return node.value
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == name and node.value is not None:
                return node.value
    return None


def _render_literal(node: ast.expr) -> str:
    """把一个表达式写成用于比较和输出的文字。

    Args:
        node: 集合成员、字典键或值。

    Returns:
        字符串字面量为字符串本身；其他字面量为 `repr` 结果；不是字面量的表达式（例如
        `ROOT / "src"`）为 `ast.unparse` 的源码文本。
    """
    try:
        value = ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return ast.unparse(node)
    return value if isinstance(value, str) else repr(value)


def _sequence_members(node: ast.expr) -> list[str] | None:
    """取出集合、列表或元组字面量的成员，`frozenset({...})` 这类包装调用会被展开。

    Args:
        node: 要解析的表达式。

    Returns:
        每个成员的文字形式；表达式不是这几种字面量时返回 `None`。
    """
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id in CONTAINER_CALLS and len(node.args) <= 1 and not node.keywords:
            return _sequence_members(node.args[0]) if node.args else []
    if isinstance(node, ast.Set | ast.List | ast.Tuple):
        return [_render_literal(element) for element in node.elts]
    return None


def _literal_members(node: ast.expr, view: str) -> list[str]:
    """按比较视图取出一个集合字面量的成员。

    Args:
        node: 变量右侧的表达式。
        view: `keys`、`members` 或 `items`，含义见 `CollectionRule.view`。

    Returns:
        成员的文字形式列表。

    Raises:
        RatchetError: 表达式不是可以静态解析的字典、集合、列表或元组时抛出。
    """
    if isinstance(node, ast.Dict):
        keys = [
            _render_literal(key) if key is not None else f"**{ast.unparse(value)}"
            for key, value in zip(node.keys, node.values, strict=True)
        ]
        if view == "keys":
            return keys
        members: list[str] = []
        for key, value in zip(keys, node.values, strict=True):
            inner = _sequence_members(value)
            values = inner if inner is not None else [_render_literal(value)]
            members.extend(f"{key}: {item}" for item in values)
        return members
    members_or_none = _sequence_members(node)
    if members_or_none is None:
        raise RatchetError(f"无法按字面量解析: {ast.unparse(node)[:120]}")
    return members_or_none


def collection_members(text: str | None, rule: CollectionRule) -> frozenset[str] | None:
    """读取一个文件中某条规则所指集合的成员。

    Args:
        text: Python 源码；文件不存在时为 `None`。
        rule: 要读取的集合。

    Returns:
        成员集合；文件不存在或文件中没有这个变量时返回 `None`。

    Raises:
        RatchetError: 变量存在但不是可以静态解析的字面量时由 `_literal_members` 抛出。
    """
    if text is None:
        return None
    value = _assigned_value(ast.parse(text), rule.name)
    if value is None:
        return None
    return frozenset(_literal_members(value, rule.view))


def compare_collection(
    rule: CollectionRule, base: Snapshot, head: Snapshot, findings: Findings
) -> None:
    """比较一个集合在基线与当前的成员，按规则的方向记录放宽。

    Args:
        rule: 要比较的集合。
        base: 基线提交中的文件。基线中没有这个集合时跳过并记一条说明（规则引入之前的基线）。
        head: 当前的文件。当前没有这个集合（文件或变量被删除）时记为放宽：检查本身被移除了。
        findings: 接收放宽与说明。
    """
    old = collection_members(base.read(rule.path), rule)
    if old is None:
        findings.notes.append(f"基线中没有 {rule.path} 的 {rule.name}，跳过")
        return
    new = collection_members(head.read(rule.path), rule)
    if new is None:
        findings.loosen(rule.check, rule.path, rule.name, "存在", "已删除")
        return
    if rule.forbidden == "additions":
        for member in sorted(new - old):
            findings.loosen(rule.check, rule.path, member, ABSENT, "新增")
    else:
        for member in sorted(old - new):
            findings.loosen(rule.check, rule.path, member, "存在", "已删除")


def selector_covers(selector: str, code: str) -> bool:
    """判断一个 ruff 规则选择器是否覆盖另一个规则码或更窄的选择器。

    规则码由字母前缀（区分检查器）和数字组成；选择器覆盖字母前缀相同、数字以选择器数字开头的规则。
    `ALL` 覆盖全部规则；`PL` 覆盖 `PLC`、`PLE`、`PLR`、`PLW` 四类 Pylint 规则。字母前缀不同
    即不覆盖，所以 `B`（bugbear）不覆盖 `BLE`（blind-except）。

    Args:
        selector: 选择器，例如 `E`、`E5`、`ALL`。
        code: 规则码或选择器，例如 `E501`。

    Returns:
        `selector` 选中的规则包含 `code` 代表的全部规则时为真。
    """
    if selector == "ALL":
        return True
    selector_match, code_match = RULE_CODE.match(selector), RULE_CODE.match(code)
    if selector_match is None or code_match is None:
        return selector == code
    selector_letters, selector_digits = selector_match.groups()
    code_letters, code_digits = code_match.groups()
    if selector_letters == "PL" and not selector_digits:
        return code_letters in PYLINT_CATEGORIES
    return selector_letters == code_letters and code_digits.startswith(selector_digits)


def _covered(code: str, selectors: Iterable[str]) -> bool:
    """判断一个规则码是否被一组选择器中的任何一个覆盖。

    Args:
        code: 规则码或选择器。
        selectors: 选择器集合。

    Returns:
        至少一个选择器覆盖 `code` 时为真。
    """
    return any(selector_covers(selector, code) for selector in selectors)


def _as_list(value: object) -> list[str]:
    """把配置中“字符串或字符串列表”的取值统一成列表。

    Args:
        value: 配置值；`None` 表示未设置。

    Returns:
        未设置时为空列表，单个字符串时为只含它的列表，列表时为其字符串形式。
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable):
        return [str(item) for item in value]
    return [str(value)]


def _ruff_lint_settings(ruff: dict[str, Any]) -> dict[str, Any]:
    """合并 ruff 的旧式顶层规则设置与 `[tool.ruff.lint]` 中的设置，后者优先。

    Args:
        ruff: `[tool.ruff]` 表。

    Returns:
        合并后的规则设置。
    """
    return {**ruff, **ruff.get("lint", {})}


def _per_file_ignores(lint: dict[str, Any]) -> dict[str, set[str]]:
    """合并 `per-file-ignores` 与 `extend-per-file-ignores`。

    Args:
        lint: `_ruff_lint_settings` 的结果。

    Returns:
        文件模式到被忽略规则码集合的映射。
    """
    merged: dict[str, set[str]] = {}
    for key in ("per-file-ignores", "extend-per-file-ignores"):
        for pattern, codes in lint.get(key, {}).items():
            merged.setdefault(pattern, set()).update(_as_list(codes))
    return merged


def _ruff_limits(ruff: dict[str, Any]) -> dict[str, int]:
    """收集 ruff 的数值上限：行宽与各检查器设置中以 `max-` 开头的整数。

    Args:
        ruff: `[tool.ruff]` 表。

    Returns:
        设置名到数值的映射；行宽为 `line-length`（未设置时为 ruff 默认值），检查器设置写作
        `检查器.键`，只包含显式设置的项。
    """
    limits = {"line-length": int(ruff.get("line-length", RUFF_DEFAULT_LINE_LENGTH))}
    for table, settings in _ruff_lint_settings(ruff).items():
        if not isinstance(settings, dict):
            continue
        for key, value in settings.items():
            if key.startswith("max-") and isinstance(value, int):
                limits[f"{table}.{key}"] = value
    return limits


def _ruff_selection(lint: dict[str, Any]) -> set[str]:
    """取出选中的规则：`select`（未设置时为 ruff 默认值）加 `extend-select`。

    Args:
        lint: `_ruff_lint_settings` 的结果。

    Returns:
        选择器集合。
    """
    return set(lint.get("select", RUFF_DEFAULT_SELECT)) | set(lint.get("extend-select", ()))


def _ruff_ignored(lint: dict[str, Any]) -> set[str]:
    """取出整体忽略的规则：`ignore` 加 `extend-ignore`。

    Args:
        lint: `_ruff_lint_settings` 的结果。

    Returns:
        选择器集合。
    """
    return set(lint.get("ignore", ())) | set(lint.get("extend-ignore", ()))


def _ruff_excluded(ruff: dict[str, Any]) -> set[str]:
    """取出不做检查的路径模式：`exclude`、`extend-exclude` 与 `lint.exclude`。

    Args:
        ruff: `[tool.ruff]` 表。

    Returns:
        路径模式集合。
    """
    return {
        *_as_list(ruff.get("exclude")),
        *_as_list(ruff.get("extend-exclude")),
        *_as_list(ruff.get("lint", {}).get("exclude")),
    }


def compare_ruff(old: dict[str, Any], new: dict[str, Any], findings: Findings) -> None:
    """比较两份 `[tool.ruff]` 设置。

    放宽：选中的规则不再被选中且没有被其他选择器覆盖；新增忽略的规则（整体或按文件）且原来没有被
    忽略；新增排除路径；行宽或 `max-*` 上限调高。新增的 `max-*` 设置无法与 ruff 的默认值比较，
    只记说明。

    Args:
        old: 基线的 `[tool.ruff]` 表；未设置时为空字典。
        new: 当前的 `[tool.ruff]` 表；未设置时为空字典。
        findings: 接收放宽与说明。
    """
    old_lint, new_lint = _ruff_lint_settings(old), _ruff_lint_settings(new)
    new_selection, old_ignored = _ruff_selection(new_lint), _ruff_ignored(old_lint)
    for selector in sorted(_ruff_selection(old_lint) - new_selection):
        if not _covered(selector, new_selection):
            findings.loosen("ruff.select", PYPROJECT_PATH, selector, "选中", "不再选中")
    for selector in sorted(_ruff_ignored(new_lint) - old_ignored):
        if not _covered(selector, old_ignored):
            findings.loosen("ruff.ignore", PYPROJECT_PATH, selector, ABSENT, "忽略")
    _compare_per_file_ignores(_per_file_ignores(old_lint), _per_file_ignores(new_lint), findings)
    for pattern in sorted(_ruff_excluded(new) - _ruff_excluded(old)):
        findings.loosen("ruff.exclude", PYPROJECT_PATH, pattern, ABSENT, "排除")
    _compare_limits(_ruff_limits(old), _ruff_limits(new), findings)


def _compare_per_file_ignores(
    old: dict[str, set[str]], new: dict[str, set[str]], findings: Findings
) -> None:
    """比较按文件忽略的规则：某个文件模式新增了原来没有被忽略的规则即为放宽。

    Args:
        old: 基线的文件模式到规则码集合。
        new: 当前的文件模式到规则码集合。
        findings: 接收放宽。
    """
    for pattern, codes in sorted(new.items()):
        previous = old.get(pattern, set())
        for code in sorted(codes - previous):
            if not _covered(code, previous):
                findings.loosen(
                    "ruff.per-file-ignores", PYPROJECT_PATH, f"{pattern}: {code}", ABSENT, "忽略"
                )


def _compare_limits(old: dict[str, int], new: dict[str, int], findings: Findings) -> None:
    """比较 ruff 的数值上限：调高即为放宽。

    `pycodestyle.max-line-length` 未设置时等于 `line-length`，基线没有显式设置时按基线行宽比较；
    其他新增的 `max-*` 设置无法与 ruff 的默认值比较，只记说明。

    Args:
        old: 基线的上限，由 `_ruff_limits` 得出。
        new: 当前的上限，由 `_ruff_limits` 得出。
        findings: 接收放宽与说明。
    """
    for name, value in sorted(new.items()):
        previous = old.get(name)
        if previous is None and name == "pycodestyle.max-line-length":
            previous = old["line-length"]
        if previous is None:
            findings.notes.append(f"新增 ruff 上限设置 {name} = {value}，无法与默认值比较，请评审")
        elif value > previous:
            findings.loosen("ruff.limits", PYPROJECT_PATH, name, previous, value)


def _mypy_flag_value(mypy: dict[str, Any], name: str, flag: MypyFlag) -> bool:
    """求一个 mypy 布尔开关在全局设置中的实际取值。

    Args:
        mypy: `[tool.mypy]` 表。
        name: 开关名。
        flag: 开关的严格方向与默认值。

    Returns:
        显式设置的值；未设置时，若 `strict = true` 且该开关被 `strict` 隐含则为更严格的值，
        否则为默认值。
    """
    if name in mypy:
        return bool(mypy[name])
    if flag.implied_by_strict and bool(mypy.get("strict", False)):
        return flag.stricter
    return flag.default


def _loose_override_items(name: str, value: object) -> list[str]:
    """列出 `[[tool.mypy.overrides]]` 中一个设置带来的放宽项。

    Args:
        name: 设置名。
        value: 设置值。

    Returns:
        放宽项的文字形式：布尔开关取了不严格的值、`follow_imports` 为 `silent`/`skip`、
        `disable_error_code` 中的每个错误码；其他设置不算放宽，返回空列表。
    """
    if name in MYPY_FLAGS and bool(value) != MYPY_FLAGS[name].stricter:
        return [f"{name} = {str(bool(value)).lower()}"]
    if name == "follow_imports" and FOLLOW_IMPORTS_LOOSENESS.get(str(value), 0) > 0:
        return [f"follow_imports = {value}"]
    if name == "disable_error_code":
        return [f"disable_error_code: {code}" for code in _as_list(value)]
    return []


def _mypy_override_loosenings(mypy: dict[str, Any]) -> set[str]:
    """收集 `[[tool.mypy.overrides]]` 中按模块生效的全部放宽项。

    Args:
        mypy: `[tool.mypy]` 表。

    Returns:
        形如 `模块模式: 放宽项` 的文字集合。
    """
    loosenings: set[str] = set()
    for block in mypy.get("overrides", []):
        for module in _as_list(block.get("module")):
            for name, value in block.items():
                loosenings.update(
                    f"{module}: {item}" for item in _loose_override_items(name, value)
                )
    return loosenings


def _compare_mypy_lists(old: dict[str, Any], new: dict[str, Any], findings: Findings) -> None:
    """比较 mypy 的列表设置。

    `disable_error_code` 与 `exclude` 不能新增成员，`enable_error_code` 不能减少成员。

    Args:
        old: 基线的 `[tool.mypy]` 表。
        new: 当前的 `[tool.mypy]` 表。
        findings: 接收放宽。
    """
    for key in ("disable_error_code", "exclude"):
        for item in sorted(set(_as_list(new.get(key))) - set(_as_list(old.get(key)))):
            findings.loosen(f"mypy.{key}", PYPROJECT_PATH, item, ABSENT, "新增")
    key = "enable_error_code"
    for item in sorted(set(_as_list(old.get(key))) - set(_as_list(new.get(key)))):
        findings.loosen(f"mypy.{key}", PYPROJECT_PATH, item, "存在", "已删除")


def compare_mypy(old: dict[str, Any], new: dict[str, Any], findings: Findings) -> None:
    """比较两份 `[tool.mypy]` 设置。

    放宽：全局布尔开关从更严格的取值变为另一个值（含 `strict = true` 隐含的开关）；`follow_imports`
    变宽松；列表设置变宽（见 `_compare_mypy_lists`）；`overrides` 中新增按模块生效的放宽项
    （见 `_loose_override_items`）。

    Args:
        old: 基线的 `[tool.mypy]` 表；未设置时为空字典。
        new: 当前的 `[tool.mypy]` 表；未设置时为空字典。
        findings: 接收放宽。
    """
    for name, flag in MYPY_FLAGS.items():
        before, after = _mypy_flag_value(old, name, flag), _mypy_flag_value(new, name, flag)
        if before == flag.stricter and after != flag.stricter:
            findings.loosen("mypy.flags", PYPROJECT_PATH, name, before, after)
    before_follow = str(old.get("follow_imports", "normal"))
    after_follow = str(new.get("follow_imports", "normal"))
    if FOLLOW_IMPORTS_LOOSENESS.get(after_follow, 0) > FOLLOW_IMPORTS_LOOSENESS.get(
        before_follow, 0
    ):
        findings.loosen("mypy.flags", PYPROJECT_PATH, "follow_imports", before_follow, after_follow)
    _compare_mypy_lists(old, new, findings)
    for item in sorted(_mypy_override_loosenings(new) - _mypy_override_loosenings(old)):
        findings.loosen("mypy.overrides", PYPROJECT_PATH, item, ABSENT, "新增")


def compare_tool_configuration(base: Snapshot, head: Snapshot, findings: Findings) -> None:
    """比较 `pyproject.toml` 中的 ruff 与 mypy 设置。

    Args:
        base: 基线提交中的文件。基线中没有 `pyproject.toml` 时跳过并记一条说明。
        head: 当前的文件。当前没有 `pyproject.toml` 时按空设置比较（全部放宽都会被报告）。
        findings: 接收放宽与说明。
    """
    base_text = base.read(PYPROJECT_PATH)
    if base_text is None:
        findings.notes.append(f"基线中没有 {PYPROJECT_PATH}，跳过 ruff 与 mypy 设置比较")
        return
    old_tools = tomllib.loads(base_text).get("tool", {})
    new_tools = tomllib.loads(head.read(PYPROJECT_PATH) or "").get("tool", {})
    compare_ruff(old_tools.get("ruff", {}), new_tools.get("ruff", {}), findings)
    compare_mypy(old_tools.get("mypy", {}), new_tools.get("mypy", {}), findings)


def overriding_config_files(snapshot: Snapshot) -> set[str]:
    """列出会覆盖根目录 `pyproject.toml` 中 ruff 或 mypy 设置的配置文件。

    Args:
        snapshot: 要查找的文件组。

    Returns:
        任意目录下的 `ruff.toml`/`.ruff.toml`，子目录中含 `[tool.ruff` 的 `pyproject.toml`，以及仓库
        根目录的 `mypy.ini`/`.mypy.ini`。
    """
    found: set[str] = set()
    for path in snapshot.paths():
        name = PurePosixPath(path).name
        if name in RUFF_CONFIG_NAMES or path in MYPY_CONFIG_PATHS:
            found.add(path)
        elif name == PYPROJECT_PATH and path != PYPROJECT_PATH:
            if "[tool.ruff" in (snapshot.read(path) or ""):
                found.add(path)
    return found


def compare_config_files(base: Snapshot, head: Snapshot, findings: Findings) -> None:
    """新出现的覆盖性配置文件记为放宽：它们可以在根目录设置之外另立更宽的规则。

    Args:
        base: 基线提交中的文件。
        head: 当前的文件。
        findings: 接收放宽。
    """
    for path in sorted(overriding_config_files(head) - overriding_config_files(base)):
        findings.loosen("lint.config_files", path, path, ABSENT, "新增")
