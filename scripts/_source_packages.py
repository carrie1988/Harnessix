"""导入本模块即把packages下各包的源码目录加入模块搜索路径。

evalkit与harnessix_evals不进入产品wheel、锁文件和SBOM（ADR 0120、ADR 0196）。pytest经
pyproject.toml的pythonpath找到它们；直接运行的脚本在导入这两个包之前先导入本模块，使用的
始终是本仓库里的源码。
"""

from __future__ import annotations

import sys
from pathlib import Path

_PACKAGES = Path(__file__).resolve().parents[1] / "packages"

for _name in ("evalkit", "harnessix-evals"):
    _source = str(_PACKAGES / _name / "src")
    if _source not in sys.path:
        sys.path.insert(0, _source)
