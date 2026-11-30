"""用户实际生效的换行设置：Git只读查询按用户的core.autocrlf与core.eol比较工作区与索引。

产品的Git读取隔离系统级与用户级配置（ADR 0043）。Git for Windows安装时在系统配置里写入
`core.autocrlf=true`，工作区是CRLF、对象是LF；隔离后git_status与git_diff会把整个文件报成每行都改了。
这里单独执行一次只读的`git config`，能看到系统级、用户级与仓库配置，但只取这两个键，不展开include；
得到的值以`-c`传给状态与差异查询，其余配置照旧隔离，Hook与过滤器照旧禁用。

职责：探测命令与环境、执行一次探测、解析输出、生成`-c`参数。
非职责：构建进程端口（见tools.git），交付提交（ADR 0068）。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Final, Protocol

from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.processes.contracts import ProcessRequest, ProcessResult
from harnessix.tools.contracts import ReadToolError

# 另匹配git init总会写入的core.repositoryformatversion：两个换行键都没设置时也有输出、以0退出，
# Windows端口不必把“没有设置”当成读取失败。解析时忽略它。
LINE_ENDING_PROBE: Final = (
    "config",
    "--no-includes",
    "--null",
    "--get-regexp",
    r"^core\.(autocrlf|eol|repositoryformatversion)$",
)
# Git认可的布尔取值（小写比较）；core.autocrlf另有“input”。
_TRUE: Final = frozenset({"true", "yes", "on", "1"})
# Git认可的假值写法（小写比较）；空值也按假处理。
_FALSE: Final = frozenset({"false", "no", "off", "0", ""})
# core.eol 的合法取值（小写比较）；其他取值按未设置处理。
_EOL: Final = frozenset({"lf", "crlf", "native"})


class _GitProcess(Protocol):
    """探测所需的最小进程端口：POSIX的`HostProcessRuntime`与Windows的Git读取端口都满足。"""

    async def run(self, request: ProcessRequest, cancel: CancelToken) -> ProcessResult:
        """执行一条已固定的Git命令并返回捕获的结果。

        Args:
            request: 程序为 `git` 的进程请求。
            cancel: 本次探测的取消令牌。

        Returns:
            捕获的进程结果。
        """
        ...


async def probe_line_endings(
    process: AbstractAsyncContextManager[_GitProcess],
    global_arguments: tuple[str, ...],
    timeout_seconds: float,
    cancel: CancelToken,
) -> tuple[str, ...] | None:
    """执行一次探测并返回`-c`参数；两个键都没设置时为空元组。

    探测不成立（超时、输出不完整、其他读取失败）时返回None：调用方按隔离读取的原行为继续，
    下次读取再探测。取消照常向上传播。

    流程：
    1. 在新进程端口里执行 `LINE_ENDING_PROBE`；Windows 端口报 `not_found`（非零退出）时按
       “两个键都没设置”返回空元组，其他读取错误返回 None；
    2. 进程因取消停止时抛出取消；未正常退出、被终止、stdout 未到 EOF 或被截断时返回 None；
    3. 退出码 1 且没有输出（POSIX 上两个键都没设置）时返回空元组，其他非零退出码返回 None；
    4. 解析输出生成 `-c` 参数。

    Args:
        process: 新建、尚未进入的探测端口（能看到系统级与用户级配置）。
        global_arguments: 读取端口的全局参数，放在 `config` 子命令之前。
        timeout_seconds: 探测命令的时限，单位秒。
        cancel: 本次读取的取消令牌。

    Returns:
        `-c` 参数元组（可能为空），或 None（探测不成立）。

    Raises:
        TurnCancelled: 调用方取消。
    """
    request = ProcessRequest(
        program="git",
        arguments=(*global_arguments, *LINE_ENDING_PROBE),
        timeout_seconds=timeout_seconds,
    )
    async with process as bound:
        try:
            result = await bound.run(request, cancel)
        except ReadToolError as error:
            # Windows端口把非零退出报成not_found；两个键都没设置时git config以1退出。
            return () if error.code == "not_found" else None
    if result.stop_reason == "cancelled":
        raise TurnCancelled
    if (
        result.stop_reason != "exited"
        or result.termination != "none"
        or not result.stdout.eof
        or result.stdout.truncated
    ):
        return None
    body = result.stdout.data()
    if result.returncode == 1 and not body:
        return ()
    if result.returncode != 0:
        return None
    return line_ending_arguments(body)


class UserLineEndings:
    """一个Git读取端口的换行设置：首次成功探测后在端口生命周期内复用，探测不成立时下次再试。"""

    def __init__(
        self,
        process: Callable[[], AbstractAsyncContextManager[_GitProcess]],
        global_arguments: tuple[str, ...],
        timeout_seconds: float,
    ) -> None:
        """记下探测所需的端口工厂与参数；构造时不执行探测。

        Args:
            process: 每次调用新建一个探测端口的工厂。
            global_arguments: 读取端口的全局参数。
            timeout_seconds: 探测命令的时限，单位秒。
        """
        self._process = process
        self._global_arguments = global_arguments
        self._timeout_seconds = timeout_seconds
        # 首次成功探测的结果；None 表示还没有成功探测过。
        self._arguments: tuple[str, ...] | None = None

    async def arguments(self, cancel: CancelToken) -> tuple[str, ...]:
        """状态与差异查询前追加的`-c`参数；探测不成立时本次为空。

        同一端口的并发读取可能各自探测一次；结果相同，后写入的覆盖先写入的。

        Args:
            cancel: 本次读取的取消令牌。

        Returns:
            `-c` 参数元组；没有设置或探测不成立时为空元组。

        Raises:
            TurnCancelled: 调用方取消。
        """
        if self._arguments is None:
            probed = await probe_line_endings(
                self._process(), self._global_arguments, self._timeout_seconds, cancel
            )
            if probed is None:
                return ()
            self._arguments = probed
        return self._arguments


def probe_environment(
    isolated: Mapping[str, str], *, windows: bool, source: Mapping[str, str] = os.environ
) -> dict[str, str]:
    """探测用的环境：不再关闭系统级配置，用户级配置经GIT_CONFIG_GLOBAL指向宿主解析出的文件。

    不传HOME等变量（Process环境策略拒绝它们）；没有用户级配置文件时仍指向空设备。

    Args:
        isolated: 读取端口的隔离环境。
        windows: 是否按 Windows 规则定位用户主目录。
        source: 宿主环境变量，默认 `os.environ`。

    Returns:
        新建的环境字典：去掉 `GIT_CONFIG_NOSYSTEM`；找到用户级配置文件时 `GIT_CONFIG_GLOBAL`
        指向它，否则保留隔离环境里的值。
    """
    environment = {name: value for name, value in isolated.items() if name != "GIT_CONFIG_NOSYSTEM"}
    configured = global_config_path(windows=windows, source=source)
    if configured is not None:
        environment["GIT_CONFIG_GLOBAL"] = str(configured)
    return environment


def global_config_path(*, windows: bool, source: Mapping[str, str] = os.environ) -> Path | None:
    """Git读取的用户级配置文件：优先`~/.gitconfig`，否则XDG位置的`git/config`；都不存在时为None。

    两者同时存在时Git会都读，这里只取优先级更高的`~/.gitconfig`；只写在XDG文件里的换行设置此时不生效。

    `XDG_CONFIG_HOME` 不是绝对路径时按未设置处理（用 `~/.config`）；路径含控制字符的候选跳过。

    Args:
        windows: 是否按 Windows 规则定位用户主目录。
        source: 宿主环境变量。

    Returns:
        存在的配置文件路径，或 None。
    """
    home = _home(windows=windows, source=source)
    if home is None:
        return None
    xdg = source.get("XDG_CONFIG_HOME")
    xdg_root = Path(xdg) if xdg and Path(xdg).is_absolute() else home / ".config"
    for candidate in (home / ".gitconfig", xdg_root / "git" / "config"):
        text = str(candidate)
        if not any(ord(character) < 32 for character in text) and candidate.is_file():
            return candidate
    return None


def _home(*, windows: bool, source: Mapping[str, str]) -> Path | None:
    """按Git的规则定位用户主目录；Git for Windows依次看HOME、HOMEDRIVE+HOMEPATH、USERPROFILE。

    Args:
        windows: 为 True 时在 `HOME` 之后再看 `HOMEDRIVE`+`HOMEPATH` 与 `USERPROFILE`。
        source: 宿主环境变量。

    Returns:
        第一个是绝对路径且存在的目录；都不满足时为 None。
    """
    candidates = [source.get("HOME")]
    if windows:
        drive, path = source.get("HOMEDRIVE"), source.get("HOMEPATH")
        candidates += [drive + path if drive and path else None, source.get("USERPROFILE")]
    for value in candidates:
        if value and Path(value).is_absolute() and Path(value).is_dir():
            return Path(value)
    return None


def line_ending_arguments(stdout: bytes) -> tuple[str, ...]:
    """解析`--null --get-regexp`输出（键与值以换行分隔，记录以NUL结束），后出现的同名键生效。

    只接受Git认可的取值；无法识别的值按未设置处理，与隔离读取的原行为一致。

    Args:
        stdout: 探测命令的完整 stdout。

    Returns:
        依次为 `-c core.autocrlf=<值>`、`-c core.eol=<值>` 中已设置且可识别的项；都没有时为空元组。
    """
    values: dict[str, str] = {}
    for record in stdout.split(b"\0"):
        key, separator, raw = record.partition(b"\n")
        name = key.decode("ascii", errors="replace").lower()
        if name not in {"core.autocrlf", "core.eol"}:
            continue
        # 只写键名的布尔项（`[core] autocrlf`）按真值处理，输出里没有换行和值。
        value = raw.decode("utf-8", errors="replace") if separator else "true"
        values[name] = value.strip().lower()
    arguments: list[str] = []
    autocrlf = _autocrlf(values.get("core.autocrlf"))
    if autocrlf is not None:
        arguments += ["-c", f"core.autocrlf={autocrlf}"]
    eol = values.get("core.eol")
    if eol in _EOL:
        arguments += ["-c", f"core.eol={eol}"]
    return tuple(arguments)


def _autocrlf(value: str | None) -> str | None:
    """把core.autocrlf的取值规范为true、false或input；未设置或无法识别时为None。

    Args:
        value: 小写后的取值；None 表示未设置。

    Returns:
        `true`、`false`、`input` 或 None。
    """
    if value is None:
        return None
    if value == "input":
        return "input"
    if value in _TRUE:
        return "true"
    if value in _FALSE:
        return "false"
    return None
