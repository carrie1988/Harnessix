"""CI 工作流与 Makefile 运行的仓库内脚本和模块必须真实存在。

删除一个示例或脚本后，若工作流仍有一步运行它（`python -m examples.patch_plan`、
`python scripts/x.py`），这一步在 CI 上以“No module named …”或“can't open file”失败。本机的门禁
不执行工作流步骤，这类遗留引用要到推送之后才暴露；本测试在合入前发现它们。只检查仓库自己的目录
（见 `REPOSITORY_PACKAGES`）：`pytest` 等已安装的模块不在检查范围内。测试路径由
`test_ci_test_paths.py` 检查。
"""

from __future__ import annotations

import re

from tests.governance.test_ci_test_paths import CHECKED_FILES, ROOT

# 仓库里可以用 `python -m` 运行的顶层目录；`-m` 之后的模块名以它们之一开头时才检查。
REPOSITORY_PACKAGES = ("examples", "scripts")
# `python -m <模块名>`：捕获带点的模块名。
MODULE_RUN = re.compile(r"python3? -m ([A-Za-z_][A-Za-z0-9_.]*)")
# 按路径引用的脚本：`scripts/` 或 `examples/` 下的 `.py` 文件。
SCRIPT_PATH = re.compile(r"(?:scripts|examples)/[A-Za-z0-9_./\-]+\.py")


def _module_file_exists(module: str) -> bool:
    """判断带点的模块名在仓库里是否有对应的文件。

    Args:
        module: `python -m` 之后的模块名，例如 `examples.kernel_search`。

    Returns:
        存在同名的 `.py` 文件，或存在带 `__main__.py` 的同名目录时为真。
    """
    path = ROOT.joinpath(*module.split("."))
    return path.with_suffix(".py").is_file() or (path / "__main__.py").is_file()


def test_every_module_and_script_run_by_ci_exists() -> None:
    missing = []
    for checked in CHECKED_FILES:
        for number, line in enumerate(checked.read_text(encoding="utf-8").splitlines(), 1):
            where = f"{checked.relative_to(ROOT)}:{number}"
            for module in MODULE_RUN.findall(line):
                if module.split(".")[0] in REPOSITORY_PACKAGES and not _module_file_exists(module):
                    missing.append(f"{where} python -m {module}")
            for script in SCRIPT_PATH.findall(line):
                if not (ROOT / script).is_file():
                    missing.append(f"{where} {script}")

    assert missing == []
