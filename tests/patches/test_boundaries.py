"""精确编辑合同`ExactEdit`的文本规则与字节上限。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from harnessix.patches.contracts import ExactEdit


@pytest.mark.parametrize(
    "old,new",
    [("", "a"), ("a", "\x00"), ("\x7f", "b"), ("a", "\ud800"), ("中" * 44000, "x")],
)
def test_exact_edit_is_strict_and_byte_bounded(old, new):
    with pytest.raises(ValidationError):
        ExactEdit(old_text=old, new_text=new)


def test_an_edit_that_changes_nothing_is_a_valid_exact_edit():
    """Workspace Patch跳过这类编辑并在结果里点名（ADR 0179），合同本身照常接受。"""
    assert ExactEdit(old_text="a", new_text="a").old_text == "a"
