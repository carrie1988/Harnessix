import pytest

from harnessix.models._history import tool_alias


def assert_no_private_fields(value):
    """核对JSON字段，而非封禁合法工具名或应用文本中的同名词。"""
    if isinstance(value, dict):
        assert not {"patch_batch", "approval_fingerprint", "workspace_id", "batch_id"}.intersection(
            value
        )
        for member in value.values():
            assert_no_private_fields(member)
    elif isinstance(value, list):
        for member in value:
            assert_no_private_fields(member)


@pytest.mark.parametrize(
    "field", ["patch_batch", "approval_fingerprint", "workspace_id", "batch_id"]
)
@pytest.mark.parametrize("nested", [False, True])
def test_private_field_guard_rejects_each_top_level_and_nested_field(field, nested):
    leaked = {field: "fixture-private-value"}
    if nested:
        leaked = {"output": [{"nested": leaked}]}
    with pytest.raises(AssertionError):
        assert_no_private_fields(leaked)


def test_private_field_guard_allows_legitimate_alias_and_application_text():
    assert_no_private_fields(
        {"name": tool_alias("apply_patch_batch"), "text": "项目字段workspace_id"}
    )
