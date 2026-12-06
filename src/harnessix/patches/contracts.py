"""精确编辑的合同：一条编辑`ExactEdit`、它的文本规则与字节上限。

现行工作区补丁动作（`delivery.trusted_action`）用`ExactEdit`描述模型发来的每条编辑，并把它们交给
`planner.apply_exact_edits`。
"""

from __future__ import annotations

from typing import Self

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from harnessix.tools.contracts import ReadContract

# 编辑后完整文件的字节上限（1 MiB）：`apply_exact_edits`未给`max_bytes`时用它。
MAX_PATCH_BYTES = 1024 * 1024
# 一条编辑old_text与new_text的UTF-8字节合计上限（128 KiB）；也用作两个字段各自的
# `max_length`，那里按Unicode字符数计。
MAX_EDIT_BYTES = 128 * 1024


def text_bytes(value: str) -> bytes:
    """返回编辑文本的UTF-8字节；文本必须能编码，且除制表、回车、换行外不含控制字符。

    Args:
        value: 编辑文本（old_text或new_text）。

    Returns:
        UTF-8编码。

    Raises:
        ValueError: 文本不能编码或含不支持的控制字符。
    """
    try:
        result = value.encode("utf-8")
    except UnicodeError:
        raise ValueError("编辑文本必须是合法 UTF-8") from None
    if any((ord(c) < 32 and c not in "\t\r\n") or ord(c) == 127 for c in value):
        raise ValueError("编辑文本含不支持的控制字符")
    return result


# 一条精确编辑：把文件里唯一出现的old_text换成new_text（规则见planner.apply_exact_edits）。
# old_text与new_text相同的编辑合同照常接受，规划时跳过。
class ExactEdit(ReadContract):
    # 要替换的原文，至少1个字符，必须在文件里唯一出现。
    old_text: str = Field(min_length=1, max_length=MAX_EDIT_BYTES)
    # 替换后的文本，可以为空（删除这段原文）；写入时换行风格跟随被替换处。
    new_text: str = Field(max_length=MAX_EDIT_BYTES)

    @model_validator(mode="after")
    def valid_edit(self) -> Self:
        """old_text与new_text的UTF-8合计不超过MAX_EDIT_BYTES，超出时给出可原样反馈给模型的固定错误。"""
        # old_text与new_text相同的编辑不改变文件：合同照常接受，规划时跳过（ADR 0179）。此前它让
        # 整批作废，而模型重发时几乎总是只删掉这一条（NL2RepoBench 2026-11-17：21次里20次）。
        # 固定措辞的harnessix_错误可原样反馈给模型（参数反馈白名单），不含输入值。
        if len(text_bytes(self.old_text)) + len(text_bytes(self.new_text)) > MAX_EDIT_BYTES:
            raise PydanticCustomError(
                "harnessix_exact_edit_too_large",
                "this edit exceeds the UTF-8 size limit; split it into smaller edits",
            )
        return self
