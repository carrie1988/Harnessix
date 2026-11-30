"""沙箱外命令的免询问判定（ADR 0128）：内置只读命令与用户保存的命令前缀规则。

只看命令文本，不执行命令。判定不了就交给用户：复合命令、重定向、变量与子表达式、转义和非ASCII字符
一律不免询问；只读命令带上会写文件的选项（如`tree -o`）也不免询问。只读命令的路径参数必须是工作区
内的相对路径，并沿用读工具的敏感名称规则（.env、密钥等），免询问读到的内容不会多于读工具。会递归读出
文件内容或带执行参数的命令（grep、find等）不在内置只读集合内，Agent用自带的搜索工具即可。
"""

from __future__ import annotations

import re
import shlex
from typing import Final, Literal

from harnessix.tools.contracts import ReadToolError
from harnessix.tools.workspace import WorkspaceReadPolicy

# 命令文本按哪种Shell的规则解析；决定禁用字符、内置只读命令集合与路径写法。
ShellFamily = Literal["posix", "powershell"]
# list只输出名称与元数据，允许通配符和任意选项；read输出文件内容，选项与路径都从严。
_Kind = Literal["list", "read"]

# 出现即不算简单命令的字符：管道、串联、重定向、分组、变量与子表达式、换行。
_COMPOUND: Final = frozenset("|&;<>(){}$`\n\r")
# 各Shell另外禁用的字符：POSIX的反斜杠转义，PowerShell的数组逗号与@（splatting、here-string）。
_SHELL_ONLY: Final = {"posix": frozenset("\\"), "powershell": frozenset(",@")}
_GLOB: Final = frozenset("*?[]")
_POSIX_READ_ONLY: Final[dict[str, _Kind]] = {
    "ls": "list",
    "pwd": "list",
    "stat": "list",
    "du": "list",
    "tree": "list",
    "which": "list",
    "echo": "list",
    "cat": "read",
    "head": "read",
    "tail": "read",
    "wc": "read",
    "diff": "read",
    "file": "read",
}
# 只读命令里会写文件的选项（ADR 0128第2版）：tree -o写出列表、-R在每层子目录写00Tree.html，
# file -C编译魔数文件。短选项逐个字母查（tree接受-ao合写），长选项连缩写一起查（file接受--comp）。
_POSIX_WRITE_SHORT_OPTIONS: Final = {"tree": frozenset("oR"), "file": frozenset("C")}
_POSIX_WRITE_LONG_OPTIONS: Final = {"file": ("--compile",)}
_POWERSHELL_READ_ONLY: Final[dict[str, _Kind]] = {
    **dict.fromkeys(("get-childitem", "gci", "ls", "dir"), "list"),
    **dict.fromkeys(("get-location", "gl", "pwd"), "list"),
    **dict.fromkeys(("test-path", "get-item", "gi", "resolve-path", "rvpa"), "list"),
    **dict.fromkeys(("get-command", "gcm", "write-output", "echo", "write"), "list"),
    **dict.fromkeys(("get-content", "gc", "cat", "type", "get-filehash"), "read"),
}
_GIT_READ_ONLY: Final = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files"})
# 写文件、执行外部程序或读工作区外文件的git选项。
_GIT_DENIED_OPTIONS: Final = frozenset({"--output", "--ext-diff", "--no-index"})
_POSIX_READ_OPTION: Final = re.compile(r"-[A-Za-z]|-\d+|-[nc][+-]?\d+|--[a-z][a-z-]*(=.*)?")
_POWERSHELL_OPTION: Final = re.compile(r"-[A-Za-z]+")
_DRIVE: Final = re.compile(r"[A-Za-z]:")
_POLICY: Final = WorkspaceReadPolicy()

# 不提供“以后不再询问”：删除、提权、能执行任意内联代码的Shell与命令。
_NEVER_REMEMBER: Final = frozenset(
    {
        *("rm", "rmdir", "del", "rd", "erase", "remove-item", "ri", "dd", "mkfs", "format"),
        *("sudo", "su", "doas", "runas", "shutdown", "reboot"),
        *("sh", "bash", "zsh", "dash", "cmd", "powershell", "pwsh", "env", "xargs", "eval"),
        *("invoke-expression", "iex", "start-process", "saps", "start"),
    }
)
_INLINE_CODE_OPTIONS: Final = frozenset({"-c", "-e", "--eval", "-p", "--print", "-r"})
_INTERPRETERS: Final = frozenset(
    {"python", "python3", "py", "node", "ruby", "perl", "php", "deno", "bun"}
)
# 带子命令的工具：规则保存到子命令一级（如 git status *）。
_SUBCOMMAND_TOOLS: Final = frozenset(
    {
        *("git", "npm", "pnpm", "yarn", "uv", "pip", "pip3", "cargo", "go", "dotnet"),
        *("poetry", "docker", "kubectl", "conda", "gradle", "mvn", "make"),
    }
)
# 再下一级才是实际运行的程序（如 uv run pytest *、python -m unittest *）。
_RUNNERS: Final = frozenset(
    {
        *((tool, "run") for tool in ("uv", "npm", "pnpm", "yarn", "poetry")),
        *((tool, "-m") for tool in ("python", "python3", "py")),
    }
)


def simple_command(cmd: str, shell: ShellFamily) -> tuple[str, ...] | None:
    """把一条简单命令切成单词；复合命令或无法可靠解析时返回None（交给用户决定）。"""

    forbidden = _COMPOUND | _SHELL_ONLY[shell]
    if any(ch in forbidden or not (" " <= ch <= "~" or ch == "\t") for ch in cmd):
        return None
    lexer = shlex.shlex(cmd, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""
    try:
        words = tuple(lexer)
    except ValueError:
        return None
    return words or None


def read_only_paths(words: tuple[str, ...], shell: ShellFamily) -> tuple[str, ...] | None:
    """内置只读命令返回它引用的工作区相对路径（可为空）；不是只读命令返回None。

    调用方还须确认这些路径解析符号链接后仍在工作区内（文本判断看不到符号链接）。
    """

    name = _command_name(words[0], shell)
    if name == "git":
        return _git_paths(words, shell)
    kind = (_POWERSHELL_READ_ONLY if shell == "powershell" else _POSIX_READ_ONLY).get(name)
    if kind is None:
        return None
    paths: list[str] = []
    for word in words[1:]:
        value = word
        if word.startswith("-"):
            if not _option_allowed(word, shell, kind) or (
                shell == "posix" and _writes_files(name, word)
            ):
                return None
            if "=" not in word:
                continue
            value = word.split("=", 1)[1]
        path = _workspace_path(value, shell, globs=kind == "list")
        if path is None:
            return None
        paths.append(path)
    return tuple(paths)


def rule_prefix(words: tuple[str, ...], shell: ShellFamily) -> tuple[str, ...] | None:
    """“以后不再询问”保存的命令前缀；删除、提权与内联代码类命令返回None，只能逐次批准。

    前缀的长度按命令种类决定：
    1. 运行器（`_RUNNERS`，如`uv run`）后跟普通单词时，保存三个单词，如`uv run pytest`；
    2. 带子命令的工具（`_SUBCOMMAND_TOOLS`）后跟普通单词时，保存两个单词（`git status`）；
    3. 其余命令只保存命令名。
    第二、三个单词不是普通单词（`_plain`：选项或含特殊字符）时退回到更短的前缀。
    """

    name = _command_name(words[0], shell)
    if _is_never_remembered(name, words):
        return None
    following = words[1:3]
    if len(following) == 2 and (name, following[0]) in _RUNNERS and _plain(following[1]):
        return (name, following[0], following[1])
    if name in _SUBCOMMAND_TOOLS and following and _plain(following[0]):
        return (name, following[0])
    return (name,)


def _is_never_remembered(name: str, words: tuple[str, ...]) -> bool:
    """判断命令是否只能逐次批准、不能保存为“以后不再询问”的规则。

    以下三种情况只能逐次批准（ADR 0128第6条）：命令名在`_NEVER_REMEMBER`里（删除、提权、能执行
    任意代码的Shell与命令）；命令名含`/`或`\\`（带路径的脚本或程序）；解释器（`_INTERPRETERS`）的
    第二或第三个单词是内联代码选项（`_INLINE_CODE_OPTIONS`，如`python -c`）。
    """
    is_program_path = "/" in name or "\\" in name
    if name in _NEVER_REMEMBER or is_program_path:
        return True
    return name in _INTERPRETERS and any(word in _INLINE_CODE_OPTIONS for word in words[1:3])


def rule_matches(prefix: tuple[str, ...], words: tuple[str, ...], shell: ShellFamily) -> bool:
    """简单命令以已保存的前缀开头；PowerShell命令名不区分大小写。"""

    if len(words) < len(prefix):
        return False
    head = (_command_name(words[0], shell), *words[1 : len(prefix)])
    if shell == "powershell":
        return tuple(word.lower() for word in head) == tuple(word.lower() for word in prefix)
    return head == prefix


def allowed_relative_path(path: str) -> bool:
    """正斜杠相对路径不越出工作区且不含敏感名称；供调用方复核解析符号链接后的实际路径。"""

    return _workspace_path(path, "posix", globs=True) is not None


def rule_label(prefix: tuple[str, ...]) -> str:
    """已保存规则展示给用户的写法：命令前缀后跟` *`，如`git status *`。"""
    return " ".join(prefix) + " *"


def _command_name(word: str, shell: ShellFamily) -> str:
    """用于查表的命令名：PowerShell不区分大小写并去掉`.exe`，POSIX原样。"""
    if shell == "powershell":
        return word.lower().removesuffix(".exe")
    return word


def _plain(word: str) -> bool:
    """可以存进规则前缀的普通单词：不是选项，只含字母数字与少数标点。"""
    return (
        bool(word) and not word.startswith("-") and re.fullmatch(r"[\w.:@/+-]+", word) is not None
    )


def _option_allowed(word: str, shell: ShellFamily, kind: _Kind) -> bool:
    """只读命令的一个选项是否可以免询问：POSIX的list类命令任意选项都行，其余须匹配固定写法。"""
    if shell == "powershell":
        # 拒绝“-参数:值”写法：值会绕过路径检查。
        return _POWERSHELL_OPTION.fullmatch(word) is not None
    return kind == "list" or _POSIX_READ_OPTION.fullmatch(word) is not None


def _writes_files(name: str, word: str) -> bool:
    """判断只读命令`name`的选项`word`是否会写文件（ADR 0128第2版）。

    长选项去掉`=值`后，只要是`_POSIX_WRITE_LONG_OPTIONS`里某个选项的前缀就算（GNU允许缩写，
    `file --comp`即`--compile`）；单独的`--`不算。短选项逐个字母查`_POSIX_WRITE_SHORT_OPTIONS`，
    合写的`-ao`里含`o`也算。
    """
    if word.startswith("--"):
        option = word.split("=", 1)[0]
        return option != "--" and any(
            full.startswith(option) for full in _POSIX_WRITE_LONG_OPTIONS.get(name, ())
        )
    return not _POSIX_WRITE_SHORT_OPTIONS.get(name, frozenset()).isdisjoint(word[1:])


def _git_paths(words: tuple[str, ...], shell: ShellFamily) -> tuple[str, ...] | None:
    """只读git子命令引用的工作区相对路径；子命令不在只读集合或带被拒选项时为None。

    git的全局选项（写在子命令之前）一律不接受：子命令必须是第二个单词。
    """
    if len(words) < 2 or words[1] not in _GIT_READ_ONLY:
        return None
    paths: list[str] = []
    for word in words[2:]:
        if word == "--":
            continue
        if word.split("=", 1)[0] in _GIT_DENIED_OPTIONS:
            return None
        value = word
        if word.startswith("-"):
            if "=" not in word:
                continue
            value = word.split("=", 1)[1]
        # “版本:路径”只检查路径部分；版本范围等不是路径的参数也要通过同一检查。
        path = _workspace_path(value.rsplit(":", 1)[-1] or ".", shell, globs=True, colon=True)
        if path is None or _DRIVE.match(value.replace("\\", "/")) is not None:
            return None
        paths.append(path)
    return tuple(paths)


def _workspace_path(
    word: str, shell: ShellFamily, *, globs: bool, colon: bool = False
) -> str | None:
    """把命令参数当作工作区内的相对路径检查；通过时返回统一为正斜杠的路径，否则返回None。

    免询问读到的内容不能多于读工具（ADR 0128第4条），所以依次拒绝：
    1. PowerShell上（反斜杠先换成正斜杠）：含冒号（驱动器与提供程序路径`C:`、`Env:`、`HKLM:`；
       `colon`为真时冒号由调用方处理）、含`~`（8.3短名称）、某一段以点或空格结尾（Win32会去掉段尾
       的点和空格，文本与实际打开的文件不一致）；
    2. 空参数、以`~`开头（主目录）、以驱动器号开头；
    3. `globs`为假时含通配符`*?[]`（通配符展开后的文件无法从文本判断）；
    4. 去掉开头的`./`后，交给读工具的`WorkspaceReadPolicy.parts`：拒绝绝对路径、`..`、反斜杠、
       控制字符，以及命中读工具拒绝名单的敏感名称（如`.env`与密钥文件）。
    参数只剩`.`或`./`时返回`"."`（工作区根）。文本检查看不到符号链接，调用方还须复核解析后的路径。
    """

    text = word
    if shell == "powershell":
        text = word.replace("\\", "/")
        if _is_ambiguous_powershell_path(text, colon=colon):
            return None
    if not text or text.startswith("~") or _DRIVE.match(text) is not None:
        return None
    if not globs and any(character in _GLOB for character in text):
        return None
    text = _strip_leading_dot_slashes(text)
    if text in ("", "."):
        return "."
    if not _is_allowed_by_read_policy(text):
        return None
    return text


def _is_ambiguous_powershell_path(text: str, *, colon: bool) -> bool:
    """判断PowerShell路径（已换成正斜杠）是否属于文本无法可靠判断的写法。

    含冒号（`colon`为假时）或`~`，或者除`.`、`..`以外的某一段以点或空格结尾时返回真。
    """
    if (":" in text and not colon) or "~" in text:
        return True
    return any(part not in (".", "..") and part.endswith((".", " ")) for part in text.split("/"))


def _strip_leading_dot_slashes(text: str) -> str:
    """去掉路径开头连续重复的`./`，如`././src`变为`src`。"""
    while text.startswith("./"):
        text = text[2:]
    return text


def _is_allowed_by_read_policy(text: str) -> bool:
    """判断路径（去掉结尾的`/`后）是否通过读工具的路径语法与敏感名称规则。"""
    try:
        _POLICY.parts(text.rstrip("/") or ".")
    except (ReadToolError, ValueError):
        return False
    return True
