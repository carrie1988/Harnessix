"""指出一批Patch里哪些文件项的路径不能写：只读模型所发参数，不访问工作区。

规划期的路径拒绝经Router按固定码表归一，不带下标；模型只知道“某个路径不能写”，只能整批重试
（NL2RepoBench 2026-11-17 autojump：一批6个文件里有一个`.gitattributes`，同一批连发5次）。
这里用与规划相同的纯路径规则（`trusted_action._normalized_files`）重新定位，让模型只改出错的一项。
说明只引用固定规则里的名称与files下标，不回显模型提交的路径。定位不到时（例如路径穿过符号链接，
要观察工作区才知道）返回空，调用方沿用原有的通用说明。
"""

from __future__ import annotations

from harnessix.domain.errors import KernelError
from harnessix.workspace.contracts import PlatformKind
from harnessix.workspace.paths import (
    has_windows_short_name,
    normalize_workspace_path,
    path_comparison_key,
)
from harnessix.workspace.protected_name_contracts import (
    PATCH_DENIED_NAME_PREFIX,
    PATCH_DENIED_NAMES,
)

# 一条拒绝说明里最多列出的文件项数。
MAX_LISTED_DENIALS = 4
# 路径不符合Workspace相对路径语法、`normalize_workspace_path`拒绝时给模型的固定英文说明。
_NOT_A_WORKSPACE_PATH = (
    "its path is not a workspace path; use a path relative to the workspace root such as "
    'src/app.py (not absolute, without ".." and without backslashes)'
)


def protected_path_reason(path: str, platform: PlatformKind) -> str | None:
    """规范路径为什么不能由补丁写入；可以写时为None。规划器（`planner._protected`）按它判定。

    任一段`casefold`后是`PATCH_DENIED_NAMES`之一或以`.env`开头时拒绝；Windows上8.3短名称
    （GIT~1会落到.git，ADR 0170）也拒绝。名称的来源见`workspace.protected_name_contracts`
    （ADR 0206）。

    Args:
        path: 规范路径。
        platform: 路径语义所属的平台；只有`windows`才检查8.3短名称。

    Returns:
        英文原因（只含固定规则里的名称，不含模型提交的路径），或可以写时的`None`。
    """
    for component in path.split("/"):
        folded = component.casefold()
        if folded in PATCH_DENIED_NAMES:
            return f'its path contains the protected name "{folded}", which a patch cannot write'
        if folded.startswith(PATCH_DENIED_NAME_PREFIX):
            return "its path contains a protected name (.env*), which a patch cannot write"
    if platform == "windows" and has_windows_short_name(path):
        return "its path contains an 8.3 short name such as GIT~1; use the full name"
    return None


def denied_patch_entries(files: object, platform: PlatformKind) -> tuple[str, ...]:
    """每个路径不能写的文件项一句说明（至多MAX_LISTED_DENIALS句），按files下标排列。

    Args:
        files: 模型调用参数里的`files`值（未经校验的JSON）；不是列表时视为无法定位。
        platform: 路径语义所属的平台。

    Returns:
        形如`files[i]: <原因>`的说明，至多4句；没有可定位的拒绝时为空元组。
    """
    if type(files) is not list:
        return ()
    denials: list[str] = []
    first_use: dict[str, int] = {}
    for index, item in enumerate(files):
        path = item.get("path") if type(item) is dict else None
        if type(path) is not str:
            continue
        reason = _entry_reason(path, platform, index, first_use)
        if reason is not None:
            denials.append(f"files[{index}]: {reason}")
            if len(denials) == MAX_LISTED_DENIALS:
                break
    return tuple(denials)


def _entry_reason(
    path: str, platform: PlatformKind, index: int, first_use: dict[str, int]
) -> str | None:
    """一个文件项的路径不能写的原因；可以写时为None，并登记它的比较键供后面的项判重。

    Args:
        path: 模型给出的原始路径。
        platform: 路径语义所属的平台。
        index: 该项在`files`里的下标。
        first_use: 比较键到首次出现下标的登记表；可以写的项登记进去。

    Returns:
        英文原因（不能规范化、是根、与前面某项重复、命中保护名称），或可以写时的`None`。
    """
    try:
        normalized = normalize_workspace_path(path, platform)
    except KernelError:
        return _NOT_A_WORKSPACE_PATH
    if normalized == ".":
        return "its path is the workspace root, not a file"
    key = path_comparison_key(normalized, platform)
    if key in first_use:
        return f"its path names the same file as files[{first_use[key]}]"
    reason = protected_path_reason(normalized, platform)
    if reason is None:
        first_use[key] = index
    return reason
