"""Process公开输出合同：历史纯摘要与经审计的有界诊断预览分版验证。

这些合同只用于校验。公开摘要的JSON由`trusted_output.trusted_process_public_output`从归档文档派生，
`trusted_actions.public_outcomes`再按`version`选出对应的合同验证；审计摘要按原JSON计算，不经这里重新
编码。v1到v4并存，是为了让已经审计过的旧结果仍能按原形状通过验证。
"""

from __future__ import annotations

import hashlib
from typing import Literal, Self

from pydantic import Field, model_validator

from harnessix.processes.supervision_contracts import MAX_PROCESS_OUTPUT_BYTES, ProcessStopReason
from harnessix.tools.contracts import ReadContract, Revision

# v2历史前缀预览上限，单位是UTF-8字节（每流 1 KiB）；只用于验证和重建已审计的v2结果。
MAX_PROCESS_PREVIEW_STREAM_BYTES = 1024
# v3与v4每流尾部预览上限（v4按去除转义序列后的正文计）：容纳常见Python Traceback或
# pytest失败摘要。两流正文最多16 KiB，JSON转义后最坏约32 KiB，仍低于默认64 KiB单结果视图
# 与1 MiB公开扫描预算。
MAX_PROCESS_TAIL_PREVIEW_STREAM_BYTES = 8 * 1024


class PublicProcessStreamSummary(ReadContract):
    """公开观察摘要；持久流有上限，观察字节数可能因最后一批输出越过上限。"""

    # Owner观察到的脱敏后输出字节数，含因落盘预算未写盘的部分。
    observed_bytes: int = Field(ge=0)
    observed_sha256: Revision  # 全部观察字节（脱敏后）的SHA-256。
    # 写入Run目录输出文件的前缀字节数，不超过 64 MiB（`MAX_PROCESS_OUTPUT_BYTES`）。
    persisted_bytes: int = Field(ge=0, le=MAX_PROCESS_OUTPUT_BYTES)
    truncated: bool  # 落盘字节数少于观察字节数时为真。
    eof: bool  # Owner正常读到了这一路的结尾时为真。

    @model_validator(mode="after")
    def consistent_prefix(self) -> Self:
        """校验落盘字节不多于观察字节、截断标志与两者的差一致，并且空流的摘要是空串的SHA-256。"""
        if (
            self.persisted_bytes > self.observed_bytes
            or self.truncated != (self.persisted_bytes < self.observed_bytes)
            or (
                self.observed_bytes == 0 and self.observed_sha256 != hashlib.sha256(b"").hexdigest()
            )
        ):
            raise ValueError("公开Process流摘要不一致")
        return self


class _PublicProcessOutputFields(ReadContract):
    """两版共用终态事实约束，不给历史摘要追加默认字段。"""

    # 公开格式版本；各子类收窄为`trusted-process-output/v1`～`v4`之一。
    version: str
    # Process Profile标识：1～64 个字符，小写字母开头，其余是小写字母、数字、`_`、`-`。
    profile: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    process_id: str = Field(pattern=r"^[0-9a-f-]{36}$")  # Lease的Process ID，UUID文本形式。
    state: Literal["exited", "failed", "unknown"]  # Lease的终态。
    # 目标进程的退出码；只有`exited`时有值，其余为`None`（必须显式给出，没有默认值）。
    returncode: int | None
    # 停止原因；`failed`只能是`launch_failed`，`unknown`只能是`host_lost`、`cleanup_failed`或
    # `unknown`。
    stop_reason: ProcessStopReason
    stdout: PublicProcessStreamSummary  # stdout的公开计量。
    stderr: PublicProcessStreamSummary  # stderr的公开计量。
    # 归档包含完整输出时为真；为真要求两路都读到结尾且未截断，为假也可能只是归档层截断。
    complete: bool

    @model_validator(mode="after")
    def truthful_terminal(self) -> Self:
        """校验终态事实自洽。

        只有exited带`returncode`；`complete`为真时两路都已读到结尾且未截断；
        failed、unknown的停止原因在各自允许的范围内。
        """
        if (self.state == "exited") != (self.returncode is not None) or (
            self.complete
            and not all(item.eof and not item.truncated for item in (self.stdout, self.stderr))
        ):
            raise ValueError("公开Process终态摘要不一致")
        if self.state == "failed" and self.stop_reason != "launch_failed":
            raise ValueError("公开Process启动失败原因不一致")
        if self.state == "unknown" and self.stop_reason not in {
            "host_lost",
            "cleanup_failed",
            "unknown",
        }:
            raise ValueError("公开Process未知状态原因不一致")
        return self


class PublicProcessOutputSummary(_PublicProcessOutputFields):
    """与既有public_output形状相同；验证使用原JSON，不重编码审计摘要。"""

    version: Literal["trusted-process-output/v1"]  # v1：纯摘要，没有诊断预览。


class PublicProcessStreamPreview(ReadContract):
    """UTF-8前缀；二进制或控制字符流返回null，不替换原字节或伪造诊断。"""

    # 归档流开头至多 1024 字节的文本，末尾不完整的多字节字符被去掉；整个归档流不是可显示
    # UTF-8时为`None`。`max_length`按Unicode字符数限制，字节数由`size_bytes`限制。
    text: str | None = Field(max_length=MAX_PROCESS_PREVIEW_STREAM_BYTES)
    # `text`的UTF-8字节数，0 到 1024；`text`为`None`时为 0。
    size_bytes: int = Field(ge=0, le=MAX_PROCESS_PREVIEW_STREAM_BYTES)
    truncated: bool  # 预览字节数少于该路观察字节数时为真。

    @model_validator(mode="after")
    def truthful_text(self) -> Self:
        """校验正文的字节数与可显示性。

        `size_bytes`是正文的UTF-8字节数；正文只含可显示字符与制表、回车、换行；
        正文为null时长度必须为零。
        """
        if self.text is None:
            if self.size_bytes != 0:
                raise ValueError("不可见预览不能携带正文长度")
        elif len(self.text.encode("utf-8")) != self.size_bytes or any(
            not char.isprintable() and char not in "\t\r\n" for char in self.text
        ):
            raise ValueError("诊断预览不是有界可显示UTF-8")
        return self


# v2诊断预览：stdout与stderr各一段前缀。
class PublicProcessDiagnosticPreview(ReadContract):
    stdout: PublicProcessStreamPreview  # stdout的前缀预览。
    stderr: PublicProcessStreamPreview  # stderr的前缀预览。


class PublicProcessOutputSummaryV2(_PublicProcessOutputFields):
    """预览进入Router输出摘要；归档文档仍保留原v1字节和完整二进制流。"""

    version: Literal["trusted-process-output/v2"]  # v2：每流前至多 1 KiB 的前缀预览。
    diagnostic_preview: PublicProcessDiagnosticPreview  # 两路的前缀预览。

    @model_validator(mode="after")
    def consistent_preview(self) -> Self:
        """校验各流预览不超过落盘字节数，并且`truncated`当且仅当预览字节少于观察字节。"""
        for name in ("stdout", "stderr"):
            stream = getattr(self, name)
            preview = getattr(self.diagnostic_preview, name)
            if preview.size_bytes > stream.persisted_bytes or preview.truncated != (
                preview.size_bytes < stream.observed_bytes
            ):
                raise ValueError("诊断预览与观察摘要不一致")
        return self


class PublicProcessStreamTail(ReadContract):
    """归档流的UTF-8尾部：Traceback与失败摘要在末尾；offset是首字节在该流中的字节偏移。"""

    # 尾部文本，至多 8192 字节，起点落在完整字符上；不可显示时为`None`。`max_length`按Unicode
    # 字符数限制，字节数由`size_bytes`限制。
    text: str | None = Field(max_length=MAX_PROCESS_TAIL_PREVIEW_STREAM_BYTES)
    # 预览覆盖的原流区间的起始字节偏移，与归档分片的`offset`同义，0 到 64 MiB；`text`为`None`
    # 时为 0。
    offset: int = Field(ge=0, le=MAX_PROCESS_OUTPUT_BYTES)
    # `text`的UTF-8字节数，0 到 8192；`text`为`None`时为 0。
    size_bytes: int = Field(ge=0, le=MAX_PROCESS_TAIL_PREVIEW_STREAM_BYTES)
    # v3：预览字节数少于观察字节数时为真；v4：预览字节数加被去除的转义字节数少于观察字节数时为真。
    # `text`为`None`时总是真。
    truncated: bool

    @model_validator(mode="after")
    def truthful_text(self) -> Self:
        """校验正文的字节数与可显示性；正文为null时长度与偏移都必须为零。"""
        if self.text is None:
            if self.size_bytes != 0 or self.offset != 0:
                raise ValueError("不可见预览不能携带正文长度或偏移")
        elif len(self.text.encode("utf-8")) != self.size_bytes or any(
            not char.isprintable() and char not in "\t\r\n" for char in self.text
        ):
            raise ValueError("诊断预览不是有界可显示UTF-8")
        return self


# v3诊断预览：stdout与stderr各一段尾部。
class PublicProcessDiagnosticTail(ReadContract):
    stdout: PublicProcessStreamTail  # stdout的尾部预览。
    stderr: PublicProcessStreamTail  # stderr的尾部预览。


class PublicProcessOutputSummaryV3(_PublicProcessOutputFields):
    """v2的1 KiB前缀常截去Traceback末尾；v3改为每流最多8 KiB尾部，其余事实与v2相同。"""

    version: Literal["trusted-process-output/v3"]  # v3：每流最后至多 8 KiB 的尾部预览。
    diagnostic_preview: PublicProcessDiagnosticTail  # 两路的尾部预览。

    @model_validator(mode="after")
    def consistent_preview(self) -> Self:
        """校验各流预览区间落在落盘字节之内，并且`truncated`当且仅当预览字节少于观察字节。"""
        for name in ("stdout", "stderr"):
            stream = getattr(self, name)
            preview = getattr(self.diagnostic_preview, name)
            if preview.offset + preview.size_bytes > stream.persisted_bytes or (
                preview.truncated != (preview.size_bytes < stream.observed_bytes)
            ):
                raise ValueError("诊断预览与观察摘要不一致")
        return self


class PublicProcessStreamTailV4(PublicProcessStreamTail):
    """去除终端转义序列后的UTF-8尾部。

    预览覆盖原流从offset到归档末尾的字节，其中removed_escape_bytes字节是被去除的转义序列。
    """

    # `[offset, 归档末尾)`区间内被去除的终端转义序列字节数，0 到 64 MiB；`text`为`None`时为 0。
    # `offset + size_bytes + removed_escape_bytes`等于该路的归档字节数。
    removed_escape_bytes: int = Field(ge=0, le=MAX_PROCESS_OUTPUT_BYTES)

    @model_validator(mode="after")
    def truthful_removal(self) -> Self:
        """校验正文为null的预览不携带被去除的转义字节数。"""
        if self.text is None and self.removed_escape_bytes != 0:
            raise ValueError("不可见预览不能携带去除字节数")
        return self


# v4诊断预览：stdout与stderr各一段去除终端转义序列后的尾部。
class PublicProcessDiagnosticTailV4(ReadContract):
    stdout: PublicProcessStreamTailV4  # stdout去除转义序列后的尾部预览。
    stderr: PublicProcessStreamTailV4  # stderr去除转义序列后的尾部预览。


class PublicProcessOutputSummaryV4(_PublicProcessOutputFields):
    """v3遇到颜色等转义序列即整流不可显示；v4先去除完整转义序列再取尾部。

    其他控制字符仍使该流预览为null；其余事实与v3相同。
    """

    # v4：新结果的预览版本，每流去除终端转义序列后最后至多 8 KiB 的正文。
    version: Literal["trusted-process-output/v4"]
    diagnostic_preview: PublicProcessDiagnosticTailV4  # 两路去除转义序列后的尾部预览。

    @model_validator(mode="after")
    def consistent_preview(self) -> Self:
        """校验各流预览覆盖的原流区间与观察摘要一致。

        覆盖区间是正文加被去除的转义序列，必须落在落盘字节之内；
        `truncated`当且仅当覆盖的字节少于观察字节。
        """
        for name in ("stdout", "stderr"):
            stream = getattr(self, name)
            preview = getattr(self.diagnostic_preview, name)
            # 预览代表的原流字节数：显示正文加上被去除的转义序列。
            covered = preview.size_bytes + preview.removed_escape_bytes
            if preview.offset + covered > stream.persisted_bytes or (
                preview.truncated != (covered < stream.observed_bytes)
            ):
                raise ValueError("诊断预览与观察摘要不一致")
        return self
