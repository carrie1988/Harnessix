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

# 相对HOME的拒读路径（ADR 0111第2.3节），两个后端共用：登录与签名凭据、包发布与镜像仓库凭据、
# 云与集群凭据、命令历史，以及Harnessix自身的状态目录。拒读规则读写都拒绝，优先于任何放行；
# 沙箱内的命令因此读不到这些凭据，也不能改写它们。不存在的路径由后端翻译时处理。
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
# 按后端补充的相对HOME拒读路径（ADR 0111第2.3节“系统密钥与浏览器”）：macOS（Seatbelt）
# 是钥匙串、Cookie与主流浏览器的配置目录，Linux（bubblewrap）是GNOME钥匙环与主流浏览器的配置目录。
# 这些目录保存登录态与密码，命令读到它们即可冒用用户身份。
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
# 工作区内与读工具一致的拒读目录：`.harnessix`。`.env`、`.env.*`
# 文件由策略字段`deny_workspace_env_files`单独处理（可被`allow_workspace_env_files`放行）。
_DENIED_WORKSPACE_PATHS = (".harnessix",)
# 工作区拒读目录之内仍然只读可见的目录（ADR 0205）：仓库Skill目录`.harnessix/skills`。
# 仓库Skill通常提交进Git并自带脚本；整个`.harnessix`都读不到时，沙箱内的Git把这些文件显示为
# 已删除，脚本也只能改到沙箱外运行。Skill正文本来就能经`skill.load`读到，所以放开为只读可见；
# 写入仍被拒绝，其中的`.env`、`.env.*`照常由`deny_workspace_env_files`处理。
_VISIBLE_WORKSPACE_PATHS = (".harnessix/skills",)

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
# 按前缀继承的变量：`LC_`开头的区域设置变量（ADR 0111第2.2节白名单里的`LC_*`）。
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
# 沙箱内一律指向私有临时目录的变量；每条命令一个私有临时目录，命令结束即删除（ADR 0111第2.3节）。
_TEMPORARY_VARIABLES = ("TMPDIR", "TMP", "TEMP")
# 不经解析即视为本机回环的主机名；其他主机名按`ipaddress`判断是否是回环地址
# （`127.0.0.0/8`、`::1`）。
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
    """判断一个文件名是否是工作区的环境变量文件，判定规则与读工具相同。

    只用于文件：`.env`虚拟环境目录不受影响，调用方另行确认对象是普通文件。

    Args:
        name: 单个路径段（文件名），不含目录部分。

    Returns:
        名称按`str.casefold`折叠后等于`.env`或以`.env.`开头时返回真（例如`.ENV`、`.env.local`），
        否则返回假（例如`.envrc`、`env`）。
    """

    folded = name.casefold()
    return folded == ".env" or folded.startswith(".env.")


def sandbox_reserved_environment_problem(name: str) -> str | None:
    """检查Profile的环境预设是否试图覆盖由Harnessix管理的变量。

    由产品配置校验（`product_config.action_contracts`）对沙箱与沙箱外命令Profile
    的每个预设变量调用。`HOME`、临时目录变量（`TMPDIR`、`TMP`、`TEMP`）、私有缓存变量与`XDG_`
    开头的变量由Harnessix设置，预设覆盖它们会让命令写到私有目录以外，或改变HOME所指（ADR
    0111第2.2节）。

    Args:
        name: 预设变量的名字，区分大小写；只有`XDG_`前缀按大写比较。

    Returns:
        名字被保留时返回问题说明（固定中文文本），否则返回`None`。
    """

    if name in {
        "HOME",
        *_TEMPORARY_VARIABLES,
        *_PRIVATE_CACHE_VARIABLES,
    } or name.upper().startswith("XDG_"):
        return "环境预设不能覆盖由Harnessix管理的HOME、临时目录或缓存变量"
    return None


@dataclass(frozen=True, slots=True)
class NativeSandboxFacts:
    """推导一份沙箱策略所需的全部本机事实；路径必须已解析符号链接。

    由`product_actions.native_sandbox`在每次探测或启动命令前收集，交给
    `build_native_sandbox_policy`；单独成类是为了让推导保持确定性、测试可以直接构造事实。
    创建后不可变。

    Attributes:
        backend: 沙箱后端，`seatbelt`（macOS）或`bubblewrap`（Linux）。
        home: 真实HOME目录；整机可读，但不能写，也不能成为可写目录。
        workspace: 工作区根目录。
        workspace_mode: `read_write`时工作区可写（`.git`除外）；`read_only`时工作区只读
            （ADR 0112）。
        private_tmp: 本条命令的私有临时目录，可写。
        private_cache: 按工作区隔离、跨会话保留的私有缓存目录，可写。
        git_directories: 工作区的Git目录（普通仓库的`.git`，worktree或子模块另含gitdir与
            common dir）；位于可写目录之内的会被列为只读。空元组表示工作区不是Git仓库或无法识别。
        write_roots: Profile声明的额外可写目录，以及Seatbelt下的macOS用户临时目录；空元组表示没有。
        protected_paths: 必须拒读的受保护位置（实际生效的状态目录、产品配置文件与Action配置文件）。
        allow_workspace_env_files: 为真时放行工作区内的`.env`、`.env.*`文件；缺省拒读。
        blocked_loopback_ports: 需要在Seatbelt中拦截的本机代理端口（1 到 65535）；bubblewrap
            固定断网，不使用这一项。
    """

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
    """列出拒读路径的候选全集；路径存在与否由后端翻译时处理。

    Args:
        backend: 沙箱后端，决定补充哪一组系统密钥与浏览器目录。
        home: 真实HOME目录。
        workspace: 工作区根目录。
        protected_paths: 额外的受保护位置（状态目录、配置文件）；缺省为空。

    Returns:
        绝对路径字符串，去重后按字典序排序。
    """

    candidates = [
        *(home / item for item in _DENIED_HOME_PATHS),
        *(home / item for item in _DENIED_HOME_PATHS_BY_BACKEND[backend]),
        *(workspace / item for item in _DENIED_WORKSPACE_PATHS),
        *protected_paths,
    ]
    return tuple(sorted({str(path) for path in candidates}))


def build_native_sandbox_policy(facts: NativeSandboxFacts) -> NativeSandboxPolicy:
    """从本机事实推导沙箱策略，并计算策略摘要。

    流程：
    1. 列出拒读路径；可写目录是两个私有目录、`write_roots`，以及读写模式下的工作区；
    2. 检查HOME、工作区、可写目录、Git目录与拒读路径都是规范的绝对路径；
    3. 检查工作区与每个可写目录都不在受保护范围上（见`_is_in_protected_area`）；
    4. 列出只读路径：位于可写目录之内的Git目录，以及只读模式下的工作区；
    5. 组装策略：只读可见目录是工作区的`.harnessix/skills`（`_VISIBLE_WORKSPACE_PATHS`，目录
       存在与否由后端翻译时处理）；拦截端口只保留给Seatbelt；先以占位摘要构造，再按内容计算正式摘要。

    Args:
        facts: 已解析符号链接的本机事实。

    Returns:
        带摘要的沙箱策略；集合字段（可写、只读、拒读、只读可见、端口）都已排序，相同事实总是得到
        相同摘要。

    Raises:
        KernelError: `sandbox_path_invalid`（有路径不是规范的绝对路径）；
            `sandbox_root_overlaps_denied`（工作区或某个可写目录是根目录、HOME或HOME的上级，
            或者位于拒读路径之内）。
    """

    home = str(facts.home)
    workspace = str(facts.workspace)
    denied = denied_paths(facts.backend, facts.home, facts.workspace, facts.protected_paths)
    # 第1步：可写目录集合，元素是绝对路径字符串。
    writable = {str(facts.private_tmp), str(facts.private_cache), *map(str, facts.write_roots)}
    if facts.workspace_mode == "read_write":
        writable.add(workspace)
    # 第2步：所有路径必须规范，后面的包含关系判断按字符串前缀进行，非规范路径会让判断失效。
    for path in (home, workspace, *writable, *map(str, facts.git_directories), *denied):
        if canonical_absolute_path_problem(path):
            raise KernelError("sandbox_path_invalid", "沙箱路径必须是规范的绝对路径")
    # 第3步：工作区与可写目录不能覆盖HOME、根目录或拒读路径。
    for root in (*writable, workspace):
        if _is_in_protected_area(root, home, denied):
            raise KernelError(
                "sandbox_root_overlaps_denied",
                "工作区或可写目录不能是HOME及其上级，也不能位于拒读路径之内",
            )
    read_only = _collect_read_only_roots(facts, writable, workspace)
    ports = tuple(sorted(set(facts.blocked_loopback_ports)))
    # 第5步：`model_construct`跳过校验，只为计算摘要；随后用正式摘要重新构造并完整校验。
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
        read_only_visible_paths=_visible_workspace_paths(workspace, denied),
        deny_workspace_env_files=not facts.allow_workspace_env_files,
        blocked_loopback_ports=ports if facts.backend == "seatbelt" else (),
        digest="0" * 64,
    )
    return NativeSandboxPolicy(
        **candidate.model_dump(exclude={"digest"}),
        digest=native_sandbox_policy_digest(candidate),
    )


def _visible_workspace_paths(workspace: str, denied: tuple[str, ...]) -> tuple[str, ...]:
    """列出工作区里要保持只读可见的目录（`_VISIBLE_WORKSPACE_PATHS`）。

    某个目录里面还有别的拒读路径时不列出它，它继续随所在的拒读目录一起不可见。例如用户把
    状态目录指到`<工作区>/.harnessix/skills/state`：放开`skills`会连状态目录一起放开。

    Args:
        workspace: 工作区的规范绝对路径。
        denied: 本次策略的全部拒读路径。

    Returns:
        只读可见目录的绝对路径，升序。
    """
    candidates = (os.path.join(workspace, item) for item in _VISIBLE_WORKSPACE_PATHS)
    return tuple(
        sorted(path for path in candidates if not any(path_within(item, path) for item in denied))
    )


def _is_in_protected_area(root: str, home: str, denied: tuple[str, ...]) -> bool:
    """判断一个工作区或可写目录是否落在受保护的范围上。

    受保护的范围是：根目录本身；HOME本身与HOME的上级（可写时命令能改写`~/.zshrc`、`~/.gitconfig`
    一类文件，在用户之后打开终端或运行Git时于沙箱外执行，见ADR 0111）；任一拒读路径之内。
    路径都已是规范绝对路径，所以包含关系按`path_within`的字符串前缀判断。

    Args:
        root: 工作区或可写目录的规范绝对路径。
        home: HOME的规范绝对路径。
        denied: 拒读路径。

    Returns:
        `root`是`/`、HOME或HOME的上级、或位于任一拒读路径之内时返回真，否则返回假。
    """
    return root == "/" or path_within(home, root) or any(path_within(root, item) for item in denied)


def _collect_read_only_roots(
    facts: NativeSandboxFacts, writable: set[str], workspace: str
) -> set[str]:
    """列出必须保持只读的路径：位于任一可写目录之内的Git目录，以及只读模式下的工作区。

    Git目录保持只读，是为了防止命令写入`.git/hooks`或`.git/config`：这些改动不出现在Git差异里，
    却会在用户之后于沙箱外运行Git时以用户的完整权限执行（ADR 0112）。

    Args:
        facts: 本机事实，提供Git目录与工作区模式。
        writable: 可写目录集合。
        workspace: 工作区的规范绝对路径。

    Returns:
        只读路径集合；不在任何可写目录之内的Git目录本来就不可写，不列入。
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
    """找出工作区的Git目录：普通仓库为`.git`；worktree或子模块另含gitdir与common dir。

    流程：
    1. `.git`是目录且不是符号链接时，返回它的真实路径；
    2. `.git`是文件时，读出`gitdir: <路径>`（相对路径按工作区解析），返回gitdir；若gitdir
       下有`commondir`文件，再加上它指向的公共目录；
    3. 其他情况（不存在、读取失败、格式不符、目标不存在）返回空元组，不抛错。

    Args:
        workspace: 已解析符号链接的工作区根目录。

    Returns:
        Git目录的真实路径，去重后排序；不是Git仓库或无法识别时为空元组。
    """

    # 第1、2步：`.git`是目录，或是指向gitdir的文件。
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
    # worktree与子模块的公共目录同样要保持只读。
    directories = {gitdir}
    try:
        common = (gitdir / "commondir").read_text(encoding="utf-8").strip()
        directories.add((gitdir / common).resolve(strict=True))
    except (OSError, UnicodeError):
        pass
    return tuple(sorted(directories))


def loopback_proxy_ports(proxy_urls: Iterable[str]) -> tuple[int, ...]:
    """从代理地址中取出指向本机回环的端口；无法解析或非回环的地址忽略。

    没有协议的地址按`http://`解析；没有端口时按协议取默认端口（见`_DEFAULT_PROXY_PORTS`），
    协议不认识且没有端口的地址忽略。Seatbelt放行本机回环，这些端口用于单独拦截，
    防止命令经本机代理联网而绕过沙箱外命令的逐条批准（ADR 0111第2.4节）。

    Args:
        proxy_urls: 代理地址，来自代理环境变量与macOS系统代理设置；空白项跳过。

    Returns:
        1 到 65535 之间的端口，去重后升序排列；没有回环代理时为空元组。
    """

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
    """取出环境里各代理变量的值（大小写两种写法都算，`NO_PROXY`除外），按变量名的顺序返回。

    Args:
        environ: 启动环境。

    Returns:
        `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`及其小写形式中已设置的值，按变量名排序；
        值原样返回，可能为空串。
    """
    return tuple(
        environ[name]
        for name in sorted(PROXY_ENVIRONMENT_NAMES)
        if name.lower() != "no_proxy" and name in environ
    )


def macos_system_proxy_urls(output: str) -> tuple[str, ...]:
    """解析`scutil --proxy`输出中已启用的HTTP、HTTPS与SOCKS代理。

    `scutil --proxy`每行形如`HTTPEnable : 1`、`HTTPProxy : 127.0.0.1`、`HTTPPort : 7890`。
    只有`<种类>Enable`为`1`且主机与端口都有值时才产出一条地址；HTTPS代理也写成`http://`，
    因为调用方只关心主机与端口。

    Args:
        output: `scutil --proxy`的标准输出文本。

    Returns:
        形如`http://主机:端口`或`socks5://主机:端口`的地址，按HTTP、HTTPS、SOCKS的顺序；
        都未启用时为空元组。
    """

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
    """构造沙箱内命令的环境：继承白名单、无代理、临时与缓存目录指向私有位置。

    流程：
    1. 从启动环境继承白名单变量，不含代理变量与开发工具设置，排除Secret注入名；
    2. 叠加Profile预设（预设已在配置校验时排除了保留变量）；
    3. 把`TMPDIR`、`TMP`、`TEMP`指向私有临时目录，各工具缓存变量指向私有缓存目录下的子目录；
    4. `jvm_temporary_directory`为真时，在`JAVA_TOOL_OPTIONS`
       末尾追加`-Djava.io.tmpdir=<私有临时目录>`。

    jvm_temporary_directory（macOS Seatbelt）：macOS上的JVM不读TMPDIR，
    按系统给每个用户的临时目录（/var/folders/…/T）取java.io.tmpdir，那里在沙箱写入范围之外，
    `Files.createTempDirectory`失败（Beta Issue #25）。经JAVA_TOOL_OPTIONS把它指向私有TMPDIR，
    追加在预设值之后（后出现的-D生效），不扩大沙箱的写入范围。JVM启动时会在stderr打印一行“Picked
    up JAVA_TOOL_OPTIONS”。

    Args:
        environ: 启动环境（App Server进程的环境）。
        private_tmp: 本条命令的私有临时目录。
        private_cache: 私有缓存目录；各缓存变量指向其下的固定子目录
            （见`_PRIVATE_CACHE_VARIABLES`）。
        presets: Profile的环境预设（名字，值）；同名时覆盖继承值。
        secret_names: Secret注入用的变量名，一律不继承。
        jvm_temporary_directory: 为真时设置JVM的临时目录，见上文。

    Returns:
        只读映射，按变量名排序。
    """

    environment = _inherited(environ, secret_names, include_proxies=False)
    environment.update(dict(presets))
    for name in _TEMPORARY_VARIABLES:
        environment[name] = str(private_tmp)
    for name, directory in _PRIVATE_CACHE_VARIABLES.items():
        environment[name] = str(private_cache / directory)
    if jvm_temporary_directory:
        location = str(private_tmp)
        # 私有临时目录含空白时加双引号，否则JVM会把它拆成两个选项。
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
    """构造沙箱外命令的环境：继承白名单，另继承代理变量（ADR 0113第2.2节）与开发工具的非机密设置。

    沙箱外命令每条都由用户批准，允许借本机代理联网；Secret注入名与`HARNESSIX_`变量仍不继承。

    Args:
        environ: 启动环境。
        presets: Profile的环境预设（名字，值）；同名时覆盖继承值。
        secret_names: Secret注入用的变量名，一律不继承。

    Returns:
        只读映射，按变量名排序。
    """

    environment = _inherited(environ, secret_names, include_proxies=True)
    environment.update(dict(presets))
    return MappingProxyType(dict(sorted(environment.items())))


def _inherited(
    environ: Mapping[str, str], secret_names: Iterable[str], *, include_proxies: bool
) -> dict[str, str]:
    """从启动环境里筛出允许命令继承的变量。

    只保留白名单里的名字与`LC_`前缀；`include_proxies`为真时再加上代理变量与开发工具设置。Secret
    的注入名、`HARNESSIX_`开头的变量和值里带NUL的变量一律不继承。

    Args:
        environ: 启动环境。
        secret_names: Secret注入用的变量名。
        include_proxies: 为真时（沙箱外命令）另继承`PROXY_ENVIRONMENT_NAMES`
            与`_HOST_TOOL_SETTINGS`。

    Returns:
        新建的字典，键值都来自`environ`。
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
    """判断主机名或IP地址是否指向本机回环。

    Args:
        host: 从URL里取出的主机部分（已去掉IPv6的方括号，`urlsplit`已转为小写）。

    Returns:
        是`localhost`、`127.0.0.1`、`::1`，或能解析为回环IP地址时返回真；其他主机名返回假。
    """
    if host.lower() in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolved_directory(path: str | os.PathLike[str]) -> Path:
    """解析符号链接后返回真实目录。

    Args:
        path: 目录路径。

    Returns:
        解析全部符号链接后的绝对路径。

    Raises:
        KernelError: `sandbox_path_invalid`，路径不存在、无法解析（含符号链接循环）或不是目录。
    """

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
    """返回macOS给当前用户的临时目录（/var/folders/…/T，已解析符号链接）；取不到时为None。

    macOS自带的`mktemp`不读TMPDIR，总在这里建临时文件，Maven Wrapper
    等项目脚本的第一步就是`mktemp -d`；Seatbelt策略把它列入可写目录（负责人2026-11-18选方案A，
    Beta Issue #44）。整机本来就可读，这里只多放行写入。

    流程：经libc的`confstr`读取目录（缓冲区 1024 字节），再解析符号链接并确认是目录。

    Returns:
        目录的真实路径；不在macOS上、`confstr`失败、结果超过缓冲区或目录不存在时返回`None`。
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
