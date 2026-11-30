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
        super().__init__("完整Diff超过声明容量")


@dataclass(frozen=True, slots=True)
class WorkspaceDiffContent:
    """仅保存完整审阅内容；调用者仍须绑定自己的来源、版本和新批准。"""

    entries: tuple[WorkspaceDiffEntry, ...] = field(repr=False)
    text: str = field(repr=False)
    utf8_bytes: int
    sha256: str


@dataclass(slots=True)
class _Output:
    """逐片完整UTF-8记账；None仅用于旧门面保留原Document最终校验。"""

    limit: int | None
    stream: StringIO = field(default_factory=StringIO, repr=False)
    size: int = 0

    def append(self, chunk: str) -> None:
        """追加一段正文并累计其UTF-8字节数；超过上限时抛出`DiffContentLimitError`。"""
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

    if (
        (
            max_utf8_bytes is not None
            and (
                type(max_utf8_bytes) is not int or not 1 <= max_utf8_bytes <= MAX_DIFF_CONTENT_BYTES
            )
        )
        or type(missing_newline_markers) is not bool
        or type(hide_key_files) is not bool
        or not callable(read_blob)
        or not callable(checkpoint)
    ):
        raise ValueError("完整Diff参数无效")
    checkpoint()
    rename_pairs = _rename_pairs(mutations, checkpoint)
    renamed_paths = {item.path for pair in rename_pairs for item in pair}
    entries: list[WorkspaceDiffEntry] = []
    output = _Output(max_utf8_bytes)
    for directory in new_directories:
        output.append(f"new directory {directory}\n")
    for deleted, added in rename_pairs:
        checkpoint()
        body = _blob(read_blob, deleted.before.sha256)
        checkpoint()
        binary = _text(body) is None
        entries.append(
            _entry_type(added)(
                kind="renamed",
                path=added.path,
                original_path=deleted.path,
                before=deleted.before,
                after=added.after,
                binary=binary,
            )
        )
        output.append(
            f"diff --harnessix a/{deleted.path} b/{added.path}\n"
            f"similarity index 100%\nrename from {deleted.path}\nrename to {added.path}\n"
        )
    for mutation in mutations:
        checkpoint()
        if mutation.path in renamed_paths:
            continue
        entries.append(
            _append_change(
                mutation,
                read_blob,
                output,
                checkpoint,
                missing_newline_markers,
                hide_key_files and is_key_or_certificate_file(mutation.path),
            )
        )
    entries.sort(key=lambda item: (item.original_path or item.path, item.path))
    checkpoint()
    text = output.stream.getvalue()
    body = text.encode("utf-8", errors="strict")
    digest = hashlib.sha256(body).hexdigest()
    checkpoint()
    return WorkspaceDiffContent(tuple(entries), text, len(body), digest)


def _rename_pairs(
    mutations: tuple[WorkspaceMutation, ...], checkpoint: Callable[[], None]
) -> list[tuple[WorkspaceMutation, WorkspaceMutation]]:
    """保留原唯一候选与已用目标规则，不把相同内容猜测为新的业务授权。"""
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


def _append_change(
    mutation: WorkspaceMutation,
    read_blob: Callable[[str], bytes],
    output: _Output,
    checkpoint: Callable[[], None],
    markers: bool,
    hidden: bool,
) -> WorkspaceDiffEntry:
    """完整读取单项前后版本，逐片写入同一预算，再返回结构化条目；hidden时正文只以摘要表示。"""
    before = _blob(read_blob, mutation.before.sha256)
    checkpoint()
    after = _blob(read_blob, mutation.after.sha256)
    checkpoint()
    before_text, after_text = _text(before), _text(after)
    binary = before_text is None or after_text is None
    kind: DiffKind = (
        "added"
        if mutation.before.presence == "absent"
        else "deleted"
        if mutation.after.presence == "absent"
        else "modified"
    )
    entry = _entry_type(mutation)(
        kind=kind,
        path=mutation.path,
        before=mutation.before,
        after=mutation.after,
        binary=binary,
    )
    for chunk in _section(mutation, before_text, after_text, markers, hidden=hidden):
        checkpoint()
        output.append(chunk)
    return entry


def _entry_type(mutation: WorkspaceMutation) -> type[WorkspaceDiffEntry]:
    """条目与Mutation同代际：保留权限代际的文件版本不能写进原Diff条目合同。"""
    return WorkspaceDiffEntryV2 if type(mutation) is WorkspaceMutationV2 else WorkspaceDiffEntry


def _blob(reader: Callable[[str], bytes], digest: str | None) -> bytes:
    return b"" if digest is None else reader(digest)


def _text(body: bytes) -> str | None:
    """把正文解码为文本；含NUL字节或不是合法UTF-8时按二进制处理，返回None。"""
    if b"\0" in body:
        return None
    try:
        return body.decode("utf-8", errors="strict")
    except UnicodeError:
        return None


def _lines(text: str, lf_only: bool) -> list[str]:
    """把文本分行并保留行尾。

    lf_only为False时用`str.splitlines`（CR与Unicode行分隔符也算行尾）；为True时只以LF分行，
    不把CR或Unicode分隔符当成行尾。
    """
    if not lf_only:
        return text.splitlines(keepends=True)
    with StringIO(text, newline="\n") as reader:
        return reader.readlines()


def _section(
    mutation: WorkspaceMutation,
    before: str | None,
    after: str | None,
    missing_newline_markers: bool,
    *,
    hidden: bool = False,
) -> Iterator[str]:
    """逐片产出一个文件的Diff段：段首行、权限变化行，然后是正文差异或一行摘要。

    隐藏正文的文件与二进制文件只写前后摘要，不写差异。
    """
    yield f"diff --harnessix a/{mutation.path} b/{mutation.path}\n"
    if mutation.before.mode != mutation.after.mode:
        if mutation.before.mode is None:
            yield f"new file mode {mutation.after.mode:o}\n"
        elif mutation.after.mode is None:
            yield f"deleted file mode {mutation.before.mode:o}\n"
        else:
            yield f"old mode {mutation.before.mode:o}\nnew mode {mutation.after.mode:o}\n"
    elif mutation.before.mode is not None and mutation.before.mode not in GIT_REPRESENTABLE_MODES:
        # 只有保留权限代际会出现这类权限：审阅时明确告知修改后仍保持原权限。
        yield f"preserved mode {mutation.before.mode:o}\n"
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
    from_name = "/dev/null" if mutation.before.presence == "absent" else f"a/{mutation.path}"
    to_name = "/dev/null" if mutation.after.presence == "absent" else f"b/{mutation.path}"
    for chunk in difflib.unified_diff(
        _lines(before, missing_newline_markers),
        _lines(after, missing_newline_markers),
        fromfile=from_name,
        tofile=to_name,
        lineterm="\n",
    ):
        yield chunk
        if missing_newline_markers and not chunk.endswith("\n"):
            yield "\n\\ No newline at end of file\n"
