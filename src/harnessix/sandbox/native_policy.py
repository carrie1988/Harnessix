"""原生进程沙箱（ADR 0111）：从本机事实推导文件视图、拦截端口与命令环境。

本模块只做确定性推导；读取文件系统的事实采集函数单独列出，便于在探测与测试中替换。
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit

from harnessix.domain.errors import KernelError
from harnessix.sandbox.native_contracts import (
    NativeSandboxBackend,
    NativeSandboxPolicy,
    NativeWorkspaceMode,
    canonical_absolute_path_problem,
    native_sandbox_policy_digest,
    path_within,
)

# 相对HOME的拒读路径（ADR 0111第2.3节）：凭据、命令历史与Harnessix自身。
_DENIED_HOME_PATHS: tuple[str, ...] = (
    ".ssh",
    ".gnupg",
    ".netrc",
    ".git-credentials",
    ".config/gh",
    ".npmrc",
    ".yarnrc.yml",
    ".pypirc",
    ".cargo/credentials",
    ".cargo/credentials.toml",
    ".docker",
    ".m2/settings.xml",
    ".gradle/gradle.properties",
    ".aws",
    ".config/gcloud",
    ".azure",
    ".kube",
    ".terraform.d/credentials.tfrc.json",
    ".zsh_history",
    ".bash_history",
    ".python_history",
    ".node_repl_history",
    ".psql_history",
    ".mysql_history",
    ".harnessix",
)
_DENIED_HOME_PATHS_BY_BACKEND: dict[NativeSandboxBackend, tuple[str, ...]] = {
    "seatbelt": (
        "Library/Keychains",
        "Library/Cookies",
        "Library/Safari",
        "Library/Application Support/Google/Chrome",
        "Library/Application Support/Microsoft Edge",
        "Library/Application Support/BraveSoftware",
        "Library/Application Support/Firefox",
    ),
    "bubblewrap": (
        ".local/share/keyrings",
        ".mozilla",
        ".config/google-chrome",
        ".config/chromium",
        ".config/microsoft-edge",
        ".config/BraveSoftware",
    ),
}
# 工作区内与读工具一致的拒读目录；`.env*`由deny_workspace_env_files单独处理。
_DENIED_WORKSPACE_PATHS = (".harnessix",)

# 命令可从启动环境继承的变量（ADR 0111第2.2节）；其余一律不传。
_INHERITED_NAMES = frozenset(
    {
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "PATH",
        "LANG",
        "TERM",
        "TZ",
        "JAVA_HOME",
        "GOPATH",
        "GOROOT",
        "GOPROXY",
        "GOFLAGS",
        "GOPRIVATE",
        "GONOSUMDB",
        "GONOPROXY",
        "CARGO_HOME",
        "RUSTUP_HOME",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "CONDA_DEFAULT_ENV",
        "PYENV_ROOT",
        "NVM_DIR",
        "PNPM_HOME",
        "DEVELOPER_DIR",
        "SDKROOT",
        # Windows沙箱外命令（PowerShell）运行所需的系统与用户目录变量；POSIX上不存在，不受影响。
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "USERPROFILE",
        "USERNAME",
        "USERDOMAIN",
        "COMPUTERNAME",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        # 不继承PROGRAMFILES(X86)：执行计划的环境变量名合同（已冻结）不允许括号，继承它会使每条
        # 命令在启动前被拒绝（2026-11-11 Windows实机）。需要时由合同新版本承载。
        "PROGRAMW6432",
        "COMMONPROGRAMFILES",
        "TEMP",
        "TMP",
        "OS",
        "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS",
        "PSMODULEPATH",
    }
)
_INHERITED_PREFIXES = ("LC_",)
# 常见开发工具的非机密设置，只交给沙箱外命令（Beta Issue #20：没有它们时pnpm在测试前重装依赖、
# Playwright重新下载浏览器，命令超时）。只认完整的名字、不按前缀放行：npm的配置变量里可能有登录令牌
# （如NPM_CONFIG__AUTH、…:_authToken）。沙箱内命令的缓存由私有目录承担，不继承这些。
_HOST_TOOL_SETTINGS = frozenset(
    {
        "CI",
        "NODE_EXTRA_CA_CERTS",
        "COREPACK_HOME",
        "PLAYWRIGHT_BROWSERS_PATH",
        "PUPPETEER_CACHE_DIR",
        "YARN_CACHE_FOLDER",
        "NPM_CONFIG_CACHE",
        "npm_config_cache",
        "NPM_CONFIG_STORE_DIR",
        "npm_config_store_dir",
        "PNPM_CONFIG_VERIFY_DEPS_BEFORE_RUN",
        "pnpm_config_verify_deps_before_run",
        "NPM_CONFIG_VERIFY_DEPS_BEFORE_RUN",
        "npm_config_verify_deps_before_run",
    }
)
# 只交给沙箱外命令（ADR 0113）；沙箱内不能借本机代理联网。
PROXY_ENVIRONMENT_NAMES = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    }
)
# 由Harnessix按私有目录设置；Profile预设不得覆盖（ADR 0111第2.2节）。
_PRIVATE_CACHE_VARIABLES = {
    "XDG_CACHE_HOME": "xdg",
    "PIP_CACHE_DIR": "pip",
    "UV_CACHE_DIR": "uv",
    "npm_config_cache": "npm",
    "YARN_CACHE_FOLDER": "yarn",
    "GOCACHE": "go-build",
}
# 沙箱内一律指向私有临时目录的变量。
_TEMPORARY_VARIABLES = ("TMPDIR", "TMP", "TEMP")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# 代理地址没有写端口时，按协议取的默认端口。
_DEFAULT_PROXY_PORTS = {
    "http": 80,
    "https": 443,
    "socks": 1080,
    "socks4": 1080,
    "socks5": 1080,
    "socks5h": 1080,
}


def is_workspace_env_file(name: str) -> bool:
    """与读工具同一判定（`.env`或`.env.*`，大小写不敏感）；只用于文件，`.env`虚拟环境目录不受影响。"""

    folded = name.casefold()
    return folded == ".env" or folded.startswith(".env.")


def sandbox_reserved_environment_problem(name: str) -> str | None:
    """沙箱与沙箱外命令的Profile预设不得覆盖由Harnessix设置的变量。"""

    if name in {
        "HOME",
        *_TEMPORARY_VARIABLES,
        *_PRIVATE_CACHE_VARIABLES,
    } or name.upper().startswith("XDG_"):
        return "环境预设不能覆盖由Harnessix管理的HOME、临时目录或缓存变量"
    return None


@dataclass(frozen=True, slots=True)
class NativeSandboxFacts:
    """推导一份沙箱策略所需的全部本机事实；路径必须已解析符号链接。"""

    backend: NativeSandboxBackend
    home: Path
    workspace: Path
    workspace_mode: NativeWorkspaceMode
    private_tmp: Path
    private_cache: Path
    git_directories: tuple[Path, ...] = ()
    write_roots: tuple[Path, ...] = ()
    protected_paths: tuple[Path, ...] = ()
    allow_workspace_env_files: bool = False
    blocked_loopback_ports: tuple[int, ...] = ()


def denied_paths(
    backend: NativeSandboxBackend,
    home: Path,
    workspace: Path,
    protected_paths: Iterable[Path] = (),
) -> tuple[str, ...]:
    """拒读路径的候选全集（存在与否由后端翻译时处理）。"""

    candidates = [
        *(home / item for item in _DENIED_HOME_PATHS),
        *(home / item for item in _DENIED_HOME_PATHS_BY_BACKEND[backend]),
        *(workspace / item for item in _DENIED_WORKSPACE_PATHS),
        *protected_paths,
    ]
    return tuple(sorted({str(path) for path in candidates}))


def build_native_sandbox_policy(facts: NativeSandboxFacts) -> NativeSandboxPolicy:
    """推导策略；工作区或可写目录与拒读路径冲突时报sandbox_root_overlaps_denied。

    可写目录是两个私有目录、`write_roots`，以及读写模式下的工作区。位于可写目录之内的Git目录
    列为只读；只读模式下工作区本身也列为只读。拦截端口只保留给Seatbelt。

    Raises:
        KernelError: `sandbox_path_invalid`（有路径不是规范的绝对路径）；
            `sandbox_root_overlaps_denied`（工作区或某个可写目录是根目录、HOME或HOME的上级，
            或者位于拒读路径之内）。
    """

    home = str(facts.home)
    workspace = str(facts.workspace)
    denied = denied_paths(facts.backend, facts.home, facts.workspace, facts.protected_paths)
    writable = {str(facts.private_tmp), str(facts.private_cache), *map(str, facts.write_roots)}
    if facts.workspace_mode == "read_write":
        writable.add(workspace)
    for path in (home, workspace, *writable, *map(str, facts.git_directories), *denied):
        if canonical_absolute_path_problem(path):
            raise KernelError("sandbox_path_invalid", "沙箱路径必须是规范的绝对路径")
    for root in (*writable, workspace):
        if _is_in_protected_area(root, home, denied):
            raise KernelError(
                "sandbox_root_overlaps_denied",
                "工作区或可写目录不能是HOME及其上级，也不能位于拒读路径之内",
            )
    read_only = _collect_read_only_roots(facts, writable, workspace)
    ports = tuple(sorted(set(facts.blocked_loopback_ports)))
    candidate = NativeSandboxPolicy.model_construct(
        backend=facts.backend,
        home=home,
        workspace=workspace,
        workspace_mode=facts.workspace_mode,
        private_tmp=str(facts.private_tmp),
        private_cache=str(facts.private_cache),
        writable_roots=tuple(sorted(writable)),
        read_only_roots=tuple(sorted(read_only)),
        denied_paths=denied,
        deny_workspace_env_files=not facts.allow_workspace_env_files,
        blocked_loopback_ports=ports if facts.backend == "seatbelt" else (),
        digest="0" * 64,
    )
    return NativeSandboxPolicy(
        **candidate.model_dump(exclude={"digest"}),
        digest=native_sandbox_policy_digest(candidate),
    )


def _is_in_protected_area(root: str, home: str, denied: tuple[str, ...]) -> bool:
    """判断一个工作区或可写目录是否落在受保护的范围上。

    受保护的范围是：根目录本身；HOME本身与HOME的上级（可写时命令能改写`~/.zshrc`、`~/.gitconfig`
    一类文件，在用户之后打开终端或运行Git时于沙箱外执行，见ADR 0111）；
    任一拒读路径之内。路径都已是规范绝对路径，所以包含关系按`path_within`的字符串前缀判断。
    """
    return root == "/" or path_within(home, root) or any(path_within(root, item) for item in denied)


def _collect_read_only_roots(
    facts: NativeSandboxFacts, writable: set[str], workspace: str
) -> set[str]:
    """列出必须保持只读的路径：位于任一可写目录之内的Git目录，以及只读模式下的工作区。

    Git目录保持只读，是为了防止命令写入`.git/hooks`或`.git/config`：这些改动不出现在Git差异里，
    却会在用户之后于沙箱外运行Git时以用户的完整权限执行（ADR 0112）。
    """
    read_only = {
        str(path)
        for path in facts.git_directories
        if any(path_within(str(path), root) for root in writable)
    }
    if facts.workspace_mode == "read_only":
        # 显式只读挂载：工作区位于/tmp、/run等被私有挂载覆盖的位置时，命令仍看到真实内容。
        read_only.add(workspace)
    return read_only


def workspace_git_directories(workspace: Path) -> tuple[Path, ...]:
    """工作区的Git目录：普通仓库为`.git`；worktree或子模块另含gitdir与common dir。"""

    marker = workspace / ".git"
    try:
        if marker.is_dir() and not marker.is_symlink():
            return (marker.resolve(strict=True),)
        if not marker.is_file():
            return ()
        text = marker.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ()
    match = re.fullmatch(r"gitdir: (.+)\n?", text)
    if match is None:
        return ()
    try:
        gitdir = (workspace / match.group(1)).resolve(strict=True)
    except OSError:
        return ()
    directories = {gitdir}
    try:
        common = (gitdir / "commondir").read_text(encoding="utf-8").strip()
        directories.add((gitdir / common).resolve(strict=True))
    except (OSError, UnicodeError):
        pass
    return tuple(sorted(directories))


def loopback_proxy_ports(proxy_urls: Iterable[str]) -> tuple[int, ...]:
    """从代理地址中取出指向本机回环的端口；无法解析或非回环的地址忽略。"""

    ports: set[int] = set()
    for value in proxy_urls:
        text = value.strip()
        if not text:
            continue
        parts = urlsplit(text if "://" in text else "http://" + text)
        try:
            host = parts.hostname
            port = parts.port
        except ValueError:
            continue
        if host is None or not _is_loopback(host):
            continue
        port = port or _DEFAULT_PROXY_PORTS.get(parts.scheme.lower())
        if port is not None and 1 <= port <= 65535:
            ports.add(port)
    return tuple(sorted(ports))


def environment_proxy_urls(environ: Mapping[str, str]) -> tuple[str, ...]:
    """取出环境里各代理变量的值（大小写两种写法都算，`NO_PROXY`除外），按变量名的顺序返回。"""
    return tuple(
        environ[name]
        for name in sorted(PROXY_ENVIRONMENT_NAMES)
        if name.lower() != "no_proxy" and name in environ
    )


def macos_system_proxy_urls(output: str) -> tuple[str, ...]:
    """解析`scutil --proxy`输出中已启用的HTTP、HTTPS与SOCKS代理。"""

    values: dict[str, str] = {}
    for line in output.splitlines():
        key, separator, value = line.strip().partition(" : ")
        if separator:
            values[key] = value.strip()
    return tuple(
        f"{scheme}://{values[f'{kind}Proxy']}:{values[f'{kind}Port']}"
        for kind, scheme in (("HTTP", "http"), ("HTTPS", "http"), ("SOCKS", "socks5"))
        if values.get(f"{kind}Enable") == "1"
        and f"{kind}Proxy" in values
        and f"{kind}Port" in values
    )


def sandbox_environment(
    environ: Mapping[str, str],
    *,
    private_tmp: Path,
    private_cache: Path,
    presets: Iterable[tuple[str, str]] = (),
    secret_names: Iterable[str] = (),
    jvm_temporary_directory: bool = False,
) -> Mapping[str, str]:
    """沙箱内命令的环境：继承白名单、无代理、临时与缓存目录指向私有位置。

    jvm_temporary_directory（macOS Seatbelt）：macOS上的JVM不读TMPDIR，按系统给每个用户的临时目录
    （/var/folders/…/T）取java.io.tmpdir，那里在沙箱写入范围之外，`Files.createTempDirectory`失败
    （Beta Issue #25）。经JAVA_TOOL_OPTIONS把它指向私有TMPDIR，追加在预设值之后（后出现的-D生效），
    不扩大沙箱的写入范围。JVM启动时会在stderr打印一行“Picked up JAVA_TOOL_OPTIONS”。
    """

    environment = _inherited(environ, secret_names, include_proxies=False)
    environment.update(dict(presets))
    for name in _TEMPORARY_VARIABLES:
        environment[name] = str(private_tmp)
    for name, directory in _PRIVATE_CACHE_VARIABLES.items():
        environment[name] = str(private_cache / directory)
    if jvm_temporary_directory:
        location = str(private_tmp)
        quoted = f'"{location}"' if any(c.isspace() for c in location) else location
        option = f"-Djava.io.tmpdir={quoted}"
        preset = environment.get("JAVA_TOOL_OPTIONS", "").strip()
        environment["JAVA_TOOL_OPTIONS"] = f"{preset} {option}".strip()
    return MappingProxyType(dict(sorted(environment.items())))


def host_environment(
    environ: Mapping[str, str],
    *,
    presets: Iterable[tuple[str, str]] = (),
    secret_names: Iterable[str] = (),
) -> Mapping[str, str]:
    """沙箱外命令的环境：继承白名单，另继承代理变量（ADR 0113第2.2节）与开发工具的非机密设置。"""

    environment = _inherited(environ, secret_names, include_proxies=True)
    environment.update(dict(presets))
    return MappingProxyType(dict(sorted(environment.items())))


def _inherited(
    environ: Mapping[str, str], secret_names: Iterable[str], *, include_proxies: bool
) -> dict[str, str]:
    """从启动环境里筛出允许命令继承的变量。

    只保留白名单里的名字与`LC_`前缀；`include_proxies`为真时再加上代理变量与开发工具设置。
    Secret的注入名、`HARNESSIX_`开头的变量和值里带NUL的变量一律不继承。
    """
    excluded = set(secret_names)
    return {
        name: value
        for name, value in environ.items()
        if name not in excluded
        and not name.upper().startswith("HARNESSIX_")
        and "\0" not in value
        and (
            name in _INHERITED_NAMES
            or name.startswith(_INHERITED_PREFIXES)
            or (include_proxies and name in PROXY_ENVIRONMENT_NAMES | _HOST_TOOL_SETTINGS)
        )
    }


def _is_loopback(host: str) -> bool:
    if host.lower() in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolved_directory(path: str | os.PathLike[str]) -> Path:
    """解析符号链接后的真实目录；不存在或不是目录时报sandbox_path_invalid。"""

    try:
        resolved = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        raise KernelError("sandbox_path_invalid", "沙箱目录不存在或无法解析") from None
    if not resolved.is_dir():
        raise KernelError("sandbox_path_invalid", "沙箱目录不是目录")
    return resolved


# confstr(_CS_DARWIN_USER_TEMP_DIR)，<unistd.h>中的值；Python的os.confstr_names不含它。
_CS_DARWIN_USER_TEMP_DIR = 65537


def darwin_user_temp_dir() -> Path | None:
    """macOS给当前用户的临时目录（/var/folders/…/T，已解析符号链接）；取不到时为None。

    macOS自带的`mktemp`不读TMPDIR，总在这里建临时文件，Maven Wrapper等项目脚本的第一步就是
    `mktemp -d`；Seatbelt策略把它列入可写目录（负责人2026-11-18选方案A，Beta Issue #44）。
    整机本来就可读，这里只多放行写入。
    """
    try:
        import ctypes
        import ctypes.util

        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib", use_errno=True)
        buffer = ctypes.create_string_buffer(1024)
        length = libc.confstr(_CS_DARWIN_USER_TEMP_DIR, buffer, len(buffer))
        if length <= 0 or length > len(buffer):
            return None
        return resolved_directory(os.fsdecode(buffer.value))
    except (OSError, AttributeError, KernelError):
        return None
