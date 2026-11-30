"""源码注释完整性门禁：函数、类、字段、常量与模块级变量都必须有完整注释。

规则与检查器见 `scripts/code_comment_check.py` 和
`docs/governance/documentation-standard.md` 第 15 节。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

# 仓库根目录。
ROOT = Path(__file__).parents[2]


def _checker() -> ModuleType:
    """按文件路径加载 `scripts/code_comment_check.py`（`scripts` 不是可导入的包）。

    Returns:
        已执行的检查器模块。
    """
    path = ROOT / "scripts" / "code_comment_check.py"
    spec = importlib.util.spec_from_file_location("harnessix_code_comment_check", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _problems_in(tmp_path: Path, source: str) -> list[str]:
    """检查一段写入临时目录的源码。

    Args:
        tmp_path: pytest 提供的临时目录，作为检查根目录。
        source: 要检查的模块源码。

    Returns:
        每个问题一行，形如 `sample.py:行号 名字: 类别`。
    """
    (tmp_path / "sample.py").write_text(source, encoding="utf-8")
    return [problem.render() for problem in _checker().find_problems([tmp_path])]


def test_repository_sources_are_fully_commented() -> None:
    checker = _checker()
    problems = checker.find_problems(list(checker.DEFAULT_ROOTS))

    assert [problem.render() for problem in problems][:50] == []


def test_function_needs_docstring_every_parameter_and_returns(tmp_path: Path) -> None:
    source = '''
def undocumented(a):
    return a


def partial(a, b, *rest, **options) -> int:
    """做一件事。

    Args:
        a: 第一个值。
    """
    return 1


def complete(a, *rest, **options) -> int:
    """做一件事。正文里提到 `Args:` 不算节标题。

    Args:
        a: 第一个值。
        *rest: 其余位置参数。
        **options: 选项。

    Returns:
        固定为 1。
    """
    return 1


def no_value(a) -> None:
    """做一件事。

    Args:
        a: 第一个值。
    """
'''
    assert _problems_in(tmp_path, source) == [
        "sample.py:2 def undocumented: no docstring",
        "sample.py:6 def partial: Args missing b,rest,options",
        "sample.py:6 def partial: no Returns section",
    ]


def test_mention_of_a_heading_in_prose_is_not_a_section(tmp_path: Path) -> None:
    source = '''
def summary_mentions_args(a) -> None:
    """检查 `Args:` 节。"""
'''
    assert _problems_in(tmp_path, source) == [
        "sample.py:2 def summary_mentions_args: no Args section",
    ]


def test_plain_class_fields_need_attributes_or_comments(tmp_path: Path) -> None:
    source = '''
from dataclasses import dataclass


class Bare:
    pass


@dataclass
class Point:
    """二维点。

    Attributes:
        x: 横坐标。
    """

    x: int
    # 纵坐标。
    y: int
    z: int
'''
    assert _problems_in(tmp_path, source) == [
        "sample.py:5 class Bare: no docstring",
        "sample.py:20 Point.z: field without description",
    ]


def test_contract_class_uses_comments_not_a_docstring(tmp_path: Path) -> None:
    source = """
from enum import StrEnum

from pydantic import BaseModel


class Base(BaseModel):
    pass


# 一条规则；`name` 是规则名。
class Rule(Base):
    model_config = {"frozen": True}
    name: str
    # 规则的优先级，数值越小越先匹配。
    priority: int
    scope: str


class Mode(StrEnum):
    FAST = "fast"  # 只做静态检查。
    SLOW = "slow"
"""
    assert _problems_in(tmp_path, source) == [
        "sample.py:7 class Base: contract without comment block",
        "sample.py:17 Rule.scope: field without description",
        "sample.py:20 class Mode: contract without comment block",
        "sample.py:22 Mode.SLOW: constant without comment",
    ]


def test_constants_and_module_variables_need_comments(tmp_path: Path) -> None:
    source = """
import logging
from typing import Literal

__all__ = ["LIMIT"]
# 单次读取的上限，单位为字节。
LIMIT = 1024
_RETRIES = 3
Kind = Literal["a", "b"]
logger = logging.getLogger(__name__)  # 本模块的日志记录器。
"""
    assert _problems_in(tmp_path, source) == [
        "sample.py:8 _RETRIES: constant without comment",
        "sample.py:9 Kind: module variable without comment",
    ]


def test_property_overload_and_dunder_need_only_a_docstring(tmp_path: Path) -> None:
    source = '''
from typing import overload


class Box:
    """装一个值的盒子。"""

    @property
    def size(self) -> int:
        """盒子里值的个数，固定为 1。"""
        return 1

    def __eq__(self, other: object) -> bool:
        """两个盒子总是相等。"""
        return True

    @overload
    def get(self, key: int) -> int: ...

    def get(self, key):
        return key
'''
    assert _problems_in(tmp_path, source) == [
        "sample.py:20 def get: no docstring",
    ]
