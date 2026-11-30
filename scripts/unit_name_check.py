"""检查源码中语法上直接可见的计量单位错配：名字写的单位与赋给它的值的单位不同。

单位按名字的后缀判断（不区分大小写）：

- `*_tokens`：Provider 的真实 Token 数；
- `*_bytes`（含 `*_utf8_bytes`）：字节数；
- `*_chars`：Unicode 字符数（Python `str` 的长度）。

值的单位只认下面几种写法，其余一律视为“单位未知”，不检查：

- `len(<表达式>.encode(...))`：UTF-8 字节数；
- 名字以 `_bytes` 或 `_chars` 结尾的变量或属性（例如 `history_utf8_bytes`、
  `budget.max_output_chars`）；
- `len(<字符串>)`：Unicode 字符数。只有语法上能确定是 `str` 的表达式才算字符串：字符串字面量、
  f-string、`str(...)`/`repr(...)` 调用、`.decode(...)`/`.casefold()`/`.format(...)` 调用、在字符串
  字面量上调用的方法（例如 `"".join(...)`），以及名为 `text` 或以 `_text` 结尾的变量或属性。

报告的错配：

- 赋给 `*_tokens` 的值是 UTF-8 字节数、字符数（`len(<字符串>)`）、字节名字或字符名字；
- 赋给 `*_bytes` 的值是字符数（`len(<字符串>)`）或字符名字；
- 赋给 `*_chars` 的值是 UTF-8 字节数或字节名字。

“赋给”包括：普通赋值与带注解的赋值（变量或属性）、增量赋值（`+=` 等）、海象赋值、元组对元组的
逐项赋值、调用时的关键字参数（`Model(field_tokens=...)`），以及字典字面量中字符串键对应的值
（例如 `model_copy(update={"field_tokens": ...})`）。

不能发现的情况：值经过函数调用、算术运算、`min`/`max` 或中间变量传递时，单位不再“直接可见”，
本检查不追踪这些流向（例如 `x_tokens = estimate(text)`、`x_tokens = a_bytes + 1`）。名字没有单位
后缀的变量也不检查。这些情况由评审按 `docs/governance/documentation-standard.md` 第 15 节与
可读性命名规则判断。

用法：

    python scripts/unit_name_check.py [根目录 ...] [--list]

不带根目录时检查 `src/harnessix`。有错配时退出码为 1；`--list` 逐条打印，否则只打印数量。
已决定暂不改名的持久或公开字段登记在 `tests/governance/test_unit_names.py` 的允许清单里，
本脚本本身不读取允许清单。
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

# 仓库根目录：本脚本位于 `<根>/scripts/` 下。
ROOT = Path(__file__).resolve().parents[1]
# 默认检查的源码根目录：产品包。
DEFAULT_ROOTS = (ROOT / "src" / "harnessix",)
# 单位名到名字后缀的映射；后缀按小写比较，所以常量（`MAX_OUTPUT_CHARS`）与变量同样适用。
UNIT_SUFFIXES = {"tokens": "_tokens", "bytes": "_bytes", "chars": "_chars"}
# 每种目标单位不接受的值单位。
# - `tokens`：字节与字符都不是 Token；
# - `bytes`：字符数不是字节数（含非 ASCII 字符时字节数更大）；
# - `chars`：字节数不是字符数。
INCOMPATIBLE_UNITS = {
    "tokens": frozenset({"bytes", "chars"}),
    "bytes": frozenset({"chars"}),
    "chars": frozenset({"bytes"}),
}
# 调用后结果必定是 `str` 的内置函数。
STR_BUILTINS = frozenset({"str", "repr"})
# 只有 `str` 才有、且返回 `str` 的方法；`bytes.decode` 返回 `str`，也列在这里。
STR_RESULT_METHODS = frozenset({"decode", "casefold", "format", "format_map"})


@dataclass(frozen=True, slots=True)
class UnitMismatch:
    """一处语法上直接可见的单位错配。

    Attributes:
        path: 所在文件相对于仓库根目录的路径（检查根不在仓库内时相对于检查根），使用 `/` 分隔。
        line: 赋值语句、关键字参数或字典键所在的行号，从 1 开始。
        target: 接收值的名字：变量名、属性名、关键字参数名或字典键。
        target_unit: 由 `target` 的后缀得出的单位，`tokens`、`bytes` 或 `chars`。
        value_unit: 由值的写法得出的单位，`bytes` 或 `chars`。
        value: 值的源码文本（`ast.unparse` 的结果），用于定位。
    """

    path: str
    line: int
    target: str
    target_unit: str
    value_unit: str
    value: str

    def render(self) -> str:
        """返回一行便于在编辑器里跳转的错配描述。

        Returns:
            形如 `路径:行号 目标名(目标单位) <- 值(值单位)` 的字符串。
        """
        return (
            f"{self.path}:{self.line} {self.target}({self.target_unit}) "
            f"<- {self.value}({self.value_unit})"
        )


def name_unit(name: str) -> str | None:
    """按名字后缀判断它表示的单位。

    Args:
        name: 变量、属性、参数或字典键的名字，大小写不限。

    Returns:
        `tokens`、`bytes` 或 `chars`；名字没有这三种后缀时返回 `None`。
    """
    lowered = name.lower()
    for unit, suffix in UNIT_SUFFIXES.items():
        if lowered.endswith(suffix):
            return unit
    return None


def identifier_of(node: ast.expr) -> str | None:
    """取变量或属性表达式最后一段的名字。

    Args:
        node: 任意表达式节点。

    Returns:
        `ast.Name` 的名字或 `ast.Attribute` 的属性名；其他表达式返回 `None`。
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def is_str_expression(node: ast.expr) -> bool:
    """判断表达式在语法上是否必定是 `str`（规则见模块文档字符串）。

    Args:
        node: `len(...)` 的参数表达式。

    Returns:
        能从语法确定结果是 `str` 时为 `True`；无法确定时为 `False`。
    """
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.Call):
        function = node.func
        if isinstance(function, ast.Name):
            return function.id in STR_BUILTINS
        if isinstance(function, ast.Attribute):
            receiver_is_literal = isinstance(function.value, ast.Constant) and isinstance(
                function.value.value, str
            )
            return function.attr in STR_RESULT_METHODS or receiver_is_literal
        return False
    name = identifier_of(node)
    return name is not None and (name == "text" or name.endswith("_text"))


def value_unit(node: ast.expr) -> str | None:
    """按值的写法判断它的单位（规则见模块文档字符串）。

    Args:
        node: 赋值、关键字参数或字典项的值表达式。

    Returns:
        `bytes` 或 `chars`；值的单位不能从语法直接看出时返回 `None`。名字以 `_tokens` 结尾的值
        不报告单位，因为本检查只关心字节与字符被当成别的单位使用。
    """
    name = identifier_of(node)
    if name is not None:
        unit = name_unit(name)
        return unit if unit in {"bytes", "chars"} else None
    is_len_call = (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "len"
        and len(node.args) == 1
        and not node.keywords
    )
    if not is_len_call:
        return None
    assert isinstance(node, ast.Call)
    argument = node.args[0]
    is_encode_call = (
        isinstance(argument, ast.Call)
        and isinstance(argument.func, ast.Attribute)
        and argument.func.attr == "encode"
    )
    if is_encode_call:
        return "bytes"
    if is_str_expression(argument):
        return "chars"
    return None


def assignment_pairs(tree: ast.Module) -> Iterator[tuple[str, ast.expr, int]]:
    """列出模块中所有“名字接收一个值”的位置。

    覆盖普通赋值、带注解的赋值、增量赋值、海象赋值、元组对元组的逐项赋值、调用的关键字参数和字典
    字面量的字符串键；目标是变量时取变量名，是属性时取属性名。

    Args:
        tree: 已解析的模块语法树。

    Yields:
        （接收值的名字，值表达式，行号）三元组，按语法树遍历顺序给出。
    """

    def targets_and_values(target: ast.expr, value: ast.expr) -> Iterator[tuple[str, ast.expr]]:
        """把一个赋值目标与值配对；两边是等长元组时逐项配对。

        Args:
            target: 赋值左侧的表达式。
            value: 赋值右侧的表达式。

        Yields:
            （名字，值表达式）二元组；目标既不是名字、属性，也不能与值逐项配对时不产出。
        """
        if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):
            if len(target.elts) == len(value.elts):
                for element_target, element_value in zip(target.elts, value.elts, strict=True):
                    yield from targets_and_values(element_target, element_value)
            return
        name = identifier_of(target)
        if name is not None:
            yield name, value

    for node in ast.walk(tree):
        # 1. 赋值语句：普通、带注解（有值时）、增量与海象赋值。
        if isinstance(node, ast.Assign):
            for target in node.targets:
                for name, value in targets_and_values(target, node.value):
                    yield name, value, node.lineno
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
            for name, value in targets_and_values(node.target, node.value):
                yield name, value, node.lineno
        elif isinstance(node, ast.NamedExpr):
            yield node.target.id, node.value, node.lineno
        # 2. 关键字参数：`Model(field_tokens=...)` 把值赋给同名字段或参数。
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg is not None:
                    yield keyword.arg, keyword.value, keyword.value.lineno
        # 3. 字典字面量：字符串键通常是字段名（例如 `model_copy(update={...})`）。
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    yield key.value, value, key.lineno


def relative_path(path: Path, root: Path) -> str:
    """把文件路径写成相对于仓库根目录的形式；不在仓库内时相对于检查根目录。

    Args:
        path: 被检查的文件。
        root: 本次检查的根目录。

    Returns:
        使用 `/` 分隔的相对路径。
    """
    base = ROOT if path.resolve().is_relative_to(ROOT) else root
    return path.resolve().relative_to(base.resolve()).as_posix()


def find_mismatches(roots: list[Path]) -> list[UnitMismatch]:
    """检查若干根目录下的全部 `.py` 文件，返回全部单位错配。

    Args:
        roots: 要检查的目录；`__pycache__` 下的文件不检查。

    Returns:
        按路径与行号排序的错配列表；没有错配时为空列表。
    """
    mismatches: list[UnitMismatch] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for target, value, line in assignment_pairs(tree):
                target_unit = name_unit(target)
                found_unit = value_unit(value)
                if target_unit is None or found_unit is None:
                    continue
                if found_unit in INCOMPATIBLE_UNITS[target_unit]:
                    mismatches.append(
                        UnitMismatch(
                            path=relative_path(path, root),
                            line=line,
                            target=target,
                            target_unit=target_unit,
                            value_unit=found_unit,
                            value=ast.unparse(value),
                        )
                    )
    return sorted(mismatches, key=lambda item: (item.path, item.line, item.target))


def main(argv: list[str]) -> int:
    """命令行入口：检查给定根目录（默认 `src/harnessix`）并打印结果。

    Args:
        argv: 去掉程序名后的命令行参数；`--list` 表示逐条打印，其余参数是根目录。

    Returns:
        进程退出码：没有错配时为 0，有错配时为 1。
    """
    show_all = "--list" in argv
    roots = [Path(argument) for argument in argv if argument != "--list"] or list(DEFAULT_ROOTS)
    mismatches = find_mismatches(roots)
    if show_all:
        for mismatch in mismatches:
            print(mismatch.render())
    print(f"unit mismatches: {len(mismatches)}")
    return 1 if mismatches else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
