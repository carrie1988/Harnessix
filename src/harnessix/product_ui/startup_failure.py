"""启动失败时给用户看的说明：先说为什么不能启动，再给能直接照做的步骤；完整检查清单留给doctor。

此前启动失败直接打印整张预检清单（十几行“[通过] category/check_id: code”），真正要做的事夹在
一行英文原因码里，用户不知道怎么办（2026-11-10 macOS实测：缺少API Key）。
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from harnessix.product_config.codec import load_product_config
from harnessix.product_config.product_contracts import ProductPreflightCheck, ProductPreflightReport
from harnessix.product_ui.preflight_text import remediation_text

# 修复标识对应的一句话标题；没有登记的显示通用标题与原因码。
_TITLES: Final = {
    "run_configure": "还没有配置模型",
    "retry_config_read": "这次没能读取配置文件",
    "migrate_or_configure": "配置文件无效或版本过旧",
    "regenerate_config": "配置文件来自其他版本的 Harnessix",
    "select_profile": "找不到指定的模型配置（Profile）",
    "install_provider_extra": "缺少模型服务的依赖组件",
    "set_environment_secret": "缺少模型的 API Key",
    "use_long_self_hosted_key": "本地模型的 Key 太短",
    "install_tui_extra": "缺少终端界面组件",
    "inspect_workspace": "工作区目录不可用",
    "choose_state_directory": "状态目录不可写",
    "use_private_state_directory": "状态目录不是 Harnessix 的私有目录",
    "export_and_delete_old_state": "状态目录里有旧版本写入的数据",
    "run_outside_sandboxed_parent": "Harnessix 运行在另一个沙箱里",
}
# 旧数据说明里清理命令前面的标签：提醒用户这条命令删除整个工作区的会话数据。
CLEANUP_COMMAND_LABEL: Final = "清理命令（会删除这个工作区的全部会话数据）："
# 每份启动失败说明的最后一行：完整检查清单留给doctor。
_DOCTOR_HINT: Final = "需要排查时运行 harnessix code doctor 查看完整检查结果。"


def startup_failure_text(
    report: ProductPreflightReport, config: Path | None, *, cleanup_command: str | None = None
) -> str:
    """生成不可启动时的说明；只列阻止启动的项，每项给出标题与可照做的步骤。

    选项规则：先取状态为失败且要求为必需的检查；没有时取全部失败的检查；仍然没有时只给通用
    说明。只有一项时写成“请这样做：1. … 2. 重新运行”，多项时逐项编号。

    Args:
        report: 未通过的启动预检报告。
        config: 产品配置文件；缺少API Key时从中读出环境变量名。None表示不读配置。
        cleanup_command: 清理本工作区状态目录的完整命令（见`data_delete_command`）；状态目录里有
            旧版本数据时附在说明后面。None表示不附。

    Returns:
        多行中文说明，最后一行是`_DOCTOR_HINT`。
    """

    blocking = [c for c in report.checks if c.status == "failed" and c.requirement == "required"]
    failed = blocking or [c for c in report.checks if c.status == "failed"]
    if not failed:
        return "Harnessix 无法启动。\n\n" + _DOCTOR_HINT
    if len(failed) == 1:
        check = failed[0]
        first, *rest = _steps(check, config, cleanup_command).splitlines()
        return "\n".join(
            [
                f"Harnessix 无法启动：{_title(check)}。",
                "",
                "请这样做：",
                f"  1. {first}",
                *(f"     {line}" for line in rest),
                "  2. 重新运行刚才的命令。",
                "",
                _DOCTOR_HINT,
            ]
        )
    lines = [f"Harnessix 无法启动，有 {len(failed)} 个问题需要处理：", ""]
    for index, check in enumerate(failed, start=1):
        lines.append(f"{index}. {_title(check)}")
        lines.append(_indent(_steps(check, config, cleanup_command), "   "))
    lines += ["", "处理后重新运行刚才的命令。", "", _DOCTOR_HINT]
    return "\n".join(lines)


def workspace_in_use_text() -> str:
    """生成工作区的会话正被另一个Harnessix使用、因而不能启动时的说明。

    这一项不在预检里：doctor常在另一个窗口开着时运行，不应因此报失败。所以说明里没有doctor提示。

    Returns:
        多行中文说明：标题与两步可照做的步骤。
    """
    return "\n".join(
        [
            "Harnessix 无法启动：这个工作区正被另一个 Harnessix 使用"
            "（例如还开着的 harnessix code，或正在运行的 harnessix exec）。",
            "",
            "请这样做：",
            "  1. 在那个 harnessix code 里按 Ctrl+Q 退出，或者等那个 harnessix exec 运行结束。",
            "  2. 重新运行刚才的命令。",
        ]
    )


def _title(check: ProductPreflightCheck) -> str:
    """给出一个失败检查的一句话标题。

    Args:
        check: 失败的预检项。

    Returns:
        修复标识在`_TITLES`里时为对应标题；否则为“启动检查未通过（<错误码>）”。
    """
    title = _TITLES.get(check.remediation_id or "")
    return title if title is not None else f"启动检查未通过（{check.code}）"


def _steps(check: ProductPreflightCheck, config: Path | None, cleanup_command: str | None) -> str:
    """给出一个失败检查可照做的步骤。

    Args:
        check: 失败的预检项。
        config: 产品配置文件；None表示不读配置。
        cleanup_command: 清理本工作区状态目录的完整命令；只在旧数据检查失败时附在说明之后。

    Returns:
        缺少API Key时为按平台的设置命令；修复标识有说明时为该说明，旧数据检查失败且给了清理命令时
        再加一行`CLEANUP_COMMAND_LABEL`开头的清理命令；否则建议运行doctor。可能多行。
    """
    if check.remediation_id == "set_environment_secret":
        return api_key_setup_text(_secret_variables(config))
    text = remediation_text(check.remediation_id) if check.remediation_id else None
    if text is None:
        return "运行 harnessix code doctor 查看具体原因"
    if check.remediation_id == "export_and_delete_old_state" and cleanup_command is not None:
        return f"{text}\n{CLEANUP_COMMAND_LABEL}{cleanup_command}"
    return text


def data_delete_command(
    workspace: Path, state_directory: Path, *, explicit_state_directory: bool
) -> str:
    """拼出清理一个工作区状态目录的`harnessix data delete`命令，可直接复制到当前平台的终端里运行。

    `data delete`按与`harnessix code`相同的规则找到状态目录（`--state-directory`优先，其次环境变量
    `HARNESSIX_PRODUCT_STATE_DIRECTORY`，否则按工作区指纹），确认口令是状态目录的名字。

    Args:
        workspace: 工作区目录，原样写进`--workspace`。
        state_directory: 要清理的状态目录（含`runtime`的那一层）。
        explicit_state_directory: 用户启动时是否显式给了`--state-directory`；为真时命令也带上它。

    Returns:
        一行命令文本：Windows上按`subprocess.list2cmdline`的规则加引号，其他平台按POSIX Shell的
        规则加引号（`shlex.join`）。
    """
    arguments = ["harnessix", "data", "delete", "--workspace", str(workspace)]
    if explicit_state_directory:
        arguments += ["--state-directory", str(state_directory)]
    arguments += ["--confirm", state_directory.name]
    return subprocess.list2cmdline(arguments) if os.name == "nt" else shlex.join(arguments)


def api_key_setup_text(names: Sequence[str]) -> str:
    """按平台给出设置API Key环境变量的命令；变量名来自配置，本身不是机密。

    Args:
        names: 要设置的环境变量名；为空时用`MODEL_API_KEY`。

    Returns:
        多行文字：Windows为PowerShell的`$env:`命令与`setx`持久化说明；其他平台为`export`命令
        与应写入的Shell配置文件。不包含Key的值。
    """

    variables = names or ("MODEL_API_KEY",)
    if os.name == "nt":
        commands = [f'$env:{name}="你的API Key"' for name in variables]
        persist = f'想以后打开终端都生效，改用 setx {variables[0]} "你的API Key"，再打开新终端。'
    else:
        commands = [f"export {name}=你的API Key" for name in variables]
        persist = f"想以后打开终端都生效，把上面这一行加到 {_shell_profiles()} 末尾。"
    return "在当前终端设置 API Key：\n" + "\n".join("  " + c for c in commands) + "\n" + persist


def _shell_profiles() -> str:
    """给出交互终端读取的Shell配置文件。

    macOS的终端开登录Shell（bash读`~/.bash_profile`）；Linux的bash交互Shell读`~/.bashrc`。

    Returns:
        按平台的配置文件说明文字。
    """

    if sys.platform == "darwin":
        return "~/.zshrc（zsh）或 ~/.bash_profile（bash）"
    return "~/.bashrc（bash）或 ~/.zshrc（zsh）"


def _secret_variables(config: Path | None) -> tuple[str, ...]:
    """读出配置里声明的API Key环境变量名，去重并保持顺序；没有配置或读不出时为空。

    Args:
        config: 产品配置文件；None表示没有。

    Returns:
        环境变量名元组；读配置的任何异常都按空处理（这里只为生成说明，不报告配置错误）。
    """
    if config is None:
        return ()
    try:
        snapshot = load_product_config(config)
    except Exception:
        return ()
    names = (
        getattr(source, "environment_variable", None) for source in snapshot.config.secret_sources
    )
    return tuple(dict.fromkeys(name for name in names if isinstance(name, str) and name))


def _indent(text: str, prefix: str) -> str:
    """给多行文字的每一行加上前缀。

    Args:
        text: 多行文字。
        prefix: 每行的前缀，例如3个空格。

    Returns:
        加了前缀的文字。
    """
    return "\n".join(prefix + line for line in text.splitlines())
