"""原生进程沙箱（ADR 0111）：把沙箱策略翻译成Seatbelt策略文本与`-D`参数。

策略文本只由本模块生成的固定片段与参数名组成；所有路径都经`-D`参数传入，不进入策略文本，
因此路径中的任何字符都不能改变策略结构。端口是经合同校验的整数，直接写入规则。
SBPL以最后一条匹配的规则为准（2026-11-07在macOS 27实测：同一端口先拒绝后放行即被放行），
所以全部放行规则在前、全部拒绝规则在后，任何后续放行都不能覆盖拒绝。
"""

from __future__ import annotations

import os
from collections.abc import Sequence

from harnessix.domain.errors import KernelError
from harnessix.sandbox.native_contracts import NativeSandboxPolicy, path_within

# `seatbelt_argv`默认使用的sandbox-exec路径。
SEATBELT_EXECUTABLE = "/usr/bin/sandbox-exec"
# 完整argv的项数上限，取ProcessSpec.argv的项数上限。
PROCESS_ARGV_LIMIT = 128
# 名字解析、用户信息、偏好、日志与临时目录查询所需的最小Mach服务；
# 不含LaunchServices、钥匙串（SecurityServer）、剪贴板与AppleEvents（ADR 0111第2.5节）。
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
# 每份策略固定的开头：默认拒绝，再放行进程创建、同沙箱内的信号、所需的系统服务与整机读取。
_BASE_RULES = (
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
    "(allow mach-lookup " + " ".join(f'(global-name "{name}")' for name in _MACH_SERVICES) + ")",
    # 整机可读；拒读清单在后面覆盖。
    "(allow file-read*)",
    "(allow file-write* file-ioctl"
    ' (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty")'
    ' (literal "/dev/dtracehelper") (literal "/dev/ptmx")'
    ' (regex #"^/dev/fd/") (regex #"^/dev/ttys[0-9]+$"))',
)
# 与读工具一致的`.env`/`.env.*`（大小写不敏感），只对普通文件生效：`.env`虚拟环境目录不受影响。
_ENV_FILE_RULE = (
    "(deny file-read* file-write* (require-all"
    ' (regex #"/\\.[Ee][Nn][Vv](\\.[^/]*)?$") (vnode-type REGULAR-FILE)))'
)


def seatbelt_policy(policy: NativeSandboxPolicy) -> tuple[str, tuple[str, ...]]:
    """把沙箱策略翻译成Seatbelt策略文本与`-D`参数；参数名按类别编号，值为策略中的路径。

    流程（顺序就是安全性所在：SBPL以最后一条匹配的规则为准，放行在前、拒绝在后）：
    1. 固定开头`_BASE_RULES`：默认拒绝；放行进程创建、同沙箱内的信号与进程信息、最小Mach服务、
       整机读取与少数设备文件的写入；
    2. 放行写入：每个可写目录一条`subpath`参数（`WRITABLE_<序号>`）；
    3. 放行网络：宿主回环的绑定、入站与出站（ADR 0111第2.4节的用户决策），
       以及私有临时目录（`PRIVATE_TMP`）内的Unix套接字；其他Unix套接字与非回环出站仍被默认拒绝；
    4. 拒绝写入只读路径（可写目录内的`.git`、只读模式下的工作区，`READ_ONLY_<序号>`）；
    5. 拒绝读写拒读路径（`DENIED_<序号>`）。策略带只读可见目录（`VISIBLE_<序号>`，ADR 0205）时
       改用`_visible_path_rules`生成的三条规则：写入一律拒绝，读取把只读可见目录排除在外；
    6. 策略要求时，拒绝读写全部名为`.env`或`.env.*`的普通文件（不限位置，大小写不敏感）；
    7. 拒绝连接每个已配置的本机代理端口，防止命令经本机代理联网。

    路径只以`(param "名字")`出现在策略文本里，真实值经`-D名字=路径`传给sandbox-exec，
    因此路径中的引号、括号或换行都不能改变策略结构；端口是经合同校验的整数，直接写入规则。

    Args:
        policy: Seatbelt后端的沙箱策略（已通过合同校验）。

    Returns:
        （以换行结尾的策略文本，`-D名字=路径`参数元组）；参数按可写、私有临时目录、只读、
        拒读、只读可见、只读可见目录的上级目录的顺序。

    Raises:
        KernelError: `sandbox_backend_mismatch`，策略不属于Seatbelt后端。
    """

    if policy.backend != "seatbelt":
        raise KernelError("sandbox_backend_mismatch", "策略不属于Seatbelt后端")
    rules = list(_BASE_RULES)
    # `-D`参数，按生成顺序累积；`bind`往里追加。
    parameters: list[str] = []

    def bind(prefix: str, values: Sequence[str], match: str = "subpath") -> str:
        """为一组路径生成`-D`参数，并返回引用这些参数的规则片段。

        Args:
            prefix: 参数名前缀（`WRITABLE`、`READ_ONLY`、`DENIED`、`VISIBLE`或`VISIBLE_PARENT`）。
            values: 路径，按序号编号为`<prefix>_0`、`<prefix>_1`……
            match: 匹配方式：`subpath`匹配该路径及其下全部内容，`literal`只匹配该路径本身。

        Returns:
            以空格分隔的`(<match> (param "<名字>"))`片段；`values`为空时为空串。
        """
        names = []
        for index, value in enumerate(values):
            name = f"{prefix}_{index}"
            parameters.append(f"-D{name}={value}")
            names.append(f'({match} (param "{name}"))')
        return " ".join(names)

    # 放行：可写目录；宿主回环（用户决策）；私有TMPDIR内的Unix套接字。
    rules.append(f"(allow file-write* {bind('WRITABLE', policy.writable_roots)})")
    parameters.append(f"-DPRIVATE_TMP={policy.private_tmp}")
    rules += [
        '(allow network-bind (local ip "localhost:*"))',
        '(allow network-inbound (local ip "localhost:*"))',
        '(allow network-outbound (remote ip "localhost:*"))',
        '(allow network-bind network-inbound (local unix-socket (subpath (param "PRIVATE_TMP"))))',
        '(allow network-outbound (remote unix-socket (subpath (param "PRIVATE_TMP"))))',
    ]
    # 拒绝：一律在最后。
    if policy.read_only_roots:
        rules.append(f"(deny file-write* {bind('READ_ONLY', policy.read_only_roots)})")
    denied = bind("DENIED", policy.denied_paths)
    if policy.read_only_visible_paths:
        visible = bind("VISIBLE", policy.read_only_visible_paths)
        parents = bind("VISIBLE_PARENT", _denied_parents_of_visible_paths(policy), "literal")
        rules += _visible_path_rules(denied, visible, parents)
    else:
        rules.append(f"(deny file-read* file-write* {denied})")
    if policy.deny_workspace_env_files:
        rules.append(_ENV_FILE_RULE)
    rules += [
        f'(deny network-outbound (remote ip "localhost:{port}"))'
        for port in policy.blocked_loopback_ports
    ]
    return "\n".join(rules) + "\n", tuple(parameters)


def _denied_parents_of_visible_paths(policy: NativeSandboxPolicy) -> tuple[str, ...]:
    """列出只读可见目录的各级上级目录中，本身位于拒读路径之内的那些。

    例如拒读`<工作区>/.harnessix`、只读可见`<工作区>/.harnessix/skills`时，结果是
    `<工作区>/.harnessix`这一个目录。

    Args:
        policy: 带只读可见目录的沙箱策略。

    Returns:
        目录路径，升序、不重复；合同保证每个只读可见目录至少有一个这样的上级目录。
    """
    parents: set[str] = set()
    for visible in policy.read_only_visible_paths:
        parent = os.path.dirname(visible)
        while parent != os.path.dirname(parent) and any(
            path_within(parent, denied) for denied in policy.denied_paths
        ):
            parents.add(parent)
            parent = os.path.dirname(parent)
    return tuple(sorted(parents))


def _visible_path_rules(denied: str, visible: str, parents: str) -> list[str]:
    """生成带只读可见目录时的拒绝规则；例外写在拒绝规则自己的条件里，没有在拒绝之后追加放行。

    三条规则：
    1. 写入：对全部拒读路径一律拒绝，只读可见目录也不可写；
    2. 读取内容与扩展属性：拒绝拒读路径之内、又不在只读可见目录之内的位置；
    3. 读取文件属性（`stat`、`lstat`）：在第2条的范围上再排除只读可见目录的上级目录本身。
       逐级解析路径的程序（Node加载脚本、`realpath`）要先查询每一级目录的属性，上级目录的属性
       查不到，它们就打不开只读可见目录里的文件。上级目录仍不能列出内容，其中别的文件的内容与
       属性仍读不到。
    `file-read*`只有内容、属性、扩展属性这三种操作，第2、3条合起来与原来的一条等价，只多了
    上述例外。

    Args:
        denied: 引用全部拒读路径的`subpath`片段。
        visible: 引用全部只读可见目录的`subpath`片段。
        parents: 引用只读可见目录各级上级目录的`literal`片段。

    Returns:
        按上述顺序排列的三条规则。
    """
    hidden = f"(require-any {denied})"
    return [
        f"(deny file-write* {denied})",
        f"(deny file-read-data file-read-xattr (require-all {hidden}"
        f" (require-not (require-any {visible}))))",
        f"(deny file-read-metadata (require-all {hidden}"
        f" (require-not (require-any {visible} {parents}))))",
    ]


def seatbelt_argv(
    policy: NativeSandboxPolicy, *, command: Sequence[str], executable: str = SEATBELT_EXECUTABLE
) -> tuple[str, ...]:
    """生成完整argv；超出ProcessSpec项数上限时失败关闭。

    形状是`sandbox-exec -p <策略文本> -D名=路径… <command…>`。

    Args:
        policy: Seatbelt后端的沙箱策略。
        command: 沙箱内要执行的命令行。
        executable: sandbox-exec的路径。

    Returns:
        完整的argv，至多`PROCESS_ARGV_LIMIT`项。

    Raises:
        KernelError: `sandbox_backend_mismatch`（策略不属于Seatbelt
            后端）；`sandbox_policy_too_large`（argv超过`PROCESS_ARGV_LIMIT`项）。
    """

    text, parameters = seatbelt_policy(policy)
    argv = (executable, "-p", text, *parameters, *command)
    if len(argv) > PROCESS_ARGV_LIMIT:
        raise KernelError("sandbox_policy_too_large", "Seatbelt参数超出进程参数上限")
    return argv
