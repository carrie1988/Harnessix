from __future__ import annotations

import urllib.request

import pytest

from harnessix.domain.errors import KernelError
from harnessix.mcp import schema as schema_module
from harnessix.mcp.schema import (
    MAX_MCP_OUTPUT_BYTES,
    bounded_mcp_output,
    validate_mcp_arguments,
    validate_mcp_input_schema,
    validate_mcp_structured_output,
)


def schema() -> dict[str, object]:
    return {
        "type": "object",
        "properties": {
            "query": {"type": "string", "maxLength": 128},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        },
        "required": ["query"],
        "additionalProperties": False,
    }


def test_schema_and_arguments_use_bounded_json_schema_2020_12() -> None:
    checked = validate_mcp_input_schema(schema())
    parsed = validate_mcp_arguments(checked, {"query": "Harnessix", "limit": 3})

    assert parsed.root == {"query": "Harnessix", "limit": 3}

    with pytest.raises(KernelError, match="捕获Schema") as missing:
        validate_mcp_arguments(checked, {"limit": 3})
    assert missing.value.code == "tool_invalid_arguments"

    with pytest.raises(KernelError, match="捕获Schema"):
        validate_mcp_arguments(checked, {"query": "x", "unexpected": True})


def test_unresolvable_local_reference_is_reported_as_invalid_arguments() -> None:
    unresolved = {
        "type": "object",
        "properties": {"value": {"$ref": "#/$defs/missing"}},
    }

    with pytest.raises(KernelError) as caught:
        validate_mcp_arguments(unresolved, {"value": "x"})
    assert caught.value.code == "tool_invalid_arguments"


@pytest.mark.parametrize(
    "invalid",
    [
        {"type": "array"},
        {"$schema": "https://json-schema.org/draft/2019-09/schema", "type": "object"},
        {"type": "object", "properties": {"x": {"$ref": "https://evil.invalid/schema"}}},
        {"type": "object", "properties": {"x": {"$dynamicRef": "https://evil.invalid/schema"}}},
        {"type": "object", "properties": {"x": {"$dynamicRef": "schema.json#/x"}}},
        {"type": "object", "properties": {"x": {"type": "string", "pattern": "(a+)+$"}}},
    ],
)
def test_unbounded_or_external_schema_features_fail_closed(
    invalid: dict[str, object],
) -> None:
    with pytest.raises(KernelError) as caught:
        validate_mcp_input_schema(invalid)
    assert caught.value.code == "mcp_tool_schema_invalid"


def test_schema_and_output_bound_depth_and_bytes() -> None:
    nested: dict[str, object] = {"type": "object"}
    cursor = nested
    for index in range(40):
        child: dict[str, object] = {"type": "object"}
        cursor["properties"] = {f"x{index}": child}
        cursor = child

    with pytest.raises(KernelError, match="复杂度"):
        validate_mcp_input_schema(nested)

    with pytest.raises(KernelError) as oversized:
        bounded_mcp_output("x" * (MAX_MCP_OUTPUT_BYTES + 1))
    assert oversized.value.code == "mcp_result_too_large"


def test_property_named_like_a_rejected_keyword_is_a_name_not_a_keyword() -> None:
    # 官方 filesystem Server 的 search_files：有一个参数就叫 pattern（通配符，不是正则关键字）。
    search_files = {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {
            "path": {"type": "string"},
            "pattern": {"type": "string", "description": "Glob matched against each entry"},
            "excludePatterns": {"type": "array", "items": {"type": "string"}, "default": []},
        },
        "required": ["path", "pattern"],
    }

    checked = validate_mcp_input_schema(search_files)
    parsed = validate_mcp_arguments(checked, {"path": "/tmp", "pattern": "**/*.ts"})

    assert parsed.root == {"path": "/tmp", "pattern": "**/*.ts"}
    with pytest.raises(KernelError, match="捕获Schema"):
        validate_mcp_arguments(checked, {"path": "/tmp", "pattern": 7})


def test_names_in_every_name_table_may_equal_rejected_keywords() -> None:
    named = {
        "type": "object",
        "properties": {
            "$id": {"type": "string"},
            "patternProperties": {"type": "boolean"},
            "$ref": {"type": "string"},
            "nested": {"type": "object", "properties": {"pattern": {"type": "string"}}},
        },
        "$defs": {"pattern": {"type": "integer"}},
        "definitions": {"$id": {"type": "integer"}},
        "dependentSchemas": {"pattern": {"required": ["$id"]}},
    }

    checked = validate_mcp_input_schema(named)

    arguments = {"$id": "a", "$ref": "b", "nested": {"pattern": "c"}, "pattern": 1}
    assert validate_mcp_arguments(checked, arguments).root == arguments


@pytest.mark.parametrize(
    "invalid",
    [
        # 参数名叫 properties：它的值是一份 Schema，里面的 pattern 是关键字。
        {"type": "object", "properties": {"properties": {"pattern": "(a+)+$"}}},
        {"type": "object", "properties": {"pattern": {"type": "string", "pattern": "(a+)+$"}}},
        {"type": "object", "$defs": {"pattern": {"patternProperties": {"(a+)+$": {}}}}},
        {"type": "object", "definitions": {"x": {"$id": "https://evil.invalid/base"}}},
        {
            "type": "object",
            "dependentSchemas": {"pattern": {"properties": {"y": {"pattern": "(a+)+$"}}}},
        },
        {"type": "object", "properties": {"$ref": {"$ref": "https://evil.invalid/schema"}}},
        # Schema 之外的位置（默认值、未知关键字）不认作名字表，仍按关键字检查。
        {"type": "object", "properties": {"x": {"default": {"pattern": "(a+)+$"}}}},
        {"type": "object", "x-extension": {"pattern": "(a+)+$"}},
        # 名字表写成数组时里面的键不算名字（元Schema不检查未知关键字的值，这里只靠关键字检查）。
        {"type": "object", "properties": [{"pattern": "(a+)+$"}]},
        {"type": "object", "x-extension": {"properties": [{"pattern": "(a+)+$"}]}},
        # 数组形式的组合关键字里的每个元素都是 Schema。
        {"type": "object", "allOf": [{"type": "object"}, {"pattern": "(a+)+$"}]},
        {"type": "object", "anyOf": [{"patternProperties": {"(a+)+$": {}}}]},
        {"type": "object", "oneOf": [{"$id": "https://evil.invalid/base"}]},
        {"type": "object", "properties": {"x": {"prefixItems": [{"pattern": "(a+)+$"}]}}},
        # dependencies 的键是参数名，值是 Schema（元Schema仍按 Schema 检查它）。
        {"type": "object", "dependencies": {"properties": {"pattern": "(a+)+$"}}},
        {"type": "object", "dependencies": {"x": {"$ref": "https://evil.invalid/schema"}}},
    ],
)
def test_rejected_keywords_inside_named_subschemas_still_fail_closed(
    invalid: dict[str, object],
) -> None:
    with pytest.raises(KernelError) as caught:
        validate_mcp_input_schema(invalid)
    assert caught.value.code == "mcp_tool_schema_invalid"


_DRAFT_03 = "http://json-schema.org/draft-03/schema#"
_DRAFT_04 = "http://json-schema.org/draft-04/schema#"
_DRAFT_07 = "http://json-schema.org/draft-07/schema#"
_REGEX_TABLE = {"patternProperties": {"^(a+)+$": {}}}


@pytest.mark.parametrize(
    "invalid",
    [
        # 校验器按子Schema自己声明的方言解释它；旧方言的 dependencies 把“名字表”读成 Schema。
        {
            "type": "object",
            "properties": {
                "x": {"$schema": _DRAFT_07, "dependencies": {"properties": _REGEX_TABLE}}
            },
        },
        {
            "type": "object",
            "properties": {
                "x": {
                    "$schema": _DRAFT_07,
                    "dependencies": {"properties": {"$ref": "http://evil.invalid/s.json"}},
                }
            },
        },
        # 旧方言的 id 建立新的引用基址：`#/properties` 不再从文档根解析。
        {
            "type": "object",
            "additionalProperties": {
                "$schema": _DRAFT_04,
                "properties": {
                    "y": {
                        "id": "http://a.invalid/x",
                        "properties": _REGEX_TABLE,
                        "additionalProperties": {"$ref": "#/properties"},
                    }
                },
            },
        },
        # 旧方言里“名字”位置上的 id 声明了一个锚点，2020-12 的部分再引用它。
        {
            "type": "object",
            "properties": {
                "x": {
                    "$schema": _DRAFT_04,
                    "dependencies": {"properties": {"id": "#t", **_REGEX_TABLE}},
                },
                "y": {"$ref": "#t"},
            },
        },
        # 旧方言的 id 把基址改到文档之外，随后的本地引用变成读取外部地址（修复前就能通过）。
        {
            "type": "object",
            "properties": {
                "x": {
                    "$schema": _DRAFT_03,
                    "disallow": [{"id": "http://evil.invalid/base/", "extends": {"$ref": "#"}}],
                }
            },
        },
        {"type": "object", "properties": {"x": {"$schema": "https://example.invalid/dialect"}}},
        {
            "type": "object",
            "properties": {"x": {"$schema": ["https://json-schema.org/draft/2020-12/schema"]}},
        },
        {"type": "object", "$schema": ["https://json-schema.org/draft/2020-12/schema"]},
    ],
)
def test_other_dialects_are_rejected_at_every_level(invalid: dict[str, object]) -> None:
    with pytest.raises(KernelError) as caught:
        validate_mcp_input_schema(invalid)
    assert caught.value.code == "mcp_tool_schema_invalid"


def test_the_supported_dialect_and_dependency_names_are_accepted() -> None:
    document = {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {
            # 参数名叫 $schema：是名字，不是方言声明。
            "$schema": {"type": "string"},
            "nested": {
                "$schema": "https://json-schema.org/draft/2020-12/schema#",
                "type": "object",
            },
        },
        # dependencies 的键是参数名：名叫 pattern 的参数是合法的。
        "dependencies": {"pattern": ["path"]},
    }

    checked = validate_mcp_input_schema(document)

    arguments = {"$schema": "a", "nested": {}}
    assert validate_mcp_arguments(checked, arguments).root == arguments


@pytest.mark.parametrize(
    "reference",
    [
        "#/properties",
        "#/$defs",
        "#/%24defs",
        "#/definitions",
        "#/dependentSchemas",
        "#/properties/nested/properties",
        "#/allOf/0/properties",
        "#/allOf/-1/properties",
        "#/dependencies",
        # JSON 指针的转义：`~1`是`/`，`~0`是`~`。
        "#/properties/a~1b/properties",
        "#/properties/a~0b/properties",
    ],
)
@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef"])
def test_reference_that_reads_a_name_table_as_a_schema_is_rejected(
    reference: str, keyword: str
) -> None:
    # 名字表里的键不按关键字检查，所以不允许再经引用把名字表本身当成 Schema 来解释。
    table = {"pattern": {"type": "string"}}
    nested = {"type": "object", "properties": table}
    document = {
        "type": "object",
        "properties": {"nested": nested, "a/b": nested, "a~b": nested, **table},
        "$defs": table,
        "definitions": table,
        "dependentSchemas": table,
        "dependencies": table,
        "allOf": [{"properties": table}],
        "additionalProperties": {keyword: reference},
    }

    with pytest.raises(KernelError, match="名字表") as caught:
        validate_mcp_input_schema(document)
    assert caught.value.code == "mcp_tool_schema_invalid"


def test_reference_to_a_named_subschema_is_accepted() -> None:
    document = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string"},
            "same_as_pattern": {"$ref": "#/properties/pattern"},
            # 参数名恰好叫 properties、定义名恰好叫 definitions：引用到的是 Schema，不是名字表。
            "properties": {"type": "string"},
            "same_as_properties": {"$ref": "#/properties/properties"},
            "a/b": {"type": "boolean"},
            "same_as_slash": {"$ref": "#/properties/a~1b"},
        },
        "$defs": {"pattern": {"type": "integer"}, "definitions": {"type": "null"}},
        "additionalProperties": {
            "anyOf": [{"$ref": "#/$defs/pattern"}, {"$ref": "#/$defs/definitions"}]
        },
    }

    checked = validate_mcp_input_schema(document)

    arguments = {
        "pattern": "a",
        "same_as_pattern": "b",
        "properties": "c",
        "same_as_properties": "d",
        "same_as_slash": True,
        "extra": 3,
        "nothing": None,
    }
    assert validate_mcp_arguments(checked, arguments).root == arguments
    for wrong in ({"extra": "not an integer"}, {"same_as_properties": 1}, {"same_as_slash": "x"}):
        with pytest.raises(KernelError, match="捕获Schema"):
            validate_mcp_arguments(checked, wrong)


def test_schema_must_satisfy_the_meta_schema() -> None:
    with pytest.raises(KernelError, match="2020-12") as caught:
        validate_mcp_input_schema({"type": "object", "required": "path"})
    assert caught.value.code == "mcp_tool_schema_invalid"


def test_meta_schema_check_failure_is_reported_as_an_invalid_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 元Schema校验器自身抛出的异常（递归过深、数值溢出）不能原样传出。
    def explode(*_: object, **__: object) -> None:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(schema_module.Draft202012Validator, "check_schema", explode)

    with pytest.raises(KernelError) as caught:
        validate_mcp_input_schema({"type": "object"})
    assert caught.value.code == "mcp_tool_schema_invalid"


def test_validator_never_retrieves_external_resources(monkeypatch: pytest.MonkeyPatch) -> None:
    # 第二道防线：即使关键字检查漏掉了一个外部引用，校验器也只报引用无法解析，不联网、不读文件。
    retrieved: list[object] = []

    def record(request: object, *_: object, **__: object) -> None:
        retrieved.append(request)
        raise OSError("blocked by the test")

    monkeypatch.setattr(urllib.request, "urlopen", record)
    monkeypatch.setattr(schema_module, "_validate_schema_keywords", lambda schema: None)
    external = {
        "type": "object",
        "properties": {"x": {"$ref": "http://evil.invalid/schema.json"}},
    }

    with pytest.raises(KernelError) as arguments_error:
        validate_mcp_arguments(external, {"x": 1})
    with pytest.raises(KernelError) as output_error:
        validate_mcp_structured_output(external, {"x": 1})

    assert arguments_error.value.code == "tool_invalid_arguments"
    assert output_error.value.code == "mcp_result_schema_invalid"
    assert retrieved == []
