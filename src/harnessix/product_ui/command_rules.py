"""沙箱外命令的免询问判定（ADR 0128）：内置只读命令与用户保存的命令前缀规则。

只看命令文本，不执行命令。判定不了就交给用户：复合命令、重定向、变量与子表达式、转义和非ASCII字符
一律不免询问；只读命令带上会写文件的选项（如`tree -o`）也不免询问。只读命令的路径参数必须是工作区
内的相对路径，并避开敏感名称（.env、密钥等）。会递归读出
文件内容或带执行参数的命令（grep、find等）不在内置只读集合内，Agent用自带的搜索工具即可。
"""

from __future__ import annotations

import re
import shlex
from typing import Final, Literal

# 命令文本按哪种Shell的规则解析；决定禁用字符、内置只读命令集合与路径写法。
ShellFamily = Literal["posix", "powershell"]
# list只输出名称与元数据，允许通配符和任意选项；read输出文件内容，选项与路径都从严。
_Kind = Literal["list", "read"]

# 出现即不算简单命令的字符：管道、串联、重定向、分组、变量与子表达式、换行。
_COMPOUND: Final = frozenset("|&;<>(){}$`\n\r")
# 各Shell另外禁用的字符：POSIX的反斜杠转义，PowerShell的数组逗号与@（splatting、here-string）。
_SHELL_ONLY: Final = {"posix": frozenset("\\"), "powershell": frozenset(",@")}
# 通配符字符；`read`类命令的路径参数含其中任何一个即不免询问。
_GLOB: Final = frozenset("*?[]")
# POSIX内置只读命令：命令名到种类（`list`只输出名称与元数据，`read`输出文件内容）。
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
_POSIX_WRITE_LONG_OPTIONS: Final = {"file": ("--compile",)}  # 会写文件的长选项（完整写法）。
# PowerShell内置只读命令（名称已转小写、不含`.exe`，含常用别名）到种类。
_POWERSHELL_READ_ONLY: Final[dict[str, _Kind]] = {
    **dict.fromkeys(("get-childitem", "gci", "ls", "dir"), "list"),
    **dict.fromkeys(("get-location", "gl", "pwd"), "list"),
    **dict.fromkeys(("test-path", "get-item", "gi", "resolve-path", "rvpa"), "list"),
    **dict.fromkeys(("get-command", "gcm", "write-output", "echo", "write"), "list"),
    **dict.fromkeys(("get-content", "gc", "cat", "type", "get-filehash"), "read"),
}
# 免询问的只读git子命令；子命令必须紧跟在`git`之后。
_GIT_READ_ONLY: Final = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files"})
# 写文件、执行外部程序或读工作区外文件的git选项。
_GIT_DENIED_OPTIONS: Final = frozenset({"--output", "--ext-diff", "--no-index"})
# POSIX `read`类命令允许的选项写法（整体匹配）：单个字母（`-n`）、纯数字（`-20`）、`-n`或`-c`
# 加可选正负号与数字（`-n+5`）、小写长选项及可选的`=值`（值另按路径检查）。
_POSIX_READ_OPTION: Final = re.compile(r"-[A-Za-z]|-\d+|-[nc][+-]?\d+|--[a-z][a-z-]*(=.*)?")
# PowerShell允许的参数写法（整体匹配）：`-`加字母；`-参数:值`因此被拒绝。
_POWERSHELL_OPTION: Final = re.compile(r"-[A-Za-z]+")
# 驱动器号前缀（字母加冒号，用`match`从开头匹配）；路径以它开头即不免询问。
_DRIVE: Final = re.compile(r"[A-Za-z]:")
# 可能保存凭据的文件与目录，以及版本库与本程序的数据：读取它们需要询问。
_SENSITIVE: Final = frozenset(
    {
        *(".git", ".harnessix", ".codex", ".ssh", ".aws", ".gnupg", ".env"),
        *("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"),
    }
)
# 可能保存私钥或证书的文件后缀，读取它们需要询问。
_SENSITIVE_SUFFIXES: Final = (".pem", ".key", ".p12", ".pfx")
# 路径参数的字节数上限，超过时需要询问。
_MAX_PATH_BYTES: Final = 1024

# 不提供“以后不再询问”：删除、提权、能执行任意内联代码的Shell与命令。
_NEVER_REMEMBER: Final = frozenset(
    {
        *("rm", "rmdir", "del", "rd", "erase", "remove-item", "ri", "dd", "mkfs", "format"),
        *("sudo", "su", "doas", "runas", "shutdown", "reboot"),
        *("sh", "bash", "zsh", "dash", "cmd", "powershell", "pwsh", "env", "xargs", "eval"),
        *("invoke-expression", "iex", "start-process", "saps", "start"),
    }
)
# 解释器执行内联代码的选项；解释器的第二或第三个单词是其中之一时只能逐次批准。
_INLINE_CODE_OPTIONS: Final = frozenset({"-c", "-e", "--eval", "-p", "--print", "-r"})
# 能执行内联代码的解释器命令名。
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
    """把一条简单命令切成单词；复合命令或无法可靠解析时返回None（交给用户决定）。

    流程：
    1. 含`_COMPOUND`或该Shell另行禁用的字符，或含可打印ASCII与制表符以外的字符时返回`None`；
    2. 按POSIX规则切词（支持引号，不识别注释与反斜杠转义）；
    3. 引号不配对时返回`None`。

    Args:
        cmd: 命令全文。
        shell: 按哪种Shell的规则解析。

    Returns:
        切出的单词；切不出任何单词（空白命令）或无法可靠解析时返回`None`。
    """

    # 第 1 步：禁用字符与非ASCII字符。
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

    流程：
    1. `git`交给`_git_paths`；不在该Shell只读命令表里的命令返回`None`；
    2. 逐个检查参数：选项必须是允许的写法且（POSIX上）不会写文件，否则返回`None`；不带`=`的
       选项跳过，带`=`的取等号后的值当作路径；
    3. 其余参数当作路径，用`_workspace_path`检查（`list`类允许通配符），不通过即返回`None`。

    Args:
        words: `simple_command`切出的单词，至少一个。
        shell: 按哪种Shell的规则判断。

    Returns:
        规范化后的工作区相对路径（没有路径参数时为空元组）；不是可免询问的只读命令时返回`None`。
    """

    name = _command_name(words[0], shell)
    if name == "git":
        return _git_paths(words, shell)
    kind = (_POWERSHELL_READ_ONLY if shell == "powershell" else _POSIX_READ_ONLY).get(name)
    if kind is None:
        return None
    # 已通过检查的路径参数，按出现顺序。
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

    Args:
        words: `simple_command`切出的单词，至少一个。
        shell: 按哪种Shell的规则判断（PowerShell命令名先转小写并去掉`.exe`）。

    Returns:
        一到三个单词的前缀；只能逐次批准的命令返回`None`。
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

    Args:
        name: 查表用的命令名（见`_command_name`）。
        words: 全部单词。

    Returns:
        属于上述三种情况之一时返回真，否则返回假。
    """
    is_program_path = "/" in name or "\\" in name
    if name in _NEVER_REMEMBER or is_program_path:
        return True
    return name in _INTERPRETERS and any(word in _INLINE_CODE_OPTIONS for word in words[1:3])


def rule_matches(prefix: tuple[str, ...], words: tuple[str, ...], shell: ShellFamily) -> bool:
    """简单命令以已保存的前缀开头；PowerShell命令名不区分大小写。

    PowerShell上前缀的每个单词都不区分大小写比较；POSIX上逐字比较。

    Args:
        prefix: 已保存的规则前缀。
        words: `simple_command`切出的单词。
        shell: 按哪种Shell的规则比较。

    Returns:
        `words`的前若干个单词与`prefix`相同时返回真；单词数少于前缀时返回假。
    """

    if len(words) < len(prefix):
        return False
    head = (_command_name(words[0], shell), *words[1 : len(prefix)])
    if shell == "powershell":
        return tuple(word.lower() for word in head) == tuple(word.lower() for word in prefix)
    return head == prefix


def allowed_relative_path(path: str) -> bool:
    """正斜杠相对路径不越出工作区且不含敏感名称；供调用方复核解析符号链接后的实际路径。

    Args:
        path: 解析符号链接后相对于工作区根的路径，分隔符为`/`。

    Returns:
        按POSIX规则通过`_workspace_path`检查（允许通配符）时返回真，否则返回假。
    """

    return _workspace_path(path, "posix", globs=True) is not None


def rule_label(prefix: tuple[str, ...]) -> str:
    """已保存规则展示给用户的写法：命令前缀后跟` *`，如`git status *`。

    Args:
        prefix: 规则前缀。

    Returns:
        以空格连接的前缀加` *`。
    """
    return " ".join(prefix) + " *"


def _command_name(word: str, shell: ShellFamily) -> str:
    """用于查表的命令名：PowerShell不区分大小写并去掉`.exe`，POSIX原样。

    Args:
        word: 命令的第一个单词。
        shell: Shell种类。

    Returns:
        PowerShell上是小写且去掉`.exe`后缀的名称；POSIX上原样返回。
    """
    if shell == "powershell":
        return word.lower().removesuffix(".exe")
    return word


def _plain(word: str) -> bool:
    """可以存进规则前缀的普通单词：不是选项，只含字母数字与少数标点。

    Args:
        word: 一个单词。

    Returns:
        非空、不以`-`开头、只由单词字符与`.:@/+-`组成时返回真，否则返回假。
    """
    return (
        bool(word) and not word.startswith("-") and re.fullmatch(r"[\w.:@/+-]+", word) is not None
    )


def _option_allowed(word: str, shell: ShellFamily, kind: _Kind) -> bool:
    """只读命令的一个选项是否可以免询问：POSIX的list类命令任意选项都行，其余须匹配固定写法。

    Args:
        word: 以`-`开头的选项单词。
        shell: Shell种类；PowerShell一律要求匹配`_POWERSHELL_OPTION`。
        kind: 命令种类；POSIX上`read`类要求匹配`_POSIX_READ_OPTION`。

    Returns:
        允许时返回真，否则返回假。会写文件的选项由`_writes_files`另行检查。
    """
    if shell == "powershell":
        # 拒绝“-参数:值”写法：值会绕过路径检查。
        return _POWERSHELL_OPTION.fullmatch(word) is not None
    return kind == "list" or _POSIX_READ_OPTION.fullmatch(word) is not None


def _writes_files(name: str, word: str) -> bool:
    """判断只读命令`name`的选项`word`是否会写文件（ADR 0128第2版）。

    长选项去掉`=值`后，只要是`_POSIX_WRITE_LONG_OPTIONS`里某个选项的前缀就算（GNU允许缩写，
    `file --comp`即`--compile`）；单独的`--`不算。短选项逐个字母查`_POSIX_WRITE_SHORT_OPTIONS`，
    合写的`-ao`里含`o`也算。

    Args:
        name: 命令名。
        word: 以`-`开头的选项单词。

    Returns:
        会写文件时返回真，否则返回假；命令不在两张表里时总是返回假。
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

    流程：逐个检查子命令之后的参数：`--`跳过；选项名（`=`之前）在`_GIT_DENIED_OPTIONS`里时
    返回`None`；不带`=`的选项跳过，带`=`的取值；值按“版本:路径”只取最后一个冒号之后的部分
    （为空时当作`.`）做路径检查，原值以驱动器号开头时也返回`None`。

    Args:
        words: 以`git`开头的全部单词。
        shell: Shell种类。

    Returns:
        通过检查的路径（没有路径参数时为空元组）；不可免询问时返回`None`。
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
    4. 去掉开头的`./`后，用`_is_plain_path`检查：拒绝绝对路径、`..`、反斜杠、
       控制字符，以及敏感名称（如`.env`与密钥文件）。
    参数只剩`.`或`./`时返回`"."`（工作区根）。文本检查看不到符号链接，调用方还须复核解析后的路径。

    Args:
        word: 命令参数（或其中的路径部分）。
        shell: Shell种类。
        globs: 是否允许通配符。
        colon: PowerShell上是否允许冒号（调用方已处理冒号时传真，仅git路径使用）。

    Returns:
        通过检查时返回去掉开头`./`、分隔符为`/`的相对路径（工作区根为`"."`）；否则返回`None`。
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
    if not _is_plain_path(text):
        return None
    return text


def _is_ambiguous_powershell_path(text: str, *, colon: bool) -> bool:
    """判断PowerShell路径（已换成正斜杠）是否属于文本无法可靠判断的写法。

    含冒号（`colon`为假时）或`~`，或者除`.`、`..`以外的某一段以点或空格结尾时返回真。

    Args:
        text: 已把反斜杠换成正斜杠的路径。
        colon: 是否允许冒号。

    Returns:
        属于无法可靠判断的写法时返回真，否则返回假。
    """
    if (":" in text and not colon) or "~" in text:
        return True
    return any(part not in (".", "..") and part.endswith((".", " ")) for part in text.split("/"))


def _strip_leading_dot_slashes(text: str) -> str:
    """去掉路径开头连续重复的`./`，如`././src`变为`src`。

    Args:
        text: 路径文本。

    Returns:
        去掉开头全部`./`之后的文本；可能为空字符串或`.`。
    """
    while text.startswith("./"):
        text = text[2:]
    return text


def _is_plain_path(path: str) -> bool:
    """判断是否是工作区中的普通路径：不向上级目录走，也不涉及敏感文件。

    Args:
        path: 相对路径，已去掉开头的 `./`。

    Returns:
        可以不经询问读取时为 True。
    """
    parts = (path.rstrip("/") or ".").casefold().split("/")
    if len(path.encode()) > _MAX_PATH_BYTES or "\\" in path or not path.isprintable():
        return False
    if parts == ["."]:
        return True
    return not any(
        part in {"", ".", "..", *_SENSITIVE}
        or part.startswith(".env.")
        or part.endswith(_SENSITIVE_SUFFIXES)
        for part in parts
    )
