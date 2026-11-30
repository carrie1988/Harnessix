"""评测代码留在产品wheel之外：产品源码不导入它，产品包目录下也没有它的模块。"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PRODUCT = ROOT / "src" / "harnessix"
# packages下的包不进入产品wheel；产品导入它们会在安装后失败。
OUTSIDE_WHEEL = {"harnessix_evals", "evalkit"}


def _imported_roots(path: Path) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


def test_product_sources_never_import_packages_outside_the_wheel() -> None:
    sources = sorted(PRODUCT.rglob("*.py"))
    assert sources
    offenders = [
        str(path.relative_to(ROOT)) for path in sources if OUTSIDE_WHEEL & _imported_roots(path)
    ]
    assert offenders == []


def test_product_package_keeps_no_evaluation_or_cost_modules() -> None:
    # 只看源码文件；残留的__pycache__目录不代表模块仍随包发布。
    assert sorted((PRODUCT / "evals").rglob("*.py")) == []
    for name in ("pricing", "costs", "billing"):
        assert not (PRODUCT / "models" / f"{name}.py").exists()
