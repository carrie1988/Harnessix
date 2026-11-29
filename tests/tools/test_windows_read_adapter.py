from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from harnessix.domain.cancellation import TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.tools import runtime as tool_runtime
from harnessix.tools.contracts import (
    MAX_SCAN_BYTES,
    ListFilesInput,
    ReadFileInput,
    ReadFileInputV2,
    ReadFileSnapshotOutput,
    ReadToolError,
)
from harnessix.tools.read_backend import _ReadBackend
from harnessix.tools.runtime import CodingToolRuntime
from harnessix.tools.search import SearchCapture
from harnessix.tools.search_contracts import GlobInput, GrepInput
from harnessix.tools.windows_read import WindowsReadRuntime
from harnessix.tools.workspace import ReadOperation
from harnessix.workspace.contracts import ResourceAccess


@dataclass(frozen=True)
class _Observed:
    kind: Literal["file", "directory", "missing"]
    identity: tuple[object, ...]
    content: bytes | None
    size: int
    entries: tuple[tuple[str, Literal["file", "directory", "symlink", "special"]], ...] | None


class _FakeWindowsRoot:
    def __init__(self, path: Path) -> None:
        self.path: Path = path.resolve(strict=True)
        info = self.path.stat()
        self.root_identity: tuple[object, ...] = (info.st_dev, info.st_ino)
        self.closed = False

    def observe(
        self,
        path: str,
        *,
        access: ResourceAccess,
        include_content: bool,
        max_bytes: int,
        checkpoint: Callable[[], None] | None,
    ) -> _Observed:
        del access
        if checkpoint is not None:
            checkpoint()
        target = self.path if path == "." else self.path / Path(*path.split("/"))
        if not target.exists() and not target.is_symlink():
            return _Observed("missing", (path,), None, 0, None)
        info = target.lstat()
        if stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
            raise KernelError("workspace_path_denied", "denied")
        if stat.S_ISDIR(info.st_mode):
            entries = []
            identities = []
            for child in target.iterdir():
                if checkpoint is not None:
                    checkpoint()
                child_info = child.lstat()
                if stat.S_ISLNK(child_info.st_mode):
                    kind: Literal["file", "directory", "symlink", "special"] = "symlink"
                elif stat.S_ISDIR(child_info.st_mode):
                    kind = "directory"
                elif stat.S_ISREG(child_info.st_mode):
                    kind = "file"
                else:
                    kind = "special"
                entries.append((child.name, kind))
                identities.append(
                    (child.name.casefold(), kind, child_info.st_dev, child_info.st_ino)
                )
            entries.sort(key=lambda item: item[0].casefold())
            identities.sort()
            return _Observed(
                "directory",
                (info.st_dev, info.st_ino, hashlib.sha256(repr(identities).encode()).hexdigest()),
                repr(identities).encode(),
                len(entries),
                tuple(entries),
            )
        if not stat.S_ISREG(info.st_mode):
            raise KernelError("workspace_wrong_file_type", "wrong")
        content = target.read_bytes() if include_content else None
        if content is not None and len(content) > max_bytes:
            raise KernelError("workspace_snapshot_limit", "limit")
        return _Observed(
            "file",
            (info.st_dev, info.st_ino, info.st_nlink, info.st_size),
            content,
            info.st_size,
            None,
        )

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def runtime(tmp_path: Path) -> WindowsReadRuntime:
    return WindowsReadRuntime(
        tmp_path,
        denied_paths=("private",),
        root_factory=cast(Any, _FakeWindowsRoot),
    )


@pytest.mark.parametrize("body", [b"", b"first\r\nsecond\n", "中文\n尾行".encode()])
def test_windows_snapshot_and_page_share_one_complete_content_observation(
    tmp_path: Path, runtime: WindowsReadRuntime, body: bytes
) -> None:
    (tmp_path / "app.py").write_bytes(body)
    args = ReadFileInput(path="app.py", max_lines=1)
    snapshot = runtime.execute(args, ReadOperation())
    assert isinstance(snapshot, ReadFileSnapshotOutput)
    assert snapshot.content_sha256 == hashlib.sha256(body).hexdigest()
    assert snapshot.file_bytes == len(body) and snapshot.digest_status == "complete"
    assert snapshot.revision != snapshot.content_sha256
    legacy = runtime.read_file(args, ReadOperation())
    assert legacy.revision == snapshot.revision and legacy.text == snapshot.text
    assert "content_sha256" not in legacy.model_dump()


def test_windows_snapshot_preserves_native_observation_size_limit(
    tmp_path: Path, runtime: WindowsReadRuntime
) -> None:
    (tmp_path / "app.py").write_bytes(b"x\n" * (MAX_SCAN_BYTES // 2 + 1))
    with pytest.raises(ReadToolError) as failed:
        runtime.read_file_snapshot(ReadFileInput(path="app.py", max_lines=1), ReadOperation())
    assert failed.value.code == "limit_exceeded"


def test_windows_complete_bytes_are_exact_and_fail_closed(
    tmp_path: Path, runtime: WindowsReadRuntime
) -> None:
    body = "中文\r\n尾行".encode()
    (tmp_path / "app.py").write_bytes(body)
    assert runtime.read_complete_bytes("app.py", ReadOperation()) == body
    (tmp_path / "large.bin").write_bytes(b"x" * (MAX_SCAN_BYTES + 1))
    (tmp_path / "private").mkdir()
    (tmp_path / "private/key").write_bytes(b"k")
    for path, code in (
        ("large.bin", "limit_exceeded"),
        (".", "wrong_file_type"),
        ("missing.py", "not_found"),
        ("private/key", "path_denied"),
    ):
        with pytest.raises(ReadToolError) as failed:
            runtime.read_complete_bytes(path, ReadOperation())
        assert failed.value.code == code


async def test_proposal_repair_reads_whole_files_through_the_windows_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """提案修复要读整个文件来补edit的SHA、补replace漏写的mode；Windows后端以前恒返回None，
    修复在Windows上从不生效。Windows的普通文件按0644记（与Windows工作区事务相同），
    即使真实文件带可执行位也不变。"""

    (tmp_path / "app.py").write_bytes(b"old\n")
    (tmp_path / "app.py").chmod(0o755)
    (tmp_path / "package").mkdir()
    backend = _ReadBackend(
        workspace=None,
        windows=WindowsReadRuntime(tmp_path, root_factory=cast(Any, _FakeWindowsRoot)),
        implementation="coding-read/windows-v1",
        git_runtime=None,
    )
    monkeypatch.setattr(tool_runtime, "build_read_backend", lambda *_arguments: backend)
    async with CodingToolRuntime(tmp_path) as tools:
        assert await tools.read_workspace_file("app.py") == b"old\n"
        assert await tools.read_workspace_file("missing.py") is None
        assert await tools.workspace_file_mode("app.py") == 0o644
        assert await tools.workspace_file_mode("missing.py") is None
        assert await tools.workspace_file_mode("package") is None


def test_windows_adapter_honors_explicit_utf8_page_budget(tmp_path, runtime):
    body = ("行🙂e\u0301\r\n" * 800).encode()
    (tmp_path / "page.py").write_bytes(body)
    page = runtime.read_file_snapshot(
        ReadFileInputV2(path="page.py", max_lines=2000, max_utf8_bytes=4096), ReadOperation()
    )
    assert 0 < page.utf8_bytes <= 4096 and page.truncation_reason == "byte_limit"
    assert page.content_sha256 == hashlib.sha256(body).hexdigest()
    tail = runtime.read_file_snapshot(
        ReadFileInputV2(
            path="page.py",
            start_line=page.next_line,
            expected_revision=page.revision,
            max_lines=2000,
        ),
        ReadOperation(),
    )
    assert (page.text + tail.text).encode() == body and not tail.truncated
    assert tail.content_sha256 == page.content_sha256


def test_list_and_read_preserve_public_contract_and_revision(
    tmp_path: Path,
    runtime: WindowsReadRuntime,
) -> None:
    (tmp_path / "b.txt").write_text("第二行\n", encoding="utf-8")
    (tmp_path / "a.txt").write_text("第一行\n尾行", encoding="utf-8")
    (tmp_path / ".env").write_text("secret", encoding="utf-8")
    (tmp_path / "private").mkdir()

    first = runtime.list_files(ListFilesInput(limit=1), ReadOperation())
    assert [item.name for item in first.entries] == ["a.txt"]
    assert first.truncated and first.next_offset == 1
    second = runtime.list_files(
        ListFilesInput(offset=1, expected_revision=first.revision),
        ReadOperation(),
    )
    assert [item.name for item in second.entries] == ["b.txt"]

    page = runtime.read_file(ReadFileInput(path="a.txt", max_lines=1), ReadOperation())
    assert page.text == "第一行\n" and page.next_line == 2
    tail = runtime.read_file(
        ReadFileInput(path="a.txt", start_line=2, expected_revision=page.revision),
        ReadOperation(),
    )
    assert tail.text == "尾行" and not tail.truncated


def test_revision_detects_file_and_directory_change(
    tmp_path: Path,
    runtime: WindowsReadRuntime,
) -> None:
    file = tmp_path / "a.txt"
    file.write_text("old", encoding="utf-8")
    listing = runtime.list_files(ListFilesInput(), ReadOperation())
    page = runtime.read_file(ReadFileInput(path="a.txt"), ReadOperation())

    file.write_text("new", encoding="utf-8")
    with pytest.raises(ReadToolError) as file_changed:
        runtime.read_file(
            ReadFileInput(path="a.txt", start_line=2, expected_revision=page.revision),
            ReadOperation(),
        )
    assert file_changed.value.code == "page_changed"
    (tmp_path / "b.txt").touch()
    with pytest.raises(ReadToolError) as directory_changed:
        runtime.list_files(
            ListFilesInput(offset=1, expected_revision=listing.revision),
            ReadOperation(),
        )
    assert directory_changed.value.code == "page_changed"


def test_glob_grep_and_capture_share_search_budgets(
    tmp_path: Path,
    runtime: WindowsReadRuntime,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("first\nneedle = 1\n", encoding="utf-8")
    (tmp_path / "src/b.txt").write_text("needle\n", encoding="utf-8")
    capture = SearchCapture()

    found = runtime.glob(GlobInput(pattern="**/*.py"), ReadOperation(), capture=capture)
    assert found.paths == ("src/a.py",) and found.scan_complete
    assert b"src/a.py" in capture.body and capture.complete

    result = runtime.grep(
        GrepInput(query="needle", include="**/*.py"),
        ReadOperation(),
        capture=None,
    )
    assert [(item.path, item.line) for item in result.matches] == [("src/a.py", 2)]
    assert result.matches[0].revision
    assert result.stats.files_read == 1 and result.scan_complete


@pytest.mark.parametrize(
    "path",
    [".env", "private/file", "../outside", "a\\b", "ENV~1", "SSH~1/config", "src/GIT~1/config"],
)
def test_denied_paths_fail_before_content_is_returned(
    runtime: WindowsReadRuntime,
    path: str,
) -> None:
    with pytest.raises(ReadToolError) as denied:
        runtime.read_file(ReadFileInput(path=path), ReadOperation())
    assert denied.value.code == "path_denied"


def test_names_with_a_tilde_but_no_short_name_shape_stay_readable(
    tmp_path: Path,
    runtime: WindowsReadRuntime,
) -> None:
    """ADR 0170只拒绝“~数字”形状（8.3短名称）；编辑器备份等普通含~名称照常可读。"""
    (tmp_path / "notes~").write_text("backup\n", encoding="utf-8")
    (tmp_path / "a~b.txt").write_text("tilde\n", encoding="utf-8")

    assert "backup" in runtime.read_file(ReadFileInput(path="notes~"), ReadOperation()).text
    assert "tilde" in runtime.read_file(ReadFileInput(path="a~b.txt"), ReadOperation()).text


def test_links_binary_limits_and_cancellation_fail_closed(
    tmp_path: Path,
    runtime: WindowsReadRuntime,
) -> None:
    outside = tmp_path.parent / "outside-canary"
    outside.write_text("secret", encoding="utf-8")
    (tmp_path / "link").symlink_to(outside)
    (tmp_path / "binary").write_bytes(b"a\0b")
    try:
        with pytest.raises(ReadToolError) as linked:
            runtime.read_file(ReadFileInput(path="link"), ReadOperation())
        assert linked.value.code == "path_denied"
        with pytest.raises(ReadToolError) as binary:
            runtime.read_file(ReadFileInput(path="binary"), ReadOperation())
        assert binary.value.code == "binary_file"
        with pytest.raises(ReadToolError) as timed_out:
            runtime.list_files(ListFilesInput(), ReadOperation(timeout_seconds=1e-9))
        assert timed_out.value.code == "timeout"
        operation = ReadOperation()
        operation.stopped.set()
        with pytest.raises(TurnCancelled):
            runtime.list_files(ListFilesInput(), operation)
    finally:
        outside.unlink(missing_ok=True)


def test_close_releases_native_root(runtime: WindowsReadRuntime) -> None:
    root = runtime._root
    runtime.close()
    assert root.closed  # type: ignore[attr-defined]


def _count_file_observations(runtime: WindowsReadRuntime) -> dict[str, list[bool]]:
    root = cast(_FakeWindowsRoot, runtime._port.root_handle)
    original = root.observe
    calls: dict[str, list[bool]] = {}

    def counted(path: str, **kwargs: Any) -> _Observed:
        observed = original(path, **kwargs)
        if observed.kind == "file":
            calls.setdefault(path, []).append(kwargs["include_content"])
        return observed

    root.observe = counted  # type: ignore[method-assign]
    return calls


def test_grep_opens_each_file_once_to_list_and_once_to_read(
    tmp_path: Path, runtime: WindowsReadRuntime
) -> None:
    """Beta Issue #21：此前读内容之前还为核对元数据多打开一次，Windows上每个文件三次。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("needle = 1\n", encoding="utf-8")
    (tmp_path / "src/b.py").write_text("other\n", encoding="utf-8")
    calls = _count_file_observations(runtime)

    result = runtime.grep(GrepInput(query="needle"), ReadOperation(), capture=None)

    assert [(item.path, item.line) for item in result.matches] == [("src/a.py", 1)]
    assert calls == {"src/a.py": [False, True], "src/b.py": [False, True]}


def test_a_file_that_grows_past_the_limit_after_listing_is_a_change(
    tmp_path: Path, runtime: WindowsReadRuntime
) -> None:
    target = tmp_path / "a.py"
    target.write_text("needle\n", encoding="utf-8")
    root = cast(_FakeWindowsRoot, runtime._port.root_handle)
    original = root.observe

    def grow_after_listing(path: str, **kwargs: Any) -> _Observed:
        observed = original(path, **kwargs)
        if path == "a.py" and not kwargs["include_content"]:
            target.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
        return observed

    root.observe = grow_after_listing  # type: ignore[method-assign]
    with pytest.raises(ReadToolError, match="workspace_changed"):
        runtime.grep(GrepInput(query="needle"), ReadOperation(), capture=None)


def test_search_does_not_open_files_its_pattern_excludes(
    tmp_path: Path, runtime: WindowsReadRuntime
) -> None:
    """Beta Issue #24：真实Dify检出16,108个文件只有2,866个.ts，此前每个文件都要打开一次。"""
    (tmp_path / "web").mkdir()
    (tmp_path / "web/a.ts").write_text("needle\n", encoding="utf-8")
    (tmp_path / "web/b.tsx").write_text("needle\n", encoding="utf-8")
    (tmp_path / "api.py").write_text("needle\n", encoding="utf-8")
    calls = _count_file_observations(runtime)

    found = runtime.grep(
        GrepInput(query="needle", include="**/*.ts"), ReadOperation(), capture=None
    )
    assert [item.path for item in found.matches] == ["web/a.ts"]
    assert calls == {"web/a.ts": [False, True]}
    assert found.stats.entries_scanned == 4  # 不打开的文件仍计入扫描条目

    calls.clear()
    listed = runtime.glob(GlobInput(pattern="**/*.py"), ReadOperation(), capture=None)
    assert listed.paths == ("api.py",)
    assert set(calls) == {"api.py"}


def test_a_hard_linked_file_is_skipped_like_on_posix(
    tmp_path: Path, runtime: WindowsReadRuntime
) -> None:
    """此前Windows上一个符合include、有两个硬链接的文件会让整次搜索以workspace_changed结束。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.ts").write_text("needle\n", encoding="utf-8")
    (tmp_path / "linked.ts").write_text("needle\n", encoding="utf-8")
    os.link(tmp_path / "linked.ts", tmp_path / "src/b.ts")

    found = runtime.grep(GrepInput(query="needle"), ReadOperation(), capture=None)

    assert [item.path for item in found.matches] == ["src/a.ts"]
    assert found.stats.ignored_entries == 2  # linked.ts与src/b.ts
