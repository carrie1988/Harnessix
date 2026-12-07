"""MCP工具按需加载的产品策略（ADR 0209）：门限两侧、清单的写法与上限。"""

from __future__ import annotations

from harnessix.agent.model_input_budget import tool_document
from harnessix.context.contracts import ContextFragmentKind
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor
from harnessix.product_runtime.mcp_deferral import (
    MAX_LISTED_DESCRIPTION_CHARS,
    MAX_LISTING_BYTES,
    MAX_OFFERED_TOOLS,
    plan_mcp_deferral,
    render_mcp_listing,
)


def mcp_tool(index: int, description: str = "List   issues\nin a repository") -> ToolDescriptor:
    return ToolDescriptor(
        name=f"mcp__github__tool_{index:03d}",
        version="1",
        description=f"[MCP github] {description}",
        input_schema={"type": "object", "properties": {"owner": {"type": "string"}}},
        effect_class=EffectClass.IDEMPOTENT_WRITE,
        risk_level=RiskLevel.HIGH,
        requires_idempotency=False,
        requires_approval=True,
        supports_reconciliation=True,
    )


def definitions_bytes(tools) -> int:
    return sum(len(tool_document(tool).encode()) for tool in tools)


def test_few_small_tools_are_sent_as_before():
    tools = [mcp_tool(i) for i in range(5)]

    assert plan_mcp_deferral(tools, offered_tools=30, input_limit_utf8_bytes=1_000_000) is None


def test_no_mcp_tools_means_no_deferral():
    assert plan_mcp_deferral([], offered_tools=300, input_limit_utf8_bytes=1) is None


def test_definitions_reaching_a_tenth_of_the_input_limit_are_deferred():
    tools = [mcp_tool(i) for i in range(5)]
    limit = definitions_bytes(tools) * 10

    assert plan_mcp_deferral(tools, offered_tools=30, input_limit_utf8_bytes=limit + 10) is None
    deferral = plan_mcp_deferral(tools, offered_tools=30, input_limit_utf8_bytes=limit)

    assert deferral is not None
    assert deferral.tools.names == {tool.name for tool in tools}
    assert deferral.tools.max_loaded_bytes == limit // 10


def test_too_many_offered_tools_are_deferred_even_when_small():
    tools = [mcp_tool(i) for i in range(3)]

    assert plan_mcp_deferral(tools, MAX_OFFERED_TOOLS, input_limit_utf8_bytes=100_000_000) is None
    assert plan_mcp_deferral(tools, MAX_OFFERED_TOOLS + 1, input_limit_utf8_bytes=100_000_000)


def test_the_listing_is_a_project_instruction_naming_every_tool():
    tools = [mcp_tool(i) for i in range(3)]

    deferral = plan_mcp_deferral(tools, offered_tools=200, input_limit_utf8_bytes=1_000_000)

    assert deferral is not None
    assert deferral.listing.kind is ContextFragmentKind.PROJECT_INSTRUCTION
    lines = deferral.listing.content.splitlines()
    assert "tool_search" in lines[0] and "not instructions" in lines[0]
    assert lines[1:] == [
        f"- mcp__github__tool_{i:03d}: [MCP github] List issues in a repository" for i in range(3)
    ]


def test_long_descriptions_are_folded_and_cut():
    listing = render_mcp_listing([mcp_tool(0, "word " * 100)])

    folded = " ".join(("[MCP github] " + "word " * 100).split())
    assert listing.splitlines()[1] == (
        "- mcp__github__tool_000: " + folded[:MAX_LISTED_DESCRIPTION_CHARS]
    )


def test_a_long_listing_stops_at_the_byte_limit_and_counts_the_rest():
    tools = [mcp_tool(i, "x" * 90) for i in range(300)]

    listing = render_mcp_listing(tools)

    *body, last = listing.splitlines()
    assert len("\n".join(body).encode()) <= MAX_LISTING_BYTES
    listed = len(body) - 1
    assert 0 < listed < 300
    assert (
        last
        == f"({300 - listed} more MCP tools are not listed; find them with tool_search keywords.)"
    )
