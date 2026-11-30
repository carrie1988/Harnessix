"""Workspace Patch的紧凑模型可见合同：同一严格解码模型，较短描述与Schema。

只改变模型看到的文字与Schema形状；参数仍由 `WorkspacePatchInput` 以JSON模式严格校验，
因此非法组合（如edit携带content）照旧在宿主侧失败，不放宽任何执行、审批或恢复语义。
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Literal

from pydantic import BaseModel, JsonValue

from harnessix.delivery.trusted_action_contracts import WorkspacePatchInput

# 补丁Tool向模型公布哪一份合同：standard是完整描述加由输入模型生成的Schema，compact是较短的一份。
WorkspacePatchContract = Literal["standard", "compact"]
# 紧凑合同的Tool版本；与标准合同的版本不同，两份合同的绑定因此互不相同。
WORKSPACE_PATCH_COMPACT_VERSION = "harnessix.workspace-patch-compact/v1"

# 紧凑合同发给模型的Tool描述（英文原文）；进入Tool指纹，改动会使旧调用与旧批准失效。
COMPACT_WORKSPACE_PATCH_DESCRIPTION = (
    "Approval-gated transactional write of up to 16 workspace text files. Prefer operation "
    '"edit": path, expected_sha256 (full content_sha256 from a complete read_file of that '
    "file, never revision) and edits [{old_text, new_text}]; copy each old_text exactly from "
    "observed source, unique in the file, edits non-overlapping, all edits of one file in one "
    'entry. "create": path, content, mode 420 or 493. "replace": rewrite a fully read file '
    'with expected_sha256, content and mode. "delete": expected_sha256. content is full file '
    "text, not a diff."
)

# 紧凑Schema里一项精确编辑的形状：只有必填的`old_text`与`new_text`两个字符串，不允许其他字段。
_EXACT_EDIT: dict[str, JsonValue] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["old_text", "new_text"],
    "properties": {"old_text": {"type": "string"}, "new_text": {"type": "string"}},
}

# 紧凑合同发给模型的参数Schema：`files`为1～16项，每项必填`operation`与`path`，其余字段可选；
# 上限（16个文件、每文件32项编辑）与`WorkspacePatchInput`一致。各操作的字段组合不在Schema里
# 表达，由`WorkspacePatchInput`的校验器在解码时检查。
_COMPACT_INPUT_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["files"],
    "properties": {
        "files": {
            "type": "array",
            "minItems": 1,
            "maxItems": 16,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["operation", "path"],
                "properties": {
                    "operation": {
                        "type": "string",
                        "enum": ["edit", "create", "replace", "delete"],
                    },
                    "path": {"type": "string"},
                    "expected_sha256": {"type": "string"},
                    "edits": {"type": "array", "minItems": 1, "maxItems": 32, "items": _EXACT_EDIT},
                    "content": {"type": "string"},
                    "mode": {"type": "integer", "enum": [420, 493]},
                },
            },
        }
    },
}


def compact_workspace_patch_schema() -> dict[str, JsonValue]:
    """返回紧凑输入Schema的一份独立副本。

    Returns:
        `_COMPACT_INPUT_SCHEMA`的深拷贝；调用方修改它不会影响模块常量。
    """
    return deepcopy(_COMPACT_INPUT_SCHEMA)


def decode_compact_workspace_patch(arguments: dict[str, JsonValue]) -> BaseModel:
    """与Router标准解码完全相同的JSON模式校验；省略字段按原合同默认为null。

    Args:
        arguments: 模型发来的参数JSON对象。

    Returns:
        严格校验后的`WorkspacePatchInput`。

    Raises:
        pydantic.ValidationError: 参数不合补丁输入合同（字段组合、上限、重复路径）。
        ValueError: `arguments`含NaN或无穷大，无法序列化为JSON。
    """
    return WorkspacePatchInput.model_validate_json(
        json.dumps(arguments, ensure_ascii=False, allow_nan=False)
    )
