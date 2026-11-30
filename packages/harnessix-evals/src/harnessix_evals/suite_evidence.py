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
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")


def distinct_evidence_roots(work_root: Path, evidence_root: Path) -> tuple[Path, Path]:
    """拒绝把公开证据写入私有运行目录或其父子目录。"""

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
    """递归拒绝正文型字段、宿主绝对路径和调用方指定的私有标识。"""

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
