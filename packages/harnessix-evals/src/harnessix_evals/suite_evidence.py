"""公开Suite证据的发布前检查：目录隔离与内容脱敏。

评测运行产生两类目录：只在本机保留的私有运行目录（Workspace、Transcript、模型往来），
以及可以随CI制品公开的证据目录。本模块只回答两个问题：

- 两个目录是否相互分离（`distinct_evidence_roots`）；
- 准备公开的JSON里是否混入正文、宿主路径或私有运行身份（`validate_publishable_suite_evidence`）。

不负责生成或写入证据文件，那是各Suite入口脚本自己的事。
"""

from __future__ import annotations

import re
from pathlib import Path

from harnessix.domain.errors import KernelError

# 公开证据里禁止出现的字典键：这些键承载 Prompt、回答、工具参数与输出、Diff、密钥或私有运行目录，
# 出现即说明调用方把私有内容放进了待发布的 JSON。
_FORBIDDEN_KEYS = {
    "arguments",
    "diff",
    "prompt",
    "response",
    "secret",
    "tool_output",
    "work_root",
    "workspace",
}
# Windows 绝对路径的开头：盘符、冒号与正斜杠或反斜杠，例如`C:\`或`C:/`。
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")


def distinct_evidence_roots(work_root: Path, evidence_root: Path) -> tuple[Path, Path]:
    """拒绝把公开证据写入私有运行目录或其父子目录。

    两个路径都先按`resolve(strict=False)`解析（目录不需要已存在）再比较。

    Args:
        work_root: Suite 私有运行根目录。
        evidence_root: 准备写入公开证据的目录。

    Returns:
        二元组（解析后的私有运行目录，解析后的公开证据目录）。

    Raises:
        KernelError: 两个目录相同或一个是另一个的祖先时抛出，错误码
            `eval_suite_evidence_scope_invalid`。
    """

    work = work_root.resolve(strict=False)
    evidence = evidence_root.resolve(strict=False)
    if work == evidence or work in evidence.parents or evidence in work.parents:
        raise KernelError(
            "eval_suite_evidence_scope_invalid",
            "Suite私有运行目录与公开证据目录必须相互分离",
        )
    return work, evidence


def validate_publishable_suite_evidence(
    value: object,
    *,
    forbidden_fragments: tuple[str, ...] = (),
) -> None:
    """递归拒绝正文型字段、宿主绝对路径和调用方指定的私有标识。

    检查规则：字典的键与`_FORBIDDEN_KEYS`有交集时拒绝，然后递归检查每个值（键本身不做路径与片段
    检查）；列表递归检查每个元素；字符串以`/`或 Windows 盘符开头时拒绝，包含任一非空的私有片段时
    拒绝；其他类型（数字、布尔、`None`，以及元组等非 JSON 容器）不检查。

    Args:
        value: 准备公开的 JSON 值，通常是`json.loads`的结果或模型的`model_dump(mode="json")`。
        forbidden_fragments: 调用方指定的私有片段，例如私有运行目录路径或 Run ID；空字符串被忽略。

    Raises:
        KernelError: 发现违规内容时抛出，错误码都是`eval_suite_evidence_sensitive`，消息分别为
            “公开Suite证据包含禁止字段”“公开Suite证据包含宿主绝对路径”“公开Suite证据包含私有运行身
            份”。
    """

    if isinstance(value, dict):
        if _FORBIDDEN_KEYS.intersection(value):
            raise KernelError("eval_suite_evidence_sensitive", "公开Suite证据包含禁止字段")
        for item in value.values():
            validate_publishable_suite_evidence(
                item,
                forbidden_fragments=forbidden_fragments,
            )
    elif isinstance(value, list):
        for item in value:
            validate_publishable_suite_evidence(
                item,
                forbidden_fragments=forbidden_fragments,
            )
    elif isinstance(value, str):
        if value.startswith("/") or _WINDOWS_ABSOLUTE.match(value):
            raise KernelError("eval_suite_evidence_sensitive", "公开Suite证据包含宿主绝对路径")
        if any(fragment and fragment in value for fragment in forbidden_fragments):
            raise KernelError("eval_suite_evidence_sensitive", "公开Suite证据包含私有运行身份")
