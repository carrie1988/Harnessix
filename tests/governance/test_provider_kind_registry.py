"""模型协议种类只在`harnessix.models`包内登记：包外没有协议种类的字面量，也不点名具体适配器或具体配置类。

新增一种模型协议时，改动应当只落在`harnessix.models`（ADR 0201）：`ProviderKind`加一个取值，
`PROVIDER_KIND_TRAITS`与`PROVIDER_CONSTRUCTORS`各加一条，再加这种协议自己的配置类与适配器模块。产品配置、
配置向导、命令行与冒烟验收按特征（`ProviderKindTraits`）判断、经`create_provider`构造Provider。本测试
防止这些调用方重新写出`if kind == "anthropic"`这样的分支：

1. 三处登记一致：`ProviderKind`的取值、特征表的键、注册表的键完全相同，顺序也相同；
2. `models`包之外，值恰好等于某个协议种类的字符串常量只能出现在`ALLOWED_KIND_DATA`登记的数据常量里；
   比较、`match`分支、字典键、默认参数、类型标注里的字面量都算违例；
3. `models`包之外不出现具体配置类与具体适配器类的名字，也不导入适配器模块。

`ALLOWED_KIND_DATA`登记的是数据而不是分支，例如“服务商预设一律使用哪一种协议”。登记只减不增：新增违例、
或登记的常量已经不存在，都会失败。文档字符串与注释可以提到协议名，它们不是值恰好等于协议种类的常量。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import get_args

from harnessix.models.config import (
    PROVIDER_KIND_TRAITS,
    PROVIDER_KINDS,
    ModelHTTPConfig,
    ProviderKind,
)
from harnessix.models.provider_registry import PROVIDER_CONSTRUCTORS

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src"
MODELS_PACKAGE = "harnessix.models"
REGISTRY_MODULE = "harnessix.models.provider_registry"
# 注册表构造函数内部除适配器之外还导入的模块：代理传输的构造函数。
PROXY_MODULE = "harnessix.models.proxy"
KINDS = frozenset(get_args(ProviderKind))

# (模块, 模块级常量名): 这个常量为什么是数据而不是按协议种类的分支。
ALLOWED_KIND_DATA: dict[tuple[str, str], str] = {
    (
        "harnessix.product_config.vendors",
        "VENDOR_PROVIDER_KIND",
    ): "服务商预设与“其他兼容 OpenAI 接口的服务”一项所用的协议种类",
}


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(SOURCE).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _source_modules() -> dict[str, ast.Module]:
    return {
        _module_name(path): ast.parse(path.read_text(encoding="utf-8"))
        for path in sorted((SOURCE / "harnessix").rglob("*.py"))
        if "__pycache__" not in path.parts
    }


def _outside_models(modules: dict[str, ast.Module]) -> dict[str, ast.Module]:
    return {
        name: tree
        for name, tree in modules.items()
        if name != MODELS_PACKAGE and not name.startswith(MODELS_PACKAGE + ".")
    }


def _allowed_data_constants(tree: ast.Module, module: str) -> dict[str, ast.expr]:
    """模块体里登记在`ALLOWED_KIND_DATA`中的常量赋值：常量名 -> 赋值右侧的表达式。"""
    found: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = [node.target.id]
        elif isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
        else:
            continue
        for name in names:
            if (module, name) in ALLOWED_KIND_DATA and node.value is not None:
                found[name] = node.value
    return found


def _kind_literal_uses(tree: ast.Module, module: str) -> list[tuple[int, str]]:
    """值恰好等于某个协议种类、又不属于已登记数据常量的字符串常量：(行号, 字面量)。"""
    allowed = {id(value) for value in _allowed_data_constants(tree, module).values()}
    return sorted(
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in KINDS
        and id(node) not in allowed
    )


def _registry_adapter_imports(modules: dict[str, ast.Module]) -> tuple[set[str], set[str]]:
    """注册表构造函数内部导入的适配器：(适配器模块名集合, 适配器类名集合)。"""
    adapter_modules: set[str] = set()
    adapter_classes: set[str] = set()
    for function in ast.walk(modules[REGISTRY_MODULE]):
        if not isinstance(function, ast.FunctionDef):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.ImportFrom) and node.module not in (None, PROXY_MODULE):
                adapter_modules.add(str(node.module))
                adapter_classes.update(alias.name for alias in node.names)
    return adapter_modules, adapter_classes


def _concrete_references(
    tree: ast.Module, adapter_modules: set[str], concrete_names: set[str]
) -> list[tuple[int, str]]:
    """导入适配器模块，或以标识符形式出现具体配置类、具体适配器类的名字：(行号, 名字)。"""
    found: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module in adapter_modules:
                found.add((node.lineno, str(node.module)))
            found.update((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.Import):
            found.update((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.Name):
            found.add((node.lineno, node.id))
        elif isinstance(node, ast.Attribute):
            found.add((node.lineno, node.attr))
    return sorted(item for item in found if item[1] in adapter_modules | concrete_names)


def test_kind_type_traits_and_registry_list_the_same_kinds_in_the_same_order() -> None:
    declared = get_args(ProviderKind)

    assert PROVIDER_KINDS == declared
    assert tuple(PROVIDER_KIND_TRAITS) == declared
    assert tuple(PROVIDER_CONSTRUCTORS) == declared
    for traits in PROVIDER_KIND_TRAITS.values():
        assert issubclass(traits.config_model, ModelHTTPConfig)
        assert traits.config_model is not ModelHTTPConfig


def test_no_kind_literal_outside_the_models_package() -> None:
    violations = {
        f"{name}:{line} {literal!r}"
        for name, tree in _outside_models(_source_modules()).items()
        for line, literal in _kind_literal_uses(tree, name)
    }

    assert sorted(violations) == [], (
        "models包之外出现了协议种类的字面量；按特征判断（ProviderKindTraits）或经create_provider构造"
    )


def test_registered_data_constants_still_exist_and_hold_a_kind() -> None:
    modules = _source_modules()
    stale = [
        f"{module}.{name}"
        for module, name in ALLOWED_KIND_DATA
        if not isinstance(
            value := _allowed_data_constants(modules[module], module).get(name), ast.Constant
        )
        or value.value not in KINDS
    ]

    assert stale == [], "登记的数据常量已经不存在或不再是协议种类，请从ALLOWED_KIND_DATA中删除"


def test_no_concrete_adapter_or_config_class_outside_the_models_package() -> None:
    modules = _source_modules()
    adapter_modules, adapter_classes = _registry_adapter_imports(modules)
    config_classes = {traits.config_model.__name__ for traits in PROVIDER_KIND_TRAITS.values()}
    violations = {
        f"{name}:{line} {reference}"
        for name, tree in _outside_models(modules).items()
        for line, reference in _concrete_references(
            tree, adapter_modules, adapter_classes | config_classes
        )
    }

    assert sorted(violations) == [], (
        "models包之外点名了具体适配器或具体配置类；改用ProviderKindTraits.config_model与create_provider"
    )


def test_the_rules_see_literals_and_concrete_names() -> None:
    """规则本身的正控：扫描确实能看到分支、重复定义与具体类，登记的数据常量只在登记的模块里放行。"""
    kind = PROVIDER_KINDS[0]
    branch = ast.parse(f'def f(kind):\n    return 1 if kind == "{kind}" else 2\n')
    membership = ast.parse(f'def f(kind):\n    return kind in (None, "{kind}")\n')
    redefinition = ast.parse(f'Kind = Literal["{kind}", "{kind}"]\n')
    data = ast.parse(f'VENDOR_PROVIDER_KIND: Final[ProviderKind] = "{kind}"\n')

    assert _kind_literal_uses(branch, "harnessix.example") == [(2, kind)]
    assert _kind_literal_uses(membership, "harnessix.example") == [(2, kind)]
    assert _kind_literal_uses(redefinition, "harnessix.example") == [(1, kind), (1, kind)]
    assert _kind_literal_uses(data, "harnessix.product_config.vendors") == []
    assert _kind_literal_uses(data, "harnessix.example") == [(1, kind)]

    modules = _source_modules()
    adapter_modules, adapter_classes = _registry_adapter_imports(modules)
    # 注册表的每个构造函数各导入一个适配器模块里的一个适配器类。
    assert len(adapter_modules) == len(adapter_classes) == len(KINDS)
    # 扫描覆盖了真实源码：models包内部（登记处）确实有这些字面量。
    assert _kind_literal_uses(modules["harnessix.models.config"], "harnessix.models.config")
    adapter_module, adapter_class = sorted(adapter_modules)[0], sorted(adapter_classes)[0]
    lazy_import = ast.parse(f"def build():\n    from {adapter_module} import {adapter_class}\n")
    assert set(_concrete_references(lazy_import, adapter_modules, adapter_classes)) == {
        (2, adapter_class),
        (2, adapter_module),
    }
