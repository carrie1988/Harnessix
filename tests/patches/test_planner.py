"""精确编辑算法`apply_exact_edits`：坐标、拒绝、字节上限、期限与可定位的锚点说明。"""

from __future__ import annotations

import pytest

from harnessix.domain.cancellation import TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.patches import planner
from harnessix.patches.contracts import ExactEdit
from harnessix.patches.planner import apply_exact_edits
from harnessix.tools.workspace import ReadOperation


def edits(*pairs: tuple[str, str]) -> tuple[ExactEdit, ...]:
    return tuple(ExactEdit(old_text=old, new_text=new) for old, new in pairs)


@pytest.mark.parametrize(
    "source",
    [
        b"before",
        b"before\n",
        b"before\r\n",
        b"\xef\xbb\xbfbefore\r\n",
        "中文 before\n末尾".encode(),
        b"before\r\nkeep\nlast\r\n",
    ],
)
def test_unedited_bytes_are_preserved(source):
    after = apply_exact_edits(source, edits(("before", "after")), ReadOperation())
    assert after == source.replace(b"before", b"after")


def test_multiple_edits_use_original_coordinates_not_chained_replacement():
    pairs = (("abc", "def"), ("def", "XYZ"))
    first = apply_exact_edits(b"abc def ghi", edits(*pairs), ReadOperation())
    second = apply_exact_edits(b"abc def ghi", edits(*pairs[::-1]), ReadOperation())
    assert first == second == b"def XYZ ghi"


@pytest.mark.parametrize(
    "source,pairs,code",
    [
        ("abcdef", (("missing", "x"),), "patch_context_not_found"),
        ("before before", (("before", "x"),), "patch_ambiguous_context"),
        ("aaa", (("aa", "x"),), "patch_ambiguous_context"),
        ("abcdef", (("abc", "x"), ("cde", "y")), "patch_overlapping_edits"),
        ("ab", (("a", ""), ("b", "ab")), "patch_no_change"),
        ("é", (("e\u0301", "x"),), "patch_context_not_found"),
        # 只差CRLF/LF换行的锚点能匹配（见test_planner_newlines.py）；孤立的\r不算换行。
        ("before\rnext", (("before\nnext", "after\nnext"),), "patch_context_not_found"),
    ],
)
def test_invalid_matches_are_rejected(source, pairs, code):
    with pytest.raises(KernelError) as error:
        apply_exact_edits(source.encode(), edits(*pairs), ReadOperation())
    assert error.value.code == code


@pytest.mark.parametrize(
    "same",
    # 文件里有这段文字、没有这段文字、出现多处、与真实编辑重叠：都不影响结果，也不让其余编辑作废。
    ["keep", "absent", "x", "before k"],
)
def test_edits_that_change_nothing_are_skipped_without_locating_their_anchor(same):
    before = b"before keep x x\n"
    unchanged = ExactEdit(old_text=same, new_text=same)
    real = ExactEdit(old_text="before", new_text="after")
    assert (
        planner.apply_exact_edits(before, (unchanged, real, unchanged), ReadOperation())
        == b"after keep x x\n"
    )
    # 其余编辑的拒绝仍用模型所发edits数组里的下标。
    with pytest.raises(KernelError) as error:
        planner.apply_exact_edits(
            before, (unchanged, ExactEdit(old_text="missing", new_text="y")), ReadOperation()
        )
    assert error.value.code == "patch_context_not_found"
    assert error.value.message.startswith("edits[1]: ")
    # 全部编辑都不改变内容时照旧按无变化拒绝。
    with pytest.raises(KernelError) as unchanged_only:
        planner.apply_exact_edits(before, (unchanged, unchanged), ReadOperation())
    assert unchanged_only.value.code == "patch_no_change"


@pytest.mark.parametrize("new,accepted", [("after!", True), ("much longer", False)])
def test_edited_file_is_byte_bounded(new, accepted):
    pair = edits(("before", new))
    if accepted:
        assert apply_exact_edits(b"before", pair, ReadOperation(), max_bytes=6) == b"after!"
    else:
        with pytest.raises(KernelError) as error:
            apply_exact_edits(b"before", pair, ReadOperation(), max_bytes=6)
        assert error.value.code == "patch_limit_exceeded"


@pytest.mark.parametrize("kind", ["cancel", "timeout"])
def test_stopped_or_expired_operation_is_reported(kind):
    operation = ReadOperation()
    if kind == "cancel":
        operation.stopped.set()
    else:
        operation.deadline = 0
    with pytest.raises(TurnCancelled if kind == "cancel" else KernelError) as error:
        apply_exact_edits(b"before", edits(("before", "after")), operation)
    if kind == "timeout":
        assert error.value.code == "patch_timeout"


@pytest.mark.parametrize(
    "source,old,new,hint",
    [
        (
            "class A:\n    flag = True\n    x = 1\n",
            "class A:\n    x = 1\n",
            "    flag = True\n",
            "new_text is already there at line 2: this edit looks already applied",
        ),
        (
            "class A:\n    y = 2\n",
            "class A:\n    x = 1\n",
            "class A:\n    x = 3\n",
            "its first non-blank line (whitespace aside) is at line 1, but old_text differs "
            "from the file there in more than line endings",
        ),
        (
            "class A:\n    y = 2\n",
            "class B:\n    x = 1\n",
            "class B:\n    x = 3\n",
            "neither was its first non-blank line",
        ),
    ],
)
def test_missing_anchor_reports_where_the_current_text_differs(source, old, new, hint):
    with pytest.raises(KernelError) as error:
        apply_exact_edits(source.encode(), edits((old, new)), ReadOperation())
    assert error.value.code == "patch_context_not_found"
    assert error.value.message.startswith("edits[0]: old_text was not found in the file")
    assert hint in error.value.message
