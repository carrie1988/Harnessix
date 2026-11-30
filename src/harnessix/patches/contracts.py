"""精确编辑与单文件Patch计划的合同：编辑、提案、计划清单，以及宿主私有的准备结果。

`ExactEdit`由现行工作区补丁动作使用；提案与清单是历史受管Patch计划的组成部分（`bridge_contracts`）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from harnessix.domain.digests import digest
from harnessix.tools.contracts import ReadContract, ReadToolError, Revision
from harnessix.tools.workspace import _parts

# 单个文件前后镜像的字节上限、单条编辑与整份提案的UTF-8上限，以及一份提案的编辑数上限。
# 前镜像与后镜像各自的字节上限（1 MiB）；`apply_exact_edits`未给`max_bytes`时也用它。
MAX_PATCH_BYTES = 1024 * 1024
# 一条编辑old_text与new_text的UTF-8字节合计上限（128 KiB）；也用作两个字段各自的
# `max_length`，那里按Unicode字符数计。
MAX_EDIT_BYTES = 128 * 1024
# 一份受管Patch提案全部编辑的UTF-8字节合计上限（256 KiB）。
MAX_PROPOSAL_BYTES = 256 * 1024
# 一份受管Patch提案的编辑条数上限。
MAX_EDITS = 32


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


def patch_path(value: str) -> str:
    """校验Patch路径是指向具体文件的受限相对路径，原样返回。

    语法规则见`tools.workspace._parts`（默认上限 1024 字节、64 段）：不能是根`.`、绝对路径、
    含`..`或反斜杠。只检查语法，不访问文件系统。

    Args:
        value: 路径。

    Returns:
        原样返回的`value`。

    Raises:
        ValueError: 路径为空、越界或含被拒绝的部分。
    """
    try:
        if not _parts(value):
            raise ValueError("Patch 必须定位具体文件")
    except ReadToolError:
        raise ValueError("Patch 路径必须是受限相对路径") from None
    return value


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


# 历史受管Patch的单文件提案（apply_patch的参数）：路径、读取时的revision与至多MAX_EDITS条编辑。
class PatchProposal(ReadContract):
    # 相对Workspace根的文件路径，1～1024个字符，语法见`patch_path`。
    path: str = Field(min_length=1, max_length=1024)
    # 模型读取该文件时得到的revision；准备时必须与当前文件一致。
    expected_revision: Revision
    # 1～32条编辑；不改变内容的编辑在这里拒绝。
    edits: tuple[ExactEdit, ...] = Field(min_length=1, max_length=MAX_EDITS)

    # `path`字段的校验器，见`patch_path`。
    _path = field_validator("path")(patch_path)

    @model_validator(mode="after")
    def bounded_proposal(self) -> Self:
        """拒绝不改变内容的编辑（固定错误，点名下标），并限制全部编辑的UTF-8总量。"""
        # 受管Patch的成功结果没有可携带说明的字段：不改变内容的编辑在这里仍然拒绝，不静默跳过
        # （ADR 0129第2.3节）。Workspace Patch改为跳过并在成功结果里点名（ADR 0179）。
        for index, edit in enumerate(self.edits):
            if edit.old_text == edit.new_text:
                raise PydanticCustomError(
                    "harnessix_exact_edit_no_change",
                    "edits[{index}]: old_text and new_text are identical, so this edit changes "
                    "nothing; delete this edit if the file already has the text you want, "
                    "otherwise put the intended text in new_text",
                    {"index": index},
                )
        if (
            sum(len(e.old_text.encode()) + len(e.new_text.encode()) for e in self.edits)
            > MAX_PROPOSAL_BYTES
        ):
            raise ValueError("全部编辑 UTF-8 总量超限")
        return self


# 单文件Patch计划的清单：路径、工作区与源文件revision、权限、提案摘要、前后镜像的摘要与大小；
# fingerprint是其余字段的摘要。
class PatchManifest(ReadContract):
    # 清单格式版本。
    version: Literal["patch-plan/v1"] = "patch-plan/v1"
    # 文件路径，与提案相同。
    path: str = Field(min_length=1, max_length=1024)
    # Workspace的`scope`（策略、根路径与根身份的摘要）；复核时必须与当前Workspace相同。
    workspace_scope: Revision
    # 准备时文件的revision。
    source_revision: Revision
    # 准备时文件的权限位（0～0o777）。
    source_mode: int = Field(ge=0, le=0o777)
    # 提案规范JSON的摘要。
    proposal_sha256: Revision
    # 前镜像的SHA-256。
    before_sha256: Revision
    # 后镜像的SHA-256；必须与前镜像不同。
    after_sha256: Revision
    # 前镜像字节数，0～1 MiB。
    before_bytes: int = Field(ge=0, le=MAX_PATCH_BYTES)
    # 后镜像字节数，0～1 MiB。
    after_bytes: int = Field(ge=0, le=MAX_PATCH_BYTES)
    # 提案的编辑条数，1～32。
    edit_count: int = Field(ge=1, le=MAX_EDITS)
    # 除自身外全部字段的摘要。
    fingerprint: Revision

    # `path`字段的校验器，见`patch_path`。
    _path = field_validator("path")(patch_path)

    @model_validator(mode="after")
    def valid_fingerprint(self) -> Self:
        """fingerprint必须等于其余字段的摘要，且前后镜像不能相同。"""
        if self.fingerprint != digest(self.model_dump(mode="json", exclude={"fingerprint"})):
            raise ValueError("Patch manifest 指纹不一致")
        if self.before_sha256 == self.after_sha256:
            raise ValueError("Patch 不包含内容变化")
        return self


@dataclass(frozen=True, slots=True)
class PreparedPatch:
    """宿主私有内容，不是审批凭证或已提交效果；使用前须复核。

    由`planner.prepare_patch`构造，`validate_prepared`与`verify_prepared`复核；不可变，
    正文不出现在`repr`里。

    Attributes:
        manifest: 计划清单。
        proposal: 准备时使用的提案。
        before: 完整前镜像。
        after: 完整后镜像。
    """

    manifest: PatchManifest
    proposal: PatchProposal = field(repr=False)
    before: bytes = field(repr=False)
    after: bytes = field(repr=False)
