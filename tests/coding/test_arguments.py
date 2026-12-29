"""修复部分模型写错的工具参数：只修复含义明确的错误，其余交给模型重写。"""

import pytest

from harnessix.coding.arguments import repaired_object, unquoted_containers


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"content": "一\n二\t三"}', {"content": "一\n二\t三"}),
        (r'{"pattern": "\d+\.py"}', {"pattern": r"\d+\.py"}),
        (r'{"pattern": "\\d+\n"}', {"pattern": "\\d+\n"}),
        ('{"path": "a.py"}', {"path": "a.py"}),
    ],
    ids=["control-characters", "stray-backslash", "valid-escapes", "valid"],
)
def test_clear_mistakes_are_repaired(text: str, expected: dict[str, object]) -> None:
    assert repaired_object(text) == expected


@pytest.mark.parametrize("text", ['{"path": "a"', '["a"]', "", '{"a": 1} {"b": 2}', "{'a': 1}"])
def test_other_mistakes_are_not_guessed(text: str) -> None:
    assert repaired_object(text) is None


_SCHEMA = {
    "properties": {
        "todos": {"type": "array", "items": {"$ref": "#/$defs/Todo"}},
        "options": {"type": "object", "properties": {"names": {"type": "array"}}},
        "content": {"type": "string"},
    },
    "$defs": {"Todo": {"type": "object", "properties": {"tags": {"type": "array"}}}},
}


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({"todos": '[{"tags": ["a"]}]'}, {"todos": [{"tags": ["a"]}]}),
        ({"todos": ['{"tags": "[1]"}']}, {"todos": [{"tags": [1]}]}),
        ({"options": '{"names": "[2]"}'}, {"options": {"names": [2]}}),
        ({"content": '["一段文字"]'}, {"content": '["一段文字"]'}),
        ({"todos": "不是数组"}, {"todos": "不是数组"}),
        ({"todos": '{"a": 1}'}, {"todos": '{"a": 1}'}),
        ({"extra": "[1]"}, {"extra": "[1]"}),
    ],
    ids=["array", "nested", "object", "string", "not-json", "other-type", "unknown"],
)
def test_only_declared_containers_are_decoded(
    given: dict[str, object], expected: dict[str, object]
) -> None:
    assert unquoted_containers(given, _SCHEMA) == expected
