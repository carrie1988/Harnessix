"""沙箱策略：命令能读写什么、能看到哪些环境变量，以及如何转换成系统沙箱的参数。

工作区之外的其他工作区、共用临时目录与凭据都不可见，不能访问外部网络；本机端口由调用方决定是否放行。
"""

import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

# 保存凭据、登录状态或命令历史的位置，相对用户目录。命令既不能读也不能写。
_CREDENTIALS = (
    *(".ssh", ".gnupg", ".netrc", ".git-credentials", ".config/gh"),
    *(".npmrc", ".yarnrc.yml", ".pypirc", ".cargo/credentials", ".cargo/credentials.toml"),
    *(".docker", ".m2/settings.xml", ".gradle/gradle.properties"),
    *(".aws", ".config/gcloud", ".azure", ".kube", ".terraform.d/credentials.tfrc.json"),
    *(".zsh_history", ".bash_history", ".python_history", ".node_repl_history"),
    *(".psql_history", ".mysql_history", ".claude", ".codex"),
    # macOS 的钥匙串与浏览器。
    *("Library/Keychains", "Library/Cookies", "Library/Safari"),
    *("Library/Application Support/Google/Chrome", "Library/Application Support/Firefox"),
    *("Library/Application Support/Microsoft Edge", "Library/Application Support/BraveSoftware"),
    # Linux 的密钥环与浏览器。
    *(".local/share/keyrings", ".mozilla", ".config/google-chrome", ".config/chromium"),
    *(".config/microsoft-edge", ".config/BraveSoftware"),
    # Windows 的凭据管理器、浏览器、命令历史，以及上面几种工具在 Windows 上的位置。
    *("AppData/Roaming/Microsoft/Credentials", "AppData/Local/Microsoft/Credentials"),
    *("AppData/Roaming/Microsoft/Protect", "AppData/Local/Microsoft/Vault", "_netrc"),
    *("AppData/Local/Google/Chrome", "AppData/Local/Microsoft/Edge", "AppData/Roaming/Mozilla"),
    *("AppData/Local/BraveSoftware", "AppData/Roaming/GitHub CLI", "AppData/Roaming/gcloud"),
    "AppData/Roaming/Microsoft/Windows/PowerShell/PSReadLine",
)
# 可以传给命令的环境变量。Worker 的环境中有模型密钥与数据库口令，因此只列出允许的。
_INHERITED = frozenset(
    {
        *("HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG", "TERM", "TZ"),
        *("JAVA_HOME", "GOPATH", "GOROOT", "GOPROXY", "GOFLAGS", "GOPRIVATE", "GONOSUMDB"),
        *("CARGO_HOME", "RUSTUP_HOME", "CONDA_PREFIX", "CONDA_DEFAULT_ENV"),
        *("PYENV_ROOT", "NVM_DIR", "PNPM_HOME", "DEVELOPER_DIR", "SDKROOT"),
    }
)
# 只传给沙箱外命令的环境变量。
_HOST_ONLY = frozenset(
    {
        *("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"),
        *("http_proxy", "https_proxy", "all_proxy", "no_proxy"),
        *("CI", "NODE_EXTRA_CA_CERTS", "COREPACK_HOME", "PLAYWRIGHT_BROWSERS_PATH", "TMPDIR"),
        # PowerShell 与 Windows 程序运行所需的系统与用户目录，其他系统没有这些变量。
        *("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "OS", "PSMODULEPATH"),
        *("USERPROFILE", "USERNAME", "USERDOMAIN", "COMPUTERNAME", "HOMEDRIVE", "HOMEPATH"),
        *("APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMW6432"),
        *("COMMONPROGRAMFILES", "TEMP", "TMP", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS"),
    }
)
# 指向私有目录的缓存变量：命令不能写用户目录中的缓存。
_CACHES = {
    "XDG_CACHE_HOME": "xdg",
    "PIP_CACHE_DIR": "pip",
    "UV_CACHE_DIR": "uv",
    "npm_config_cache": "npm",
    "YARN_CACHE_FOLDER": "yarn",
    "GOCACHE": "go-build",
}

# macOS 上名字解析、用户信息、日志与临时目录所需的最少系统服务，不含钥匙串与剪贴板。
_MACH_SERVICES = (
    "com.apple.bsd.dirhelper",
    "com.apple.cfprefsd.agent",
    "com.apple.cfprefsd.daemon",
    "com.apple.diagnosticd",
    "com.apple.logd",
    "com.apple.system.DirectoryService.libinfo_v1",
    "com.apple.system.logger",
    "com.apple.system.notification_center",
    "com.apple.system.opendirectoryd.libinfo",
)
# Seatbelt 策略的开头：默认拒绝，放行进程创建、整机读取与少数设备文件。
_SEATBELT_BASE = (
    "(version 1)",
    "(deny default)",
    "(allow process-exec)",
    "(allow process-fork)",
    "(allow signal (target same-sandbox))",
    "(allow process-info* (target same-sandbox))",
    "(allow sysctl-read)",
    "(allow user-preference-read)",
    "(allow ipc-posix-sem)",
    "(allow ipc-posix-shm)",
    "(allow pseudo-tty)",
    f"(allow mach-lookup {' '.join(f'(global-name "{name}")' for name in _MACH_SERVICES)})",
    "(allow file-read*)",
    '(allow file-write* file-ioctl (literal "/dev/null") (literal "/dev/zero")'
    ' (literal "/dev/tty") (literal "/dev/dtracehelper") (literal "/dev/ptmx")'
    ' (regex #"^/dev/fd/") (regex #"^/dev/ttys[0-9]+$"))',
)
# 名为 `.env` 或 `.env.*` 的普通文件，不区分大小写；同名的虚拟环境目录不受影响。
_SEATBELT_ENV_FILES = (
    '(deny file-read* file-write* (require-all (regex #"/\\.[Ee][Nn][Vv](\\.[^/]*)?$")'
    " (vnode-type REGULAR-FILE)))"
)
# `confstr` 中当前用户临时目录的编号。本机的全部程序共用它，因此不能整个放行：其中的 `xcrun_db`
# 决定了沙箱外的 `git` 与 `clang` 实际执行哪个程序。
_DARWIN_USER_TEMP_DIR = 65537
# macOS 自带的 `mktemp` 不读 TMPDIR，只在共用的临时目录中创建文件，名称以点号与 10 个随机字符结尾。
# 目录本身不能列出，因此命令无法得知其他程序的随机名称。前缀不允许含点号，否则会放行
# `com.apple.calaccessd` 这类固定名称的目录；代价是 `mktemp -t demo.sh` 不可用。
_SEATBELT_MKTEMP = f'(regex #"/T/[^/.]+\\.{"[A-Za-z0-9]" * 10}(/|$)")'

# 保存环境变量的文件，往往含有凭据。
_ENV_FILE = re.compile(r"\.env(\..*)?", re.IGNORECASE)
# 查找 `.env` 时不进入的依赖与构建目录。
_SKIPPED = frozenset(
    {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "build", "dist", ".tox"}
)
# bubblewrap 挂载根目录失败时的全部输出。前缀与退出码是 dcode 加上的。
_ROOT_MOUNT_FAILED = re.compile(
    r"(\[stderr\] )?bwrap: Can't bind mount /oldroot/ on /newroot/: [^\n]*\s*(Exit code: 1\s*)?"
)
# 沙箱没能建立时最多再试几次。
SANDBOX_RETRIES = 5
# 查找 `.env` 时最多检查的条目数，超过时拒绝执行，而不是漏掉一部分。
_MAX_ENTRIES = 200_000


@dataclass(frozen=True, slots=True, kw_only=True)
class Boundary:
    """一个工作区的读写范围，文件工具与沙箱中的命令共用。路径都已解析符号链接。

    Attributes:
        workspace: 工作区。
        private: 私有目录，可读写，存放临时文件、缓存与过长的命令输出。
        hidden: 其他程序与本应用的数据，除另外列出的几处外都不可见。
        home: 用户目录，用来确定凭据的位置。
        visible: 位于隐藏目录或凭据目录之内、但允许读取的位置，例如用户安装的 Skill。
        extra: 用户另外允许写入的目录。
        read_only: 工作区是否只读。
        env_files: 是否允许读取工作区内的 `.env`。
        loopback: 是否允许访问本机端口，只影响 macOS；Linux 的沙箱有自己的本机网络。
        blocked_ports: 允许访问本机端口时仍然禁止的端口，例如网络代理。
        variables: 用户为命令指定的环境变量。
    """

    workspace: Path
    private: Path
    hidden: tuple[Path, ...]
    home: Path
    visible: tuple[Path, ...] = ()
    extra: tuple[Path, ...] = ()
    read_only: bool = False
    env_files: bool = False
    loopback: bool = False
    blocked_ports: tuple[int, ...] = ()
    variables: Mapping[str, str] = field(default_factory=dict)

    @property
    def writable(self) -> tuple[Path, ...]:
        """可以写入的目录。"""
        return (*(() if self.read_only else (self.workspace,)), self.private, *self.extra)

    @property
    def protected(self) -> tuple[Path, ...]:
        """工作区中不能直接修改的目录：版本库内部数据，以及会改变 Agent 行为的配置。"""
        return tuple(self.workspace / name for name in (".git", ".harnessix"))

    @property
    def credentials(self) -> tuple[Path, ...]:
        """凭据所在的位置，包括目前还不存在的。"""
        return tuple(self.home / name for name in _CREDENTIALS)

    def refuses_reading(self, path: Path) -> str | None:
        """检查一个文件能否提供给模型。

        Args:
            path: 解析过符号链接的路径。

        Returns:
            不能提供的原因；可以提供时为 None。
        """
        shown = _within(path, self.visible)
        concealed = _within(path, self.hidden) and not _within(
            path, (self.workspace, *self.writable)
        )
        if not shown and (concealed or _within(path, self.credentials)):
            return "这里保存着凭据或其他程序的数据，不能读取"
        if not self.env_files and _ENV_FILE.fullmatch(path.name):
            return "环境变量文件可能含有凭据，不能读取；需要其中的内容时请用户提供"
        return None

    def refuses_writing(self, path: Path) -> str | None:
        """检查一个文件能否修改。

        Args:
            path: 解析过符号链接的路径。

        Returns:
            不能修改的原因；可以修改时为 None。
        """
        if not _within(path, self.writable):
            return "工作区是只读的" if self.read_only else "只能修改工作区与临时目录中的文件"
        if _within(path, self.protected):
            return "不能直接修改 .git 与 .harnessix 中的文件"
        return self.refuses_reading(path)

    def environment(self) -> dict[str, str]:
        """生成沙箱内命令的环境变量。

        Returns:
            环境变量，临时目录与缓存指向私有目录。
        """
        caches = {name: str(self.private / "cache" / part) for name, part in _CACHES.items()}
        temporary = dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(self.private / "tmp"))
        return _inherited(_INHERITED) | caches | temporary | {**self.variables}


def _within(path: Path, places: Iterable[Path]) -> bool:
    """判断路径是否位于某个位置之内。

    Args:
        path: 路径。
        places: 位置。

    Returns:
        是其中之一或在其下时为 True。
    """
    return any(path.is_relative_to(place) for place in places)


def host_environment(boundary: Boundary) -> dict[str, str]:
    """生成沙箱外命令的环境变量。同样不含密钥，但可以使用网络代理。

    Args:
        boundary: 读写范围，取其中用户指定的环境变量。

    Returns:
        环境变量。
    """
    return _inherited(_INHERITED | _HOST_ONLY) | {**boundary.variables}


def _inherited(names: frozenset[str]) -> dict[str, str]:
    """从当前进程取得允许传递的环境变量。

    Args:
        names: 允许的名称；区域设置始终允许。

    Returns:
        环境变量。
    """
    return {name: value for name, value in os.environ.items() if name in names or name[:3] == "LC_"}


# 把命令放进沙箱：由边界、工作目录与命令得出实际执行的命令。
type Confine = Callable[[Boundary, Path, Sequence[str]], Sequence[str]]


def seatbelt(boundary: Boundary, cwd: Path, command: Sequence[str]) -> list[str]:
    """生成 macOS 的沙箱命令。工作目录由启动进程时指定。

    同一操作以最后一条匹配的规则为准，因此放行都写在前面，拒绝都写在后面。路径通过参数传入，
    不拼进策略文本，路径中的任何字符都不能改变策略。

    Args:
        boundary: 边界。
        cwd: 工作目录，未使用。
        command: 要执行的命令。

    Returns:
        实际执行的命令。
    """
    parameters: dict[str, Path] = {}

    def subpaths(*paths: Path) -> str:
        """登记路径参数。

        Args:
            paths: 路径。

        Returns:
            引用这些参数的策略片段。
        """
        names = [f"P{len(parameters) + index}" for index in range(len(paths))]
        parameters.update(zip(names, paths, strict=True))
        return " ".join(f'(subpath (param "{name}"))' for name in names)

    shared = Path(os.confstr(_DARWIN_USER_TEMP_DIR) or "/private/tmp").resolve()
    writable = f"{subpaths(*boundary.writable)} (require-all {subpaths(shared)} {_SEATBELT_MKTEMP})"
    # `git` 等命令要读取 `xcrun_db` 才能找到实际的程序。
    readable = subpaths(boundary.workspace, *boundary.visible, shared / "xcrun_db")
    visible = f"(require-any {writable} {readable})"
    hidden = subpaths(*boundary.hidden, shared, Path("/private/tmp"))
    credentials = subpaths(*boundary.credentials)
    # 只放行另外列出的位置，不含工作区：工作区可能就是用户目录。
    allowed = f"(require-not (require-any {subpaths(*boundary.visible)}))" * bool(boundary.visible)
    rules = [
        *_SEATBELT_BASE,
        f"(allow file-write* {writable})",
        f"(allow network* (local unix-socket {subpaths(boundary.private)}))",
        f"(allow network* (remote unix-socket {subpaths(boundary.private)}))",
    ]
    if boundary.loopback:
        rules += [
            '(allow network* (local ip "localhost:*"))',
            '(allow network-outbound (remote ip "localhost:*"))',
            *(
                f'(deny network-outbound (remote ip "localhost:{port}"))'
                for port in boundary.blocked_ports
            ),
        ]
    rules += [
        f"(deny file-write* {subpaths(*boundary.protected)})",
        # 属性仍可查询，否则程序逐级解析工作区路径时会失败；目录内容与文件内容不可读。
        "(deny file-read-data file-read-xattr file-write*"
        f" (require-all (require-any {hidden}) (require-not {visible})))",
        f"(deny file-write* {credentials})",
        f"(deny file-read* (require-all (require-any {credentials}) {allowed}))",
        *(() if boundary.env_files else (_SEATBELT_ENV_FILES,)),
    ]
    defined = [f"-D{name}={path}" for name, path in parameters.items()]
    return ["/usr/bin/sandbox-exec", "-p", "\n".join(rules), *defined, *command]


def bubblewrap(boundary: Boundary, cwd: Path, command: Sequence[str]) -> list[str]:
    """生成 Linux 的沙箱命令。

    后挂载的覆盖先挂载的，因此顺序是：整机只读、隐藏目录、工作区与可写目录、受保护的目录、
    凭据与 `.env`、位于凭据目录中的 Skill。

    Args:
        boundary: 边界。
        cwd: 工作目录。
        command: 要执行的命令。

    Returns:
        实际执行的命令。

    Raises:
        PermissionError: 工作区过大，无法找出全部 `.env`。
    """
    # 系统运行目录中有 Docker、D-Bus 与 ssh-agent 的套接字。
    system = [Path("/", name) for name in ("tmp", "run", "var/run")]
    env_files = () if boundary.env_files else _env_files(boundary.workspace)
    return [
        *("bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL"),
        *("--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"),
        *_emptied(path for path in (*system, *boundary.hidden) if not path.is_symlink()),
        *_read_only((boundary.workspace, *boundary.visible)),
        *_mounted("--bind", boundary.writable),
        *_read_only(boundary.protected),
        *_emptied(path.resolve() for path in (*boundary.credentials, *env_files)),
        *_read_only(path for path in boundary.visible if _within(path, boundary.credentials)),
        *("--chdir", str(cwd), "--", *command),
    ]


def _mounted(option: str, paths: Iterable[Path]) -> list[str]:
    """生成把目录挂载到原位置的参数。

    Args:
        option: bubblewrap 的挂载方式。
        paths: 目录。

    Returns:
        参数。
    """
    return [part for path in paths for part in (option, str(path), str(path))]


def _read_only(paths: Iterable[Path]) -> list[str]:
    """生成把内容改为只读的参数。

    Args:
        paths: 文件或目录，忽略不存在的。

    Returns:
        参数。
    """
    return _mounted("--ro-bind", (path for path in paths if path.exists()))


def _emptied(paths: Iterable[Path]) -> list[str]:
    """生成遮盖内容的参数：目录变成空目录，文件变成空文件。

    Args:
        paths: 解析过符号链接的文件或目录，忽略不存在的。

    Returns:
        参数。
    """
    arguments: list[str] = []
    for path in paths:
        if path.is_dir():
            arguments += ["--tmpfs", str(path)]
        elif path.exists():
            arguments += ["--ro-bind", "/dev/null", str(path)]
    return arguments


def never_started(output: str) -> bool:
    """判断命令是否因为 bubblewrap 没能挂载根目录而没有开始。

    其他程序正在挂载或卸载时会这样，例如有容器正在启动或退出。命令没有执行过，可以再试。

    Args:
        output: 命令的全部输出。

    Returns:
        没有开始为 True。
    """
    return _ROOT_MOUNT_FAILED.fullmatch(output) is not None


def _env_files(workspace: Path) -> Iterator[Path]:
    """找出工作区内的 `.env` 文件，不跟随符号链接，不进入依赖与构建目录。

    Args:
        workspace: 工作区。

    Yields:
        文件路径。

    Raises:
        PermissionError: 条目过多。
    """
    seen = 0
    for directory, children, files in os.walk(workspace):
        seen += len(children) + len(files)
        if seen > _MAX_ENTRIES:
            raise PermissionError("工作区文件过多，无法确认其中的 .env 都已遮盖")
        children[:] = [name for name in children if name not in _SKIPPED]
        for name in files:
            if _ENV_FILE.fullmatch(name):
                yield Path(directory, name)
