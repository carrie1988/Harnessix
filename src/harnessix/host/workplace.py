"""把用户的执行配置转换成 Agent 的工作环境：读写范围、沙箱、解释命令的程序，以及允许做什么。"""

import hashlib
import os
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePath
from urllib.parse import urlsplit

from harnessix.coding import HOME
from harnessix.coding.agent import Abilities
from harnessix.coding.machine import SHELL, Machine
from harnessix.coding.skills import skill_directories
from harnessix.product_config.action_contracts import (
    ProductActionConfigV1,
    ProductNativeProcessProfile,
)
from harnessix.sandbox.confinement import Boundary, Confine, bubblewrap, seatbelt

# 配置中的沙箱与实现的对应关系；其他后端没有沙箱。
_SANDBOXES: Mapping[str, Confine] = {"seatbelt": seatbelt, "bubblewrap": bubblewrap}
# 支持 `pipefail` 的 shell：管道中任何一段失败，整条命令都算失败。
_WITH_PIPEFAIL = frozenset({"bash", "zsh"})
# 没有执行配置时的时长与输出上限，此时不能执行命令。
_TIMEOUT_S, _OUTPUT_BYTES = 300, 1_048_576
# 没有写明端口的代理地址使用的端口。
_PROXY_PORTS = {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080}
# 表示本机的主机名。
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


def workplace(
    actions: ProductActionConfigV1, workspace: Path, state_root: Path, git: Path | None = None
) -> tuple[Machine, Abilities]:
    """得出本机环境，以及 Agent 可以做什么。

    Args:
        actions: 执行配置。
        workspace: 工作区，已解析符号链接。
        state_root: 本应用的状态目录，不能让模型看到。
        git: 命令使用的 Git；None 表示按 PATH 查找。

    Returns:
        本机环境与允许的操作。
    """
    profiles = actions.native_process_profiles
    host = next((item for item in profiles if item.backend == "host"), None)
    regular = next((item for item in profiles if item.backend != "host"), None) or host
    confine = _SANDBOXES.get(regular.backend) if regular else None
    machine = Machine(
        _boundary(regular, workspace, state_root, git),
        confine,
        timeout_s=regular.timeout_seconds if regular else _TIMEOUT_S,
        output_bytes=regular.max_output_bytes if regular else _OUTPUT_BYTES,
        shell=_shell(regular) if regular else SHELL,
    )
    abilities = Abilities(
        edits=actions.workspace_patch_enabled,
        commands=regular is not None,
        host_commands=host is not None and confine is not None,
        trusted=regular is not None and regular is not host,
    )
    return machine, abilities


def _boundary(
    profile: ProductNativeProcessProfile | None, workspace: Path, state_root: Path, git: Path | None
) -> Boundary:
    """得出读写范围。

    Args:
        profile: 执行配置；None 表示不能执行命令。
        workspace: 工作区。
        state_root: 状态目录。
        git: 命令使用的 Git。

    Returns:
        读写范围。
    """
    home = Path.home().resolve()
    own = home / ".harnessix"
    variables = dict(profile.environment) if profile else {}
    if git:
        search = variables.get("PATH") or os.environ.get("PATH", os.defpath)
        variables["PATH"] = f"{git.parent}{os.pathsep}{search}"
    return Boundary(
        workspace=workspace,
        private=_private_directory(home, workspace),
        hidden=(own, state_root),
        home=home,
        visible=_user_content(workspace),
        extra=tuple(Path(root).resolve() for root in profile.write_roots) if profile else (),
        read_only=profile is not None and profile.workspace_mode == "read_only",
        env_files=profile is not None and profile.allow_workspace_env_files,
        loopback=True,
        blocked_ports=_proxy_ports(),
        variables=variables,
    )


def _user_content(workspace: Path) -> tuple[Path, ...]:
    """列出用户写给模型的内容：习惯与自己安装的 Skill。

    不含工作区中的 Skill 目录：它可能是指向凭据的符号链接，由下载的项目决定。

    Args:
        workspace: 工作区。

    Returns:
        目录，已解析符号链接。
    """
    skills = [path for path, scope in skill_directories(workspace) if scope == "user"]
    return tuple(path.resolve() for path in (HOME / "agent", *skills))


def _private_directory(home: Path, workspace: Path) -> Path:
    """得出一个工作区的私有目录，存放临时文件与缓存，各工作区互不可见。

    Args:
        home: 用户目录。
        workspace: 工作区。

    Returns:
        目录，可能还不存在。
    """
    name = hashlib.sha256(os.fsencode(workspace)).hexdigest()[:32]
    configured = os.environ.get("XDG_CACHE_HOME", "")
    cache = Path(configured) if configured.startswith("/") else home / ".cache"
    if sys.platform == "darwin":
        cache = home / "Library" / "Caches"
    return cache / "harnessix" / "sandbox" / name


def _shell(profile: ProductNativeProcessProfile) -> tuple[str, ...]:
    """得出解释命令的程序与参数。

    Args:
        profile: 执行配置。

    Returns:
        程序与参数，命令接在最后。
    """
    strict = ("-o", "pipefail") if PurePath(profile.program).name in _WITH_PIPEFAIL else ()
    return (profile.program, *strict, *profile.arguments)


def _proxy_ports() -> tuple[int, ...]:
    """找出本机网络代理的端口。沙箱中的命令可以访问本机服务，但不能经由代理访问外网。

    Returns:
        端口。
    """
    names = (name for name in os.environ if name.lower().endswith("_proxy"))
    addresses = [os.environ[name] for name in names if name.lower() != "no_proxy"]
    if sys.platform == "darwin":
        addresses += _system_proxies()
    return tuple(sorted(set(_loopback_ports(addresses))))


def _system_proxies() -> list[str]:
    """读取 macOS 网络设置中的代理。

    Returns:
        地址；读取失败时为空。
    """
    try:
        done = subprocess.run(
            ["/usr/sbin/scutil", "--proxy"], capture_output=True, text=True, timeout=10, check=True
        )
    except OSError, subprocess.SubprocessError:
        return []
    pairs = [line.partition(" : ") for line in done.stdout.splitlines()]
    settings = {name.strip(): value.strip() for name, _, value in pairs}
    return [
        f"{scheme}://{settings[f'{kind}Proxy']}:{settings[f'{kind}Port']}"
        for kind, scheme in (("HTTP", "http"), ("HTTPS", "http"), ("SOCKS", "socks5"))
        if settings.get(f"{kind}Enable") == "1" and {f"{kind}Proxy", f"{kind}Port"} <= {*settings}
    ]


def _loopback_ports(addresses: Iterable[str]) -> Iterable[int]:
    """取出位于本机的代理的端口。

    Args:
        addresses: 代理地址，可能没有写协议。

    Yields:
        端口。
    """
    for address in addresses:
        text = address.strip()
        parts = urlsplit(text if "://" in text else f"http://{text}")
        try:
            host, port = parts.hostname, parts.port or _PROXY_PORTS.get(parts.scheme.lower())
        except ValueError:
            continue
        if host in _LOOPBACK and port:
            yield port
