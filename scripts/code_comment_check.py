"""检查源码中的函数、类、字段、常量与模块级变量是否都有完整注释。

规则（`docs/governance/documentation-standard.md` 第 15 节）：

- 函数与方法：必须有文档字符串；`self`/`cls` 以外的每个参数（含 `*args`、
  `**kwargs`）都在 `Args:` 节中出现；有返回值的函数必须有 `Returns:` 或
  `Yields:` 节。`@overload` 桩不检查；`@property`、比较与表示类魔术方法、
  合同类中的 pydantic 校验器与序列化器只要求文档字符串。
- 普通类（不是 pydantic 模型也不是 Enum）：必须有文档字符串；类体里声明的
  每个字段要么在 `Attributes:` 节中出现，要么在字段上一行或行尾有 `#` 注释。
- 合同类（pydantic 模型或 Enum，沿继承链按类名判断）：类文档字符串会成为
  JSON Schema 的 `description`，因此要求类上方有 `#` 注释块；每个字段或枚举
  成员要么有 `#` 注释，要么以反引号形式出现在类上方的注释块中。
  `model_config` 不检查。
- 模块级与类级的全大写名字（常量）以及其他模块级赋值名字（类型别名、
  logger、缓存等）都必须有 `#` 注释。
- 节标题必须写在行首（例如一行以 `Args:` 开头），正文中间提到的节标题不算。

用法：

    python scripts/code_comment_check.py [根目录 ...] [--list]

不带根目录时检查 `src/harnessix`、`packages/harnessix-evals/src/harnessix_evals`
与 `packages/evalkit/src`。有问题时退出码为 1；`--list` 逐条打印问题，否则只
打印按问题类别与顶层包汇总的数量。
"""

from __future__ import annotations

import ast
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

# 仓库根目录：本脚本位于 `<根>/scripts/` 下。
ROOT = Path(__file__).resolve().parents[1]
# 默认检查的源码根目录：产品包与仓库内的两个评测包。
DEFAULT_ROOTS = (
    ROOT / "src" / "harnessix",
    ROOT / "packages" / "harnessix-evals" / "src" / "harnessix_evals",
    ROOT / "packages" / "evalkit" / "src",
)
# 解析合同类继承链时总是扫描的根目录：评测包里的合同类会继承产品包里的基类。
CONTRACT_RESOLUTION_ROOTS = (ROOT / "src" / "harnessix",)
# 合同类的根基类：继承其中任意一个（直接或间接）的类，其文档字符串会进入 JSON Schema。
CONTRACT_ROOT_BASES = frozenset(
    {"BaseModel", "RootModel", "Enum", "StrEnum", "IntEnum", "IntFlag", "Flag"}
)
# 只要求一句文档字符串、不要求 `Args:`/`Returns:` 的魔术方法：
# 它们的参数与返回值含义由 Python 语言规定。
DUNDERS_WITH_FIXED_MEANING = frozenset(
    {
        "__repr__", "__str__", "__hash__", "__eq__", "__ne__", "__lt__", "__le__", "__gt__",
        "__ge__", "__bool__", "__len__", "__iter__", "__contains__", "__enter__", "__exit__",
        "__aenter__", "__aexit__", "__del__", "__post_init__", "__init_subclass__",
        "__getattr__", "__dir__", "__class_getitem__",
    }
)  # fmt: skip
# 只要求文档字符串的装饰器：属性的含义写在一句说明里；pydantic 校验器与序列化器的参数由框架规定。
DOCSTRING_ONLY_DECORATORS = frozenset({"property", "cached_property", "setter"})
# 合同类中只要求文档字符串的 pydantic 装饰器。
PYDANTIC_HOOK_DECORATORS = frozenset(
    {"field_validator", "model_validator", "field_serializer", "model_serializer"}
)
# 声明“不返回值”的返回注解；其他注解都要求 `Returns:` 节。
NO_VALUE_ANNOTATIONS = frozenset({"None", "NoReturn", "Never", "typing.NoReturn"})
# 常量名：全大写字母、数字与下划线，可以带一个前导下划线。
CONSTANT_NAME = re.compile(r"^_?[A-Z][A-Z0-9_]*$")
# 结束 `Args:` 或 `Attributes:` 节的下一个节标题（写在行首）。
NEXT_SECTION = re.compile(
    r"\n[ \t]*(?:Args|Attributes|Returns|Yields|Raises|Example|Examples|Note|Notes):"
)
# 返回值节标题（写在行首）；匹配时在文档字符串前补一个换行，使首行的节标题也能匹配。
RETURNS_SECTION = re.compile(r"\n[ \t]*(?:Returns|Yields):")


@dataclass(frozen=True, slots=True)
class CommentProblem:
    """一处缺失或不完整的注释。

    Attributes:
        path: 问题所在文件相对于所在检查根目录的路径，使用 `/` 分隔。
        line: 问题所在语句的起始行号，从 1 开始。
        symbol: 出问题的名字，例如 `def load_rules`、`class RuleSet`、`RuleSet.rules`、`MAX_RULES`。
        kind: 问题类别，例如 `no docstring`、`no Args section`、`Args missing a,b`。
    """

    path: str
    line: int
    symbol: str
    kind: str

    def render(self) -> str:
        """返回一行便于在编辑器里跳转的问题描述。

        Returns:
            形如 `路径:行号 名字: 问题类别` 的字符串。
        """
        return f"{self.path}:{self.line} {self.symbol}: {self.kind}"


def docstring_section(doc: str, heading: str) -> str | None:
    """取出 Google 风格文档字符串中的一节正文。

    Args:
        doc: 完整的文档字符串（已由 `ast.get_docstring` 去掉缩进）。
        heading: 节标题，不含冒号，例如 `Args`、`Attributes`。

    Returns:
        从标题后到下一个节标题之前的正文；文档字符串中没有这个标题时返回 `None`。
    """
    parts = re.split(rf"(?:^|\n)[ \t]*{re.escape(heading)}:", doc, maxsplit=1)
    if len(parts) == 1:
        return None
    return NEXT_SECTION.split(parts[1])[0]


def names_missing_from_section(section_text: str, names: list[str]) -> list[str]:
    """找出没有在某一节中作为条目开头出现的名字。

    条目的写法是行首（可有缩进）写名字，`*args`、`**kwargs` 可以带星号。

    Args:
        section_text: `docstring_section` 返回的一节正文。
        names: 应当逐个说明的参数名或字段名，按声明顺序排列。

    Returns:
        没有对应条目的名字，保持 `names` 中的顺序；全部都有时返回空列表。
    """
    return [
        name
        for name in names
        if not re.search(rf"(^|\n)\s*\*{{0,2}}{re.escape(name)}\b", section_text)
    ]


def returns_value(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """判断函数是否返回值，从而需要 `Returns:` 或 `Yields:` 节。

    Args:
        function: 要判断的函数定义节点。

    Returns:
        有返回注解时，注解不是 `None`/`NoReturn`/`Never` 即为真；没有返回注解时，函数体内出现带值的
        `return` 即为真。
    """
    if function.returns is None:
        return any(
            isinstance(node, ast.Return) and node.value is not None for node in ast.walk(function)
        )
    return ast.unparse(function.returns) not in NO_VALUE_ANNOTATIONS


def decorator_names(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> set[str]:
    """取出每个装饰器的最后一段名字，不含调用参数。

    Args:
        node: 带装饰器的函数或类定义节点。

    Returns:
        例如 `@functools.cache` 得到 `cache`，`@field_validator("x")` 得到 `field_validator`。
    """
    return {
        ast.unparse(decorator).split("(")[0].split(".")[-1] for decorator in node.decorator_list
    }


def assigned_names(statement: ast.stmt) -> list[str]:
    """取出一条赋值语句绑定的简单名字。

    Args:
        statement: 模块体或类体中的任意语句。

    Returns:
        `x = ...`、`x: T = ...`、`x: T` 绑定的名字；其他语句（包括解包赋值和属性赋值）返回空列表。
    """
    if isinstance(statement, ast.Assign):
        return [target.id for target in statement.targets if isinstance(target, ast.Name)]
    if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
        return [statement.target.id]
    return []


def contract_class_names(trees: list[ast.Module]) -> set[str]:
    """按类名解析哪些类直接或间接继承 pydantic 模型或 Enum。

    流程：
    1. 收集所有类名到其基类最后一段名字的映射（同名类的基类合并）；
    2. 从 `CONTRACT_ROOT_BASES` 出发反复扩展：基类中含有已知合同类的类也是合同类，直到不再增加。

    按名字而不是按导入解析，会把不同模块中同名的类视为同一个类；这让判定偏向“是合同类”，
    最坏结果是要求一个普通类在上方写注释块，而不会漏掉合同类。

    Args:
        trees: 所有参与解析的模块语法树。

    Returns:
        合同类的类名集合。
    """
    bases_by_class: dict[str, set[str]] = defaultdict(set)
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                bases_by_class[node.name] |= {
                    ast.unparse(base).split("[")[0].split(".")[-1] for base in node.bases
                }
    contracts: set[str] = set()
    grew = True
    while grew:
        grew = False
        for name, bases in bases_by_class.items():
            if name not in contracts and bases & (CONTRACT_ROOT_BASES | contracts):
                contracts.add(name)
                grew = True
    return contracts


class SourceFileChecker:
    """检查一个源文件，把发现的问题追加到调用方提供的列表中。

    一个实例只检查一个文件，`check` 只应调用一次。

    Attributes:
        lines: 文件按行拆分后的文本，下标 0 对应第 1 行。
        tree: 文件的语法树。
        relative_path: 文件相对于检查根目录的路径，用于问题描述。
        contracts: `contract_class_names` 解析出的合同类名集合。
        problems: 调用方提供的问题列表，检查结果追加到这里。
    """

    def __init__(
        self, path: Path, root: Path, contracts: set[str], problems: list[CommentProblem]
    ) -> None:
        """读取并解析文件。

        Args:
            path: 要检查的 `.py` 文件。
            root: 检查根目录，问题描述中的路径相对于它。
            contracts: 合同类名集合。
            problems: 接收问题的列表。

        Raises:
            SyntaxError: 文件不是合法的 Python 源码时由 `ast.parse` 抛出。
        """
        text = path.read_text(encoding="utf-8")
        self.lines = text.splitlines()
        self.tree = ast.parse(text)
        self.relative_path = path.relative_to(root).as_posix()
        self.contracts = contracts
        self.problems = problems

    def check(self) -> None:
        """检查模块级名字，然后递归检查所有函数与类。"""
        for statement in self.tree.body:
            for name in assigned_names(statement):
                if name.startswith("__") or self._has_comment(statement):
                    continue
                kind = (
                    "constant without comment"
                    if CONSTANT_NAME.match(name)
                    else "module variable without comment"
                )
                self._report(statement.lineno, name, kind)
        self._check_body(self.tree.body, inside_contract=False)

    def _report(self, line: int, symbol: str, kind: str) -> None:
        """记录一个问题。

        Args:
            line: 问题语句的起始行号。
            symbol: 出问题的名字。
            kind: 问题类别。
        """
        self.problems.append(CommentProblem(self.relative_path, line, symbol, kind))

    def _comment_block_above(self, line: int) -> str | None:
        """取出紧贴在一条语句上方的连续 `#` 注释行，跳过中间的装饰器行。

        Args:
            line: 语句（或其第一个装饰器）的起始行号。

        Returns:
            注释行按原顺序拼接的文本；上一行不是注释时返回 `None`。
        """
        index = line - 2
        while index >= 0 and self.lines[index].strip().startswith("@"):
            index -= 1
        block: list[str] = []
        while index >= 0 and self.lines[index].strip().startswith("#"):
            block.append(self.lines[index])
            index -= 1
        return "\n".join(reversed(block)) if block else None

    def _has_comment(self, statement: ast.stmt) -> bool:
        """判断一条赋值语句是否有上方注释或行尾注释。

        行尾注释只在语句第一行或最后一行中查找“两个空格加 `#`”，以免把字符串里的 `#` 当成注释。

        Args:
            statement: 模块体或类体中的赋值语句。

        Returns:
            有任一种注释时为真。
        """
        if self._comment_block_above(statement.lineno) is not None:
            return True
        first_line = self.lines[statement.lineno - 1]
        last_line = self.lines[(statement.end_lineno or statement.lineno) - 1]
        return "  #" in first_line or "  #" in last_line

    def _check_body(self, body: list[ast.stmt], inside_contract: bool) -> None:
        """检查一个模块体或类体中直接定义的函数与类。

        Args:
            body: 模块或类的语句列表。
            inside_contract: 这些语句是否位于合同类的类体中。
        """
        for statement in body:
            if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef):
                self._check_function(statement, inside_contract)
            elif isinstance(statement, ast.ClassDef):
                self._check_class(statement)

    def _check_class(self, node: ast.ClassDef) -> None:
        """检查类说明、字段说明，然后检查类中的方法与嵌套类。

        Args:
            node: 类定义节点。
        """
        is_contract = node.name in self.contracts
        docstring = ast.get_docstring(node)
        comment_block = self._comment_block_above(node.lineno)
        if is_contract and docstring is None and comment_block is None:
            self._report(node.lineno, f"class {node.name}", "contract without comment block")
        if not is_contract and docstring is None:
            self._report(node.lineno, f"class {node.name}", "no docstring")
        attributes = docstring_section(docstring, "Attributes") if docstring else None
        for statement in node.body:
            for name in assigned_names(statement):
                if name.startswith("__") or name == "model_config":
                    continue
                if not self._is_field_documented(
                    statement, name, is_contract, comment_block, attributes
                ):
                    kind = (
                        "constant without comment"
                        if CONSTANT_NAME.match(name)
                        else "field without description"
                    )
                    self._report(statement.lineno, f"{node.name}.{name}", kind)
        self._check_body(node.body, inside_contract=is_contract)

    def _is_field_documented(
        self,
        statement: ast.stmt,
        name: str,
        is_contract: bool,
        class_comment_block: str | None,
        attributes_section: str | None,
    ) -> bool:
        """判断类体中的一个字段是否已有说明。

        Args:
            statement: 声明字段的赋值语句。
            name: 字段名。
            is_contract: 所在类是否是合同类。
            class_comment_block: 类上方的 `#` 注释块；没有时为 `None`。
            attributes_section: 类文档字符串的 `Attributes:` 节正文；没有时为 `None`。

        Returns:
            字段有 `#` 注释、在合同类的注释块中以反引号出现、或在 `Attributes:` 节中有条目时为真。
        """
        if self._has_comment(statement):
            return True
        if is_contract and class_comment_block is not None and f"`{name}`" in class_comment_block:
            return True
        return attributes_section is not None and not names_missing_from_section(
            attributes_section, [name]
        )

    def _check_function(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef, inside_contract: bool
    ) -> None:
        """检查一个函数或方法的文档字符串、`Args:` 节与 `Returns:` 节。

        Args:
            node: 函数定义节点。
            inside_contract: 函数是否定义在合同类中。
        """
        decorators = decorator_names(node)
        if "overload" in decorators:
            return
        symbol = f"def {node.name}"
        docstring = ast.get_docstring(node)
        if docstring is None:
            self._report(node.lineno, symbol, "no docstring")
            return
        if node.name in DUNDERS_WITH_FIXED_MEANING or decorators & DOCSTRING_ONLY_DECORATORS:
            return
        if inside_contract and decorators & PYDANTIC_HOOK_DECORATORS:
            return
        parameters = documented_parameters(node)
        if parameters:
            args_section = docstring_section(docstring, "Args")
            if args_section is None:
                self._report(node.lineno, symbol, "no Args section")
            elif missing := names_missing_from_section(args_section, parameters):
                self._report(node.lineno, symbol, "Args missing " + ",".join(missing))
        if returns_value(node) and not RETURNS_SECTION.search("\n" + docstring):
            self._report(node.lineno, symbol, "no Returns section")


def documented_parameters(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """列出需要在 `Args:` 节中说明的参数。

    Args:
        node: 函数定义节点。

    Returns:
        按声明顺序排列的参数名，去掉第一个名为 `self`、`cls` 或 `mcs` 的参数，末尾依次加上
        `*args` 与 `**kwargs` 的名字（如果有）。
    """
    arguments = node.args
    names = [arg.arg for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)]
    if names and names[0] in {"self", "cls", "mcs"}:
        names = names[1:]
    names += [arg.arg for arg in (arguments.vararg, arguments.kwarg) if arg is not None]
    return names


def python_files(root: Path) -> list[Path]:
    """列出一个根目录下的全部 Python 源文件。

    Args:
        root: 检查根目录。

    Returns:
        按路径排序的 `.py` 文件，跳过 `__pycache__`。
    """
    return sorted(path for path in root.rglob("*.py") if "__pycache__" not in path.parts)


def find_problems(roots: list[Path]) -> list[CommentProblem]:
    """检查所有根目录下的源文件并返回全部问题。

    流程：
    1. 解析检查根目录与 `CONTRACT_RESOLUTION_ROOTS` 下的全部文件，按类名解析合同类；
    2. 逐个文件检查，问题按根目录、文件路径、行号的顺序排列。

    Args:
        roots: 要检查的根目录；不存在的目录被跳过。

    Returns:
        全部问题；没有问题时为空列表。

    Raises:
        SyntaxError: 任一文件不是合法的 Python 源码时抛出。
    """
    existing_roots = [root for root in roots if root.exists()]
    resolution_roots = {*existing_roots, *CONTRACT_RESOLUTION_ROOTS}
    trees = [
        ast.parse(path.read_text(encoding="utf-8"))
        for root in resolution_roots
        for path in python_files(root)
    ]
    contracts = contract_class_names(trees)
    problems: list[CommentProblem] = []
    for root in existing_roots:
        for path in python_files(root):
            SourceFileChecker(path, root, contracts, problems).check()
    return problems


def summarize(problems: list[CommentProblem]) -> list[str]:
    """把问题按类别和顶层包汇总成几行文字。

    Args:
        problems: `find_problems` 返回的问题。

    Returns:
        第一行是总数，随后每个问题类别一行（`Args missing` 类合并计数），最后一行按顶层包列出数量。
    """
    kinds = Counter(
        "Args missing names" if problem.kind.startswith("Args missing") else problem.kind
        for problem in problems
    )
    packages = Counter(
        problem.path.split("/")[0] if "/" in problem.path else "(root)" for problem in problems
    )
    lines = [f"注释缺失：{len(problems)} 处"]
    lines += [f"  {kind}: {count}" for kind, count in kinds.most_common()]
    lines.append("按包：" + "，".join(f"{name}={count}" for name, count in packages.most_common()))
    return lines


def main(argv: list[str]) -> int:
    """命令行入口。

    Args:
        argv: 去掉程序名后的命令行参数：若干根目录，可选 `--list`。

    Returns:
        进程退出码：没有问题时为 0，有问题时为 1。
    """
    list_each_problem = "--list" in argv
    roots = [Path(arg) for arg in argv if arg != "--list"] or list(DEFAULT_ROOTS)
    problems = find_problems(roots)
    output = [problem.render() for problem in problems] if list_each_problem else []
    output += summarize(problems) if problems else ["注释检查通过"]
    print("\n".join(output))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
