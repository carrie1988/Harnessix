"""Workspace事务审阅Diff的内容编码：由一组文件修改与只读Blob端口生成Diff正文和结构化条目。

输出是纯内容：不携带事务身份、批准或业务认证，调用方（`diff.py`）负责把它绑定到事务与计划指纹。
正文是类unified diff的文本，每段以`diff --harnessix`开头；二进制文件、密钥与证书文件只写前后
摘要；内容相同的一删一增在候选唯一时合并为重命名。

本模块不读磁盘，不核对路径或归属。
"""

from __future__ import annotations

import difflib
import hashlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from io import StringIO

from harnessix.delivery.contracts import MAX_WORKSPACE_DIFF_BYTES as MAX_DIFF_CONTENT_BYTES
from harnessix.delivery.contracts import DiffKind, WorkspaceDiffEntry, WorkspaceMutation
from harnessix.delivery.preserved_mode_contracts import (
    GIT_REPRESENTABLE_MODES,
    WorkspaceDiffEntryV2,
    WorkspaceMutationV2,
)
from harnessix.tools.workspace import is_key_or_certificate_file


class DiffContentLimitError(ValueError):
    """完整输出超出声明上限时整体拒绝，不携带正文或路径。"""

    def __init__(self) -> None:
        """构造固定消息“完整Diff超过声明容量”的错误。"""
        super().__init__("完整Diff超过声明容量")


@dataclass(frozen=True, slots=True)
class WorkspaceDiffContent:
    """仅保存完整审阅内容；调用者仍须绑定自己的来源、版本和新批准。

    由`build_diff_content`构造，不可变；正文与条目不出现在`repr`里。

    Attributes:
        entries: 结构化条目，按（原路径或路径, 路径）排序；重命名合并为一条。
        text: 完整Diff正文。
        utf8_bytes: 正文的UTF-8字节数。
        sha256: 正文的SHA-256。
    """

    entries: tuple[WorkspaceDiffEntry, ...] = field(repr=False)
    text: str = field(repr=False)
    utf8_bytes: int
    sha256: str


@dataclass(slots=True)
class _DiffTextBuffer:
    """逐片完整UTF-8记账；None仅用于旧门面保留原Document最终校验。

    Attributes:
        limit: 正文的UTF-8字节上限；`None`表示不设限（由调用方的文档合同校验）。
        stream: 累积正文的缓冲区。
        size: 已写入正文的UTF-8字节数。
    """

    limit: int | None
    stream: StringIO = field(default_factory=StringIO, repr=False)
    size: int = 0

    def append(self, chunk: str) -> None:
        """追加一段正文并累计其UTF-8字节数；超过上限时抛出`DiffContentLimitError`。

        超限时本段不写入，已写入的部分保留在缓冲区里，但调用方随即放弃整个结果。

        Args:
            chunk: 一段正文。

        Raises:
            DiffContentLimitError: 累计字节数将超过`limit`。
            UnicodeError: `chunk`含有不能编码为UTF-8的代理字符。
        """
        size = len(chunk.encode("utf-8", errors="strict"))
        if self.limit is not None and self.size + size > self.limit:
            raise DiffContentLimitError()
        # 流式累积完整正文，避免把全部逐行小字符串长期保存在列表中。
        self.stream.write(chunk)
        self.size += size


def build_diff_content(
    mutations: tuple[WorkspaceMutation, ...],
    read_blob: Callable[[str], bytes],
    *,
    max_utf8_bytes: int | None,
    checkpoint: Callable[[], None],
    missing_newline_markers: bool = False,
    new_directories: tuple[str, ...] = (),
    hide_key_files: bool = False,
) -> WorkspaceDiffContent:
    """消费宿主已核验的Mutation和只读正文端口；不替代路径、归属或CAS核验。

    流程：
    1. 校验参数（`_validate_diff_arguments`）。
    2. 找出可合并为重命名的“一删一增”（`_find_rename_pairs`）。
    3. 先写`new directory`行，再写各重命名段，最后按成员顺序写其余成员的段；每段写入时累计字节数，
       超过上限立即整体拒绝，不返回部分正文。
    4. 条目按（原路径或路径, 路径）排序，计算正文的字节数与SHA-256。
    检查点在每个成员与每片正文之前调用，它抛出的异常原样传出。

    new_directories是发布时会补建的父目录：目录不是文件成员，没有自己的Diff段，
    在全部文件段之前各占一行`new directory <路径>`，审阅者据此看到完整的文件系统效果。
    hide_key_files为True时，密钥与证书文件（.key、.pem、.p12、.pfx）的段只写前后摘要，
    不写正文（ADR 0172）。

    Args:
        mutations: 事务的文件修改。
        read_blob: 按摘要读取前后像正文。
        max_utf8_bytes: 正文的字节上限；None表示不在这里设限，由调用方的文档合同校验。
        checkpoint: 生成期间反复调用的取消与期限检查。
        missing_newline_markers: 为True时只按LF分行，并为末行没有换行符的文件写出
            “No newline at end of file”标记。
        new_directories: 发布时会补建的父目录。
        hide_key_files: 是否隐藏密钥与证书文件的正文。

    Returns:
        按路径排序的结构化条目、Diff正文及其字节数与SHA-256。

    Raises:
        ValueError: 参数类型或范围不合法。
        DiffContentLimitError: 正文超过`max_utf8_bytes`。
    """

    # 第1步：参数。
    _validate_diff_arguments(
        max_utf8_bytes, missing_newline_markers, hide_key_files, read_blob, checkpoint
    )
    checkpoint()
    # 第2步：重命名配对；参与配对的路径不再单独成段。
    rename_pairs = _find_rename_pairs(mutations, checkpoint)
    renamed_paths = {item.path for pair in rename_pairs for item in pair}
    # 第3步：逐段写正文，累计字节数超过上限时整体拒绝。
    output = _DiffTextBuffer(max_utf8_bytes)
    for directory in new_directories:
        output.append(f"new directory {directory}\n")
    entries = [
        _append_rename_section(deleted, added, read_blob, output, checkpoint)
        for deleted, added in rename_pairs
    ]
    for mutation in mutations:
        checkpoint()
        if mutation.path in renamed_paths:
            continue
        entries.append(
            _append_change_section(
                mutation,
                read_blob,
                output,
                checkpoint,
                missing_newline_markers,
                hide_key_files and is_key_or_certificate_file(mutation.path),
            )
        )
    # 第4步：条目排序，计算正文的字节数与摘要。
    entries.sort(key=lambda item: (item.original_path or item.path, item.path))
    checkpoint()
    text = output.stream.getvalue()
    body = text.encode("utf-8", errors="strict")
    digest = hashlib.sha256(body).hexdigest()
    checkpoint()
    return WorkspaceDiffContent(tuple(entries), text, len(body), digest)


def _validate_diff_arguments(
    max_utf8_bytes: int | None,
    missing_newline_markers: bool,
    hide_key_files: bool,
    read_blob: Callable[[str], bytes],
    checkpoint: Callable[[], None],
) -> None:
    """校验`build_diff_content`的参数类型与范围。

    `max_utf8_bytes`为None，或是1到`MAX_DIFF_CONTENT_BYTES`之间的精确`int`（不接受`bool`与`int`
    的子类）；两个开关是精确的`bool`；`read_blob`与`checkpoint`可调用。

    Args:
        max_utf8_bytes: 正文字节上限，或`None`。
        missing_newline_markers: 是否写缺少末尾换行的标记。
        hide_key_files: 是否隐藏密钥与证书文件的正文。
        read_blob: 正文读取端口。
        checkpoint: 检查点。

    Raises:
        ValueError: 任一参数不合要求。
    """
    is_limit_valid = max_utf8_bytes is None or (
        type(max_utf8_bytes) is int and 1 <= max_utf8_bytes <= MAX_DIFF_CONTENT_BYTES
    )
    if (
        not is_limit_valid
        or type(missing_newline_markers) is not bool
        or type(hide_key_files) is not bool
        or not callable(read_blob)
        or not callable(checkpoint)
    ):
        raise ValueError("完整Diff参数无效")


def _append_rename_section(
    deleted: WorkspaceMutation,
    added: WorkspaceMutation,
    read_blob: Callable[[str], bytes],
    output: _DiffTextBuffer,
    checkpoint: Callable[[], None],
) -> WorkspaceDiffEntry:
    """为一对合并成重命名的删除与新增写出Diff段，返回重命名条目。

    重命名段只有段首行与`similarity index 100%`、`rename from`、`rename to`三行，不写正文差异；
    读一次原文件正文只是为了判断条目是否按二进制处理。

    Args:
        deleted: 被删除的成员（后像`absent`）。
        added: 新建的成员（前像`absent`），它的后像与`deleted`的前像相同。
        read_blob: 正文读取端口。
        output: 正文缓冲区。
        checkpoint: 检查点。

    Returns:
        `renamed`条目：路径是新路径，原路径是旧路径，前后版本相同。
    """
    checkpoint()
    body = _read_blob_or_empty(read_blob, deleted.before.sha256)
    checkpoint()
    is_binary = _decode_text(body) is None
    entry = _select_entry_type(added)(
        kind="renamed",
        path=added.path,
        original_path=deleted.path,
        before=deleted.before,
        after=added.after,
        binary=is_binary,
    )
    output.append(
        f"diff --harnessix a/{deleted.path} b/{added.path}\n"
        f"similarity index 100%\nrename from {deleted.path}\nrename to {added.path}\n"
    )
    return entry


def _find_rename_pairs(
    mutations: tuple[WorkspaceMutation, ...], checkpoint: Callable[[], None]
) -> list[tuple[WorkspaceMutation, WorkspaceMutation]]:
    """保留原唯一候选与已用目标规则，不把相同内容猜测为新的业务授权。

    规则：按成员顺序遍历每个删除；与它的前像完全相同（摘要、大小、权限）且尚未被配对的新建
    恰好只有一个时配成一对；有0个或多个候选时不配对，各自按删除与新建显示。重命名只是Diff的
    展示推断，发布时仍是两个独立成员。

    Args:
        mutations: 事务的文件修改。
        checkpoint: 每次比较前调用的检查点。

    Returns:
        `(删除成员, 新建成员)`对，按删除成员的顺序排列。
    """
    deletions = [item for item in mutations if item.after.presence == "absent"]
    additions = [item for item in mutations if item.before.presence == "absent"]
    result = []
    used: set[str] = set()
    for deleted in deletions:
        checkpoint()
        candidates = []
        for added in additions:
            checkpoint()
            if added.path not in used and deleted.before == added.after:
                candidates.append(added)
        if len(candidates) == 1:
            result.append((deleted, candidates[0]))
            used.add(candidates[0].path)
    return result


def _append_change_section(
    mutation: WorkspaceMutation,
    read_blob: Callable[[str], bytes],
    output: _DiffTextBuffer,
    checkpoint: Callable[[], None],
    markers: bool,
    hidden: bool,
) -> WorkspaceDiffEntry:
    """完整读取单项前后版本，逐片写入同一预算，再返回结构化条目；hidden时正文只以摘要表示。

    Args:
        mutation: 一个不参与重命名的成员。
        read_blob: 正文读取端口。
        output: 正文缓冲区。
        checkpoint: 检查点。
        markers: 是否写缺少末尾换行的标记。
        hidden: 是否只写前后摘要（密钥与证书文件）。

    Returns:
        `added`、`deleted`或`modified`条目；任一侧不是文本时`binary`为真。
    """
    before = _read_blob_or_empty(read_blob, mutation.before.sha256)
    checkpoint()
    after = _read_blob_or_empty(read_blob, mutation.after.sha256)
    checkpoint()
    before_text, after_text = _decode_text(before), _decode_text(after)
    binary = before_text is None or after_text is None
    kind: DiffKind = (
        "added"
        if mutation.before.presence == "absent"
        else "deleted"
        if mutation.after.presence == "absent"
        else "modified"
    )
    entry = _select_entry_type(mutation)(
        kind=kind,
        path=mutation.path,
        before=mutation.before,
        after=mutation.after,
        binary=binary,
    )
    for chunk in _iter_section_chunks(mutation, before_text, after_text, markers, hidden=hidden):
        checkpoint()
        output.append(chunk)
    return entry


def _select_entry_type(mutation: WorkspaceMutation) -> type[WorkspaceDiffEntry]:
    """条目与Mutation同代际：保留权限代际的文件版本不能写进原Diff条目合同。

    Args:
        mutation: 成员。

    Returns:
        成员是`WorkspaceMutationV2`时为`WorkspaceDiffEntryV2`，否则为`WorkspaceDiffEntry`。
    """
    return WorkspaceDiffEntryV2 if type(mutation) is WorkspaceMutationV2 else WorkspaceDiffEntry


def _read_blob_or_empty(reader: Callable[[str], bytes], digest: str | None) -> bytes:
    """按摘要读出正文；文件不存在（摘要为`None`）时返回空字节串。

    Args:
        reader: 正文读取端口。
        digest: 正文摘要，或`None`。

    Returns:
        正文；`digest`为`None`时为`b""`。
    """
    return b"" if digest is None else reader(digest)


def _decode_text(body: bytes) -> str | None:
    """把正文解码为文本；含NUL字节或不是合法UTF-8时按二进制处理，返回None。

    Args:
        body: 正文。

    Returns:
        解码后的文本，或二进制时的`None`。
    """
    if b"\0" in body:
        return None
    try:
        return body.decode("utf-8", errors="strict")
    except UnicodeError:
        return None


def _split_lines(text: str, lf_only: bool) -> list[str]:
    """把文本分行并保留行尾。

    lf_only为False时用`str.splitlines`（CR与Unicode行分隔符也算行尾）；为True时只以LF分行，
    不把CR或Unicode分隔符当成行尾。

    Args:
        text: 文本。
        lf_only: 是否只以LF分行。

    Returns:
        各行（含行尾）；空文本为空列表。
    """
    if not lf_only:
        return text.splitlines(keepends=True)
    with StringIO(text, newline="\n") as reader:
        return reader.readlines()


def _iter_section_chunks(
    mutation: WorkspaceMutation,
    before: str | None,
    after: str | None,
    missing_newline_markers: bool,
    *,
    hidden: bool = False,
) -> Iterator[str]:
    """逐片产出一个文件的Diff段：段首行、权限变化行，然后是正文差异或一行摘要。

    隐藏正文的文件与二进制文件只写前后摘要，不写差异。

    Args:
        mutation: 成员。
        before: 前像文本；二进制时为`None`。
        after: 后像文本；二进制时为`None`。
        missing_newline_markers: 是否写缺少末尾换行的标记。
        hidden: 是否只写前后摘要。

    Yields:
        Diff段的各片正文，依次是段首行、可选的权限行、摘要行或unified diff各片。
    """
    yield f"diff --harnessix a/{mutation.path} b/{mutation.path}\n"
    mode_line = _format_mode_line(mutation)
    if mode_line is not None:
        yield mode_line
    if hidden:
        yield (
            "Content hidden (key or certificate file): "
            f"before={mutation.before.sha256 or 'absent'} "
            f"after={mutation.after.sha256 or 'absent'}\n"
        )
        return
    if before is None or after is None:
        yield (
            f"Binary files differ: before={mutation.before.sha256 or 'absent'} "
            f"after={mutation.after.sha256 or 'absent'}\n"
        )
        return
    yield from _iter_unified_diff_chunks(mutation, before, after, missing_newline_markers)


def _format_mode_line(mutation: WorkspaceMutation) -> str | None:
    """给出Diff段的权限行；前后权限相同且是Git能表示的权限时没有权限行，返回None。

    - 新建文件：`new file mode <八进制>`；删除文件：`deleted file mode <八进制>`。
    - 权限改变：`old mode <八进制>`与`new mode <八进制>`两行。
    - 权限不变但不是Git能表示的权限（0644、0755以外）：`preserved mode <八进制>`。

    Args:
        mutation: 成员。

    Returns:
        权限行（含换行），或不需要时的`None`。
    """
    before_mode, after_mode = mutation.before.mode, mutation.after.mode
    if before_mode != after_mode:
        if before_mode is None:
            return f"new file mode {after_mode:o}\n"
        if after_mode is None:
            return f"deleted file mode {before_mode:o}\n"
        return f"old mode {before_mode:o}\nnew mode {after_mode:o}\n"
    if before_mode is not None and before_mode not in GIT_REPRESENTABLE_MODES:
        # 只有保留权限代际会出现这类权限：审阅时明确告知修改后仍保持原权限。
        return f"preserved mode {before_mode:o}\n"
    return None


def _iter_unified_diff_chunks(
    mutation: WorkspaceMutation, before: str, after: str, missing_newline_markers: bool
) -> Iterator[str]:
    """逐片产出前后文本的unified diff；不存在的一侧文件名写作`/dev/null`。

    `missing_newline_markers`为True时只按LF分行；某一片不以换行符结尾（文件末行没有换行符）时，
    紧接着产出换行与“\\ No newline at end of file”标记行。

    Args:
        mutation: 成员，决定两侧的文件名。
        before: 前像文本（不存在时为空串）。
        after: 后像文本（不存在时为空串）。
        missing_newline_markers: 是否写缺少末尾换行的标记。

    Yields:
        `difflib.unified_diff`产出的各片，以及需要时追加的标记行。
    """
    from_name = "/dev/null" if mutation.before.presence == "absent" else f"a/{mutation.path}"
    to_name = "/dev/null" if mutation.after.presence == "absent" else f"b/{mutation.path}"
    for chunk in difflib.unified_diff(
        _split_lines(before, missing_newline_markers),
        _split_lines(after, missing_newline_markers),
        fromfile=from_name,
        tofile=to_name,
        lineterm="\n",
    ):
        yield chunk
        if missing_newline_markers and not chunk.endswith("\n"):
            yield "\n\\ No newline at end of file\n"
