"""Workspace逻辑路径的跨平台规范化与比较键；只做字符串校验，不访问文件系统。"""

from __future__ import annotations

import re

from harnessix.domain.errors import KernelError
from harnessix.workspace.contracts import PlatformKind

# Windows的保留设备名（不区分大小写，带扩展名同样保留）；按这些名字打开会落到设备上。
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
    | {f"COM{index}" for index in "¹²³"}
    | {f"LPT{index}" for index in "¹²³"}
)
# Windows盘符前缀（如`C:`）；带它的路径是绝对路径或盘符相对路径，一律拒绝。
_DRIVE_PREFIX = re.compile(r"^[a-zA-Z]:")
# Windows为长名称生成的8.3短名称（如.env的ENV~1、.git的GIT~1）都含“~数字”；
# 按短名称打开会落到长名称上，绕过按名称的拒绝（ADR 0170）。
_WINDOWS_SHORT_NAME = re.compile(r"~[0-9]")
# 控制字符U+0000到U+001F与U+007F；路径里出现任何一个都拒绝（NUL会在系统调用中截断路径）。
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")
# 逻辑路径的上限：编码为UTF-8后的字节数，以及按`/`切分后的段数。
_MAX_PATH_BYTES = 4096
# 逻辑路径按`/`切分后的段数上限：128 段。
_MAX_PATH_PART_COUNT = 128
# Windows上单个路径段的长度上限，按UTF-16编码单元计数。
_MAX_WINDOWS_PART_UTF16_UNITS = 255


def normalize_workspace_path(value: str, platform: PlatformKind) -> str:
    """校验模型可提交的逻辑相对路径；不把宿主路径语义泄露到领域层。

    接受以“/”分隔、不超过4096个UTF-8字节、至多128段的相对路径，“.”表示根；拒绝绝对路径、反斜杠、
    盘符前缀、控制字符，以及空段、“.”与“..”段。Windows上还拒绝含“:”（备用数据流）或以点、
    空格结尾（会被系统折叠）的段、保留设备名和超过255个UTF-16单元的段。

    安全意义：这些规则保证逻辑路径只能指向根之下的位置（没有绝对路径、没有`..`），并且在Windows
    上同一个逻辑路径只对应一个文件（不会因系统折叠或备用数据流而落到别处）。规范化不访问文件系统，
    链接与Reparse Point由原生根在打开时拒绝。

    Args:
        value: 待校验的路径；不是`str`时拒绝。
        platform: 路径语义所属的平台。

    Returns:
        合法时原样返回`value`（它已经是规范形式）。

    Raises:
        KernelError: `workspace_platform_unsupported`（平台不是posix或
            windows）、`workspace_path_denied`（路径不合上述规则）。
    """

    if platform not in {"posix", "windows"}:
        raise KernelError("workspace_platform_unsupported", "Workspace平台不受支持")
    if type(value) is not str:
        raise KernelError("workspace_path_denied", "Workspace路径必须是字符串")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise KernelError("workspace_path_denied", "Workspace路径不是有效UTF-8") from None
    if not _is_relative_path_text(value, encoded):
        raise KernelError("workspace_path_denied", "Workspace路径不是规范相对路径")
    if value == ".":
        return value
    parts = value.split("/")
    if len(parts) > _MAX_PATH_PART_COUNT or any(part in {"", ".", ".."} for part in parts):
        raise KernelError("workspace_path_denied", "Workspace路径包含非法段")
    if platform == "windows":
        for part in parts:
            _validate_windows_path_part(part)
    # 全部段已拒绝空值、点与父引用；原输入就是规范形式，无需再构造路径对象。
    return value


def _is_relative_path_text(value: str, encoded: bytes) -> bool:
    r"""判断路径文本是否具备相对路径的形式。

    只有同时满足下列条件才返回True：UTF-8编码非空且不超过`_MAX_PATH_BYTES`字节；不以`/`或`\\`
    开头；不含`\\`；没有盘符前缀（如`C:`）；不含控制字符（U+0000到U+001F与U+007F）。

    Args:
        value: 路径文本。
        encoded: `value`的UTF-8编码，调用方已算好。

    Returns:
        全部条件成立时返回真，否则返回假。
    """
    return (
        bool(encoded)
        and len(encoded) <= _MAX_PATH_BYTES
        and not value.startswith(("/", "\\"))
        and "\\" not in value
        and _DRIVE_PREFIX.match(value) is None
        and _CONTROL_CHARACTER.search(value) is None
    )


def _validate_windows_path_part(part: str) -> None:
    """校验Windows上的一个路径段，拒绝会被系统改写或会打开设备的段。

    下列段都被拒绝：含“:”（会打开备用数据流）；以点或空格结尾（Windows会去掉结尾的点和空格，
    两个不同的名字会落到同一个文件上）；主名是保留设备名；超过 255 个UTF-16编码单元。

    Args:
        part: 一个路径段（非空，不是`.`或`..`）。

    Raises:
        KernelError: `workspace_path_denied`。
    """
    if ":" in part or part.endswith((".", " ")):
        raise KernelError("workspace_path_denied", "Windows路径包含ADS或折叠段")
    # 保留设备名带扩展名时同样指向设备（如`NUL.txt`），所以只比较第一个点之前的主名。
    stem = part.split(".", 1)[0].upper()
    if (
        stem in _WINDOWS_RESERVED
        or len(part.encode("utf-16-le")) // 2 > _MAX_WINDOWS_PART_UTF16_UNITS
    ):
        raise KernelError("workspace_path_denied", "Windows路径包含保留名或超长段")


def has_windows_short_name(path: str) -> bool:
    """判断模型提交的Windows路径是否有段形如8.3短名称（ADR 0170）。

    只用于模型提交的读写路径入口：目录遍历得到的都是长名称；仓库里真名就含“~数字”的文件在Windows
    上不能经读取工具和Patch按这个名称访问，改用命令工具。

    Args:
        path: 以`/`分隔的逻辑路径。

    Returns:
        任一段含“~”后接数字时返回真（例如`ENV~1`），否则返回假。
    """

    return any(_WINDOWS_SHORT_NAME.search(part) for part in path.split("/"))


def path_comparison_key(value: str, platform: PlatformKind) -> str:
    """返回判断两个路径是否指同一位置时用的键：先规范化，Windows上再做大小写折叠。

    Args:
        value: 逻辑路径。
        platform: 路径语义所属的平台。

    Returns:
        POSIX上是规范路径本身；Windows上是按`str.casefold`折叠后的规范路径。

    Raises:
        KernelError: 同`normalize_workspace_path`。
    """
    normalized = normalize_workspace_path(value, platform)
    return normalized.casefold() if platform == "windows" else normalized
