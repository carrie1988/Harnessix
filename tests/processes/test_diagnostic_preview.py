"""诊断预览只优化模型往返，不改变原始流、退出结论或归档文档。

公开输出是`trusted-process-output/v4`：去除终端转义序列后每流最多8 KiB尾部。0.10.0b1之前写过的v1～v3
公开输出不再生成或重建（ADR 0200）。
"""

from __future__ import annotations

import copy
import json
import re

import pytest
from pydantic import ValidationError

from harnessix.processes.public_output import (
    MAX_PROCESS_TAIL_PREVIEW_STREAM_BYTES,
    PublicProcessOutputSummaryV4,
)
from harnessix.processes.trusted_output import (
    build_trusted_process_output,
    parse_trusted_process_output,
    trusted_process_public_output,
)
from tests.processes.test_trusted_output import lease, observation

TAIL = MAX_PROCESS_TAIL_PREVIEW_STREAM_BYTES


def document(stdout: bytes, stderr: bytes = b""):
    return build_trusted_process_output("unit-tests", lease(stdout, stderr), stdout, stderr)


@pytest.mark.parametrize("returncode", [0, 1, -15])
def test_preview_preserves_original_binary_document_and_exit_facts(returncode):
    stdout, stderr = "检查失败：保留回归测试\n".encode(), b"AssertionError\n"
    original = build_trusted_process_output(
        "unit-tests", lease(stdout, stderr, returncode=returncode), stdout, stderr
    )
    body = original.to_jsonl()
    public = trusted_process_public_output(original)

    assert public["version"] == "trusted-process-output/v4"
    assert PublicProcessOutputSummaryV4.model_validate(public).returncode == returncode
    for name, data in [("stdout", stdout), ("stderr", stderr)]:
        assert public["diagnostic_preview"][name] == {
            "text": data.decode(),
            "offset": 0,
            "size_bytes": len(data),
            "removed_escape_bytes": 0,
            "truncated": False,
        }
    assert original.to_jsonl() == body
    assert parse_trusted_process_output(body) == original
    assert original.summary.version == "trusted-process-output/v1"


def test_empty_and_whitespace_streams_remain_truthful_text():
    public = trusted_process_public_output(document(b"", b"\t\r\n"))
    assert public["diagnostic_preview"]["stdout"] == {
        "text": "",
        "offset": 0,
        "size_bytes": 0,
        "removed_escape_bytes": 0,
        "truncated": False,
    }
    assert public["diagnostic_preview"]["stderr"]["text"] == "\t\r\n"
    PublicProcessOutputSummaryV4.model_validate(public)


def test_public_output_never_carries_a_verdict_or_extra_fields():
    public = trusted_process_public_output(document(b"ok\n"))
    PublicProcessOutputSummaryV4.model_validate(public)
    with pytest.raises(ValidationError):
        PublicProcessOutputSummaryV4.model_validate({**public, "passed": True})
    for version in ("trusted-process-output/v1", "trusted-process-output/v2"):
        with pytest.raises(ValidationError):
            PublicProcessOutputSummaryV4.model_validate({**public, "version": version})


def test_v4_keeps_the_end_of_a_long_stream_where_the_traceback_is() -> None:
    """pytest失败摘要与Traceback末行常在输出末尾；v4给每流最后8 KiB。"""
    head = b"".join(f"collected line {i}\n".encode() for i in range(2000))
    traceback = b"Traceback (most recent call last):\n  ...\nAssertionError: expected 2\n"
    summary = b"FAILED tests/test_x.py::test_y - AssertionError\n1 failed, 99 passed\n"
    stdout = head + traceback + summary
    checked = v4_preview(stdout, b"E   assert 1 == 2\n")
    preview = checked.diagnostic_preview.stdout
    assert preview.size_bytes == TAIL and preview.truncated
    assert preview.offset == len(stdout) - TAIL
    assert preview.text is not None and stdout.endswith(preview.text.encode())
    assert preview.text.endswith(traceback.decode() + summary.decode())
    assert stdout[preview.offset :] == preview.text.encode()
    stderr = checked.diagnostic_preview.stderr
    assert (stderr.text, stderr.offset, stderr.size_bytes, stderr.truncated) == (
        "E   assert 1 == 2\n",
        0,
        18,
        False,
    )
    assert checked.complete


@pytest.mark.parametrize("size", [0, 1, TAIL - 1, TAIL])
def test_v4_short_streams_are_shown_whole_from_offset_zero(size: int) -> None:
    preview = v4_preview(b"a" * size).diagnostic_preview.stdout
    assert (preview.text, preview.offset, preview.size_bytes, preview.truncated) == (
        "a" * size,
        0,
        size,
        False,
    )


@pytest.mark.parametrize("prefix", [0, 1, 2])
def test_v4_tail_starts_on_a_complete_utf8_character(prefix: int) -> None:
    stdout = "中".encode() * TAIL + b"x" * prefix
    preview = v4_preview(stdout).diagnostic_preview.stdout
    assert preview.text is not None and "\ufffd" not in preview.text
    assert TAIL - 2 <= preview.size_bytes <= TAIL
    assert stdout[preview.offset :] == preview.text.encode()
    assert preview.truncated


def test_tail_truncation_uses_observed_bytes_and_offset_stays_inside_persisted() -> None:
    persisted = b"known prefix\n"
    terminal = lease(persisted, b"").model_copy(
        update={"stdout": observation(persisted, observed=persisted + b"lost\n", eof=False)}
    )
    original = build_trusted_process_output("unit-tests", terminal, persisted, b"")
    checked = PublicProcessOutputSummaryV4.model_validate(trusted_process_public_output(original))
    assert not checked.complete
    preview = checked.diagnostic_preview.stdout
    assert (preview.text, preview.offset, preview.truncated) == (persisted.decode(), 0, True)


def test_tail_worst_case_result_stays_inside_the_model_view_budget() -> None:
    """两流满8 KiB且全为需JSON转义的字符时，仍远低于默认64 KiB单结果视图上限。"""
    original = document(b'"' * (3 * TAIL), b"\\" * (3 * TAIL))
    public = trusted_process_public_output(original)
    PublicProcessOutputSummaryV4.model_validate(public)
    encoded = json.dumps(public, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert 4 * TAIL < len(encoded.encode()) < 4 * TAIL + 2048 < 64 * 1024


@pytest.mark.parametrize(
    "case",
    [
        "missing-offset",
        "offset-beyond-persisted",
        "oversize",
        "size",
        "null-with-offset",
        "control",
    ],
)
def test_v4_tail_contract_rejects_forged_offsets_sizes_and_text(case: str) -> None:
    public = copy.deepcopy(trusted_process_public_output(document(b"ok\n")))
    preview = public["diagnostic_preview"]["stdout"]
    if case == "missing-offset":
        del preview["offset"]
    elif case == "offset-beyond-persisted":
        preview["offset"] = 1
    elif case == "oversize":
        preview.update(text="x" * (TAIL + 1), size_bytes=TAIL + 1)
    elif case == "size":
        preview["size_bytes"] = 4
    elif case == "null-with-offset":
        preview.update(text=None, size_bytes=0, offset=1, truncated=True)
    else:
        preview.update(text="\x00\n\r", size_bytes=3)
    with pytest.raises(ValidationError):
        PublicProcessOutputSummaryV4.model_validate(public)


def v4_preview(stdout: bytes, stderr: bytes = b"") -> PublicProcessOutputSummaryV4:
    public = trusted_process_public_output(document(stdout, stderr))
    assert public["version"] == "trusted-process-output/v4"
    return PublicProcessOutputSummaryV4.model_validate(public)


def without_sgr(data: bytes) -> bytes:
    """测试用的独立对照：只去除下列用例使用的SGR颜色序列。"""
    return re.sub(rb"\x1b\[[0-9;]*m", b"", data)


# pytest等工具开启颜色时的真实形态：SGR颜色、OSC窗口标题（BEL结束）、OSC 8超链接（ST结束）、
# ESC 7/8保存与恢复光标、CSI清行，以及tput sgr0输出的ESC ( B。
COLORED = (
    b"\x1b[1m===== test session starts =====\x1b[0m\n"
    b"\x1b]0;pytest\x07"
    b"\x1b[31mFAILED\x1b[0m \x1b]8;;file:///t.py\x1b\\t.py\x1b]8;;\x1b\\::test - AssertionError\n"
    b"\x1b7\x1b[2K\x1b8"
    b"\x1b(B\x1b[m1 failed in 0.1s\n"
)
PLAIN = b"===== test session starts =====\nFAILED t.py::test - AssertionError\n1 failed in 0.1s\n"


def test_v4_removes_terminal_escape_sequences_from_colored_output() -> None:
    """遇到ESC即整流为null时模型只能另读Artifact；v4去除完整转义序列后给出正文。"""
    checked = v4_preview(COLORED, b"\x1b[33mwarning\x1b[0m\n")
    stdout = checked.diagnostic_preview.stdout
    assert (stdout.text, stdout.offset, stdout.size_bytes, stdout.truncated) == (
        PLAIN.decode(),
        0,
        len(PLAIN),
        False,
    )
    assert stdout.removed_escape_bytes == len(COLORED) - len(PLAIN)
    stderr = checked.diagnostic_preview.stderr
    assert (stderr.text, stderr.removed_escape_bytes, stderr.truncated) == ("warning\n", 9, False)
    assert checked.complete


def test_v4_tail_budget_is_spent_on_visible_text_and_maps_back_to_the_raw_stream() -> None:
    passed = b"".join(b"\x1b[32mPASSED\x1b[0m tests/test_%d.py\n" % i for i in range(2000))
    failed = b"\x1b[31m\x1b[1mFAILED\x1b[0m tests/test_x.py::test_y - AssertionError\n"
    raw = passed + failed
    preview = v4_preview(raw).diagnostic_preview.stdout
    assert preview.text is not None and preview.truncated
    assert preview.size_bytes == TAIL and preview.removed_escape_bytes > 0
    assert preview.text.endswith("FAILED tests/test_x.py::test_y - AssertionError\n")
    # 预览覆盖原流[offset, 末尾)：去除颜色序列后逐字节等于正文，起点紧接上一个正文字节。
    assert preview.offset + preview.size_bytes + preview.removed_escape_bytes == len(raw)
    assert without_sgr(raw[preview.offset :]) == preview.text.encode()
    shown_before = without_sgr(raw[: preview.offset])
    assert raw[preview.offset - 1] == shown_before[-1]
    assert len(shown_before) + preview.size_bytes == len(without_sgr(raw))


def test_v4_complete_colored_stream_longer_than_the_budget_is_not_truncated() -> None:
    raw = b"\x1b[31m" + b"x" * TAIL + b"\x1b[0m"
    preview = v4_preview(raw).diagnostic_preview.stdout
    assert (preview.text, preview.offset, preview.size_bytes) == ("x" * TAIL, 0, TAIL)
    assert (preview.removed_escape_bytes, preview.truncated) == (9, False)


def test_v4_stream_of_only_escape_sequences_is_complete_and_empty() -> None:
    preview = v4_preview(b"\x1b[0m\x1b(B").diagnostic_preview.stdout
    assert (preview.text, preview.offset, preview.size_bytes) == ("", 0, 0)
    assert (preview.removed_escape_bytes, preview.truncated) == (7, False)


@pytest.mark.parametrize(
    "unsafe",
    [
        b"\xff",
        b"\x00",
        b"\x07",
        b"\x08",
        b"\x7f",
        "\u202e".encode(),
        "\u009b31m".encode(),  # 8位C1形式的CSI不是可显示字符
        b"\x1b",  # 孤立ESC
        b"\x1b[31",  # 未结束的CSI
        b"\x1b]0;title",  # 未结束的OSC
        b"\x1b]0;a\x00b\x07",  # OSC正文含控制字符
        b"\xe4\x1b[0m\xb8\xad",  # 转义序列切开的多字节字符不会被拼回
    ],
)
@pytest.mark.parametrize("where", ["before-tail", "inside-tail"])
def test_v4_other_control_characters_still_make_the_stream_unavailable(unsafe, where) -> None:
    colored = b"\x1b[31mred\x1b[0m\n"
    if where == "before-tail":
        data = colored + unsafe + b"\n" + b"a" * (TAIL + 1)
    else:
        data = colored + b"a" * 10 + unsafe
    preview = v4_preview(data).diagnostic_preview.stdout
    assert (preview.text, preview.offset, preview.size_bytes) == (None, 0, 0)
    assert (preview.removed_escape_bytes, preview.truncated) == (0, True)


@pytest.mark.parametrize(
    "case",
    [
        "missing-removed",
        "negative-removed",
        "removed-beyond-persisted",
        "removed-understated",
        "truncated",
        "null-with-removed",
        "escape-in-text",
        "extra",
        "v3-version",
    ],
)
def test_v4_contract_rejects_forged_or_unbounded_previews(case: str) -> None:
    original = document(b"\x1b[31mok\x1b[0m\n")
    public = copy.deepcopy(trusted_process_public_output(original))
    preview = public["diagnostic_preview"]["stdout"]
    assert preview == {
        "text": "ok\n",
        "offset": 0,
        "size_bytes": 3,
        "removed_escape_bytes": 9,
        "truncated": False,
    }
    PublicProcessOutputSummaryV4.model_validate(public)
    if case == "missing-removed":
        del preview["removed_escape_bytes"]
    elif case == "negative-removed":
        preview["removed_escape_bytes"] = -1
    elif case == "removed-beyond-persisted":
        preview["removed_escape_bytes"] = 10
    elif case == "removed-understated":
        preview["removed_escape_bytes"] = 8
    elif case == "truncated":
        preview["truncated"] = True
    elif case == "null-with-removed":
        preview.update(text=None, size_bytes=0, truncated=True)
    elif case == "escape-in-text":
        preview.update(text="\x1b[31mok\x1b[0m\n", size_bytes=12, removed_escape_bytes=0)
    elif case == "extra":
        preview["path"] = "private"
    else:
        public["version"] = "trusted-process-output/v3"
    with pytest.raises(ValidationError):
        PublicProcessOutputSummaryV4.model_validate(public)
