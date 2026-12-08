"""按需加载的工具（ADR 0209）：加载之前不进请求，`tool_search`加载后从下一步起可调用。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from harnessix.agent.model_input_budget import tool_document
from harnessix.agent.ports import ModelToolSelection
from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.runtime_options import RuntimeOptions
from harnessix.agent.tool_gateway import DeferredTools, ToolGateway
from harnessix.agent.tool_search import MAX_LOADED_TOOLS, TOOL_SEARCH_TOOL, tool_search_descriptor
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor
from harnessix.models.contracts import (
    ResponseCompleted,
    ResponseStarted,
    ToolCallCompleted,
)
from harnessix.models.scripted import ScriptedProvider
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import (
    TextContent,
    ToolCallRejectionContent,
    ToolResultContent,
    Turn,
    TurnStatus,
)
from tests.agent.helpers import RecordingTools, answer

# 始终发给模型的宿主工具，以及按需加载的工具（名称，说明）。
_ALWAYS = ("read_file", "读取工作区里的文件")
_DEFERRED = (
    ("github__list_issues", "List issues in a GitHub repository"),
    ("github__create_issue", "Create a new issue in a GitHub repository"),
    ("github__get_file_contents", "Get the contents of a file in a repository"),
    ("memory__create_entities", "Create entities in the knowledge graph"),
)
_DEFERRED_NAMES = frozenset(name for name, _ in _DEFERRED)
# 足够放下全部按需工具定义的字节上限。
_ROOMY = 1_000_000


class CatalogTools(RecordingTools):
    """直接层的一组只读工具：一个始终发送的，加上若干按需加载的。"""

    def __init__(self, entries=(_ALWAYS, *_DEFERRED)) -> None:
        super().__init__()
        self._entries = entries

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        return tuple(
            ToolDescriptor(
                name=name,
                version="1",
                description=description,
                input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
                effect_class=EffectClass.READ_ONLY,
                risk_level=RiskLevel.LOW,
                requires_idempotency=False,
                requires_approval=False,
                supports_reconciliation=False,
            )
            for name, description in self._entries
        )


def call(name: str, arguments: dict | None = None, *, call_id: str = "call-0") -> list:
    return [
        ResponseStarted(response_id="response"),
        ToolCallCompleted(call_id=call_id, tool=name, arguments=arguments or {}),
        ResponseCompleted(finish_reason="tool_calls"),
    ]


def search(query: str) -> list:
    return call(TOOL_SEARCH_TOOL, {"query": query}, call_id="search")


def offered(request) -> list[str]:
    return [tool.name for tool in request.tools]


def results(turn: Turn) -> list[ToolResultContent]:
    return [item.content for item in turn.items if isinstance(item.content, ToolResultContent)]


def runtime(
    tmp_path: Path,
    provider: ScriptedProvider,
    tools: CatalogTools,
    *,
    max_loaded_bytes: int = _ROOMY,
    names: frozenset[str] = _DEFERRED_NAMES,
    **kwargs,
) -> AgentRuntime:
    deferred = DeferredTools(names=names, max_loaded_bytes=max_loaded_bytes)
    return AgentRuntime(
        SQLiteSessionStore(tmp_path / "s.db"),
        provider,
        ToolGateway(direct=tools, deferred=deferred),
        **kwargs,
    )


async def run(tmp_path: Path, steps: list, **kwargs) -> tuple[ScriptedProvider, Turn, CatalogTools]:
    provider = ScriptedProvider(steps)
    tools = CatalogTools()
    async with runtime(tmp_path, provider, tools, **kwargs) as agent:
        thread = await agent.create_thread(str(tmp_path))
        turn = await agent.run_turn(thread.thread_id, "用工具", request_id="r1")
    return provider, turn, tools


async def test_without_deferral_there_is_no_tool_search(tmp_path):
    provider = ScriptedProvider([answer()])
    async with AgentRuntime(
        SQLiteSessionStore(tmp_path / "s.db"), provider, ToolGateway(direct=CatalogTools())
    ) as agent:
        thread = await agent.create_thread(str(tmp_path))
        await agent.run_turn(thread.thread_id, "你好", request_id="r1")

    assert offered(provider.requests[0]) == ["read_file", *(name for name, _ in _DEFERRED)]


async def test_deferred_tools_are_offered_only_after_loading(tmp_path):
    provider, turn, tools = await run(
        tmp_path,
        [
            search("select:github__list_issues"),
            call("github__list_issues", {"q": "bug"}),
            answer(),
        ],
    )

    assert turn.status is TurnStatus.COMPLETED
    assert offered(provider.requests[0]) == ["read_file", TOOL_SEARCH_TOOL]
    assert offered(provider.requests[1]) == ["read_file", "github__list_issues", TOOL_SEARCH_TOOL]
    loaded = results(turn)[0].output
    assert loaded["loaded"] == ["github__list_issues"]
    assert loaded["tools"] == [
        {"name": "github__list_issues", "description": "List issues in a GitHub repository"}
    ]
    assert [call.tool for call in tools.calls] == ["github__list_issues"]


async def test_tool_search_needs_no_approval(tmp_path):
    _, turn, _ = await run(tmp_path, [search("issue"), answer()])

    assert turn.status is TurnStatus.COMPLETED
    assert results(turn)[0].outcome == "succeeded"


async def test_keywords_load_the_best_matches_in_score_order(tmp_path):
    _, turn, _ = await run(tmp_path, [search("create issue"), answer()])

    # create_issue命中两个关键词；list_issues只命中issue；create_entities只命中create。
    assert results(turn)[0].output["loaded"] == [
        "github__create_issue",
        "github__list_issues",
        "memory__create_entities",
    ]


async def test_unknown_names_and_no_matches_are_explained(tmp_path):
    provider, turn, _ = await run(
        tmp_path, [search("select:read_file,nosuch"), search("zzz-no-match"), answer()]
    )

    first, second = (result.output for result in results(turn))
    assert first["loaded"] == [] and first["unknown"] == ["read_file", "nosuch"]
    assert "already offered" in first["note"]
    assert second["loaded"] == [] and "No tool available on demand matched" in second["note"]
    assert offered(provider.requests[2]) == ["read_file", TOOL_SEARCH_TOOL]


async def test_keywords_match_whole_words_and_load_only_the_strongest_matches(tmp_path):
    entries = (
        _ALWAYS,
        ("catalog__archive_artifact", "Archive an artifact in the demo workspace."),
        ("git__git_log", "Shows the commit logs"),
        ("git__git_commit", "Records changes to the repository"),
        ("ledger__sync", "Reconcile booked invoices against bank statement lines"),
        ("bank__list_accounts", "List bank accounts"),
    )
    names = frozenset(name for name, _ in entries[1:])
    provider = ScriptedProvider(
        [search("log"), search("reconcile bank statement"), search("commits"), answer()]
    )
    async with runtime(tmp_path, provider, CatalogTools(entries), names=names) as agent:
        thread = await agent.create_thread(str(tmp_path))
        turn = await agent.run_turn(thread.thread_id, "用工具", request_id="r1")

    by_log, by_reconcile, by_commits = (result.output["loaded"] for result in results(turn))
    # log不命中catalog里的字母。
    assert by_log == ["git__git_log"]
    # ledger命中3个关键词；bank__list_accounts只命中1个，不到一半，不加载。
    assert by_reconcile == ["ledger__sync"]
    # commits命中名称里的commit（权重高）与说明里的commit。
    assert by_commits == ["git__git_commit", "git__git_log"]


async def test_a_name_without_its_prefix_loads_the_one_tool_it_names(tmp_path):
    provider, turn, tools = await run(
        tmp_path,
        [
            search("select:list_issues,github__create_issue,create_issue"),
            call("github__list_issues", {"q": "bug"}),
            answer(),
        ],
    )

    output = results(turn)[0].output
    assert output["loaded"] == ["github__list_issues", "github__create_issue"]
    assert output["resolved"] == {
        "list_issues": "github__list_issues",
        "create_issue": "github__create_issue",
    }
    assert output["unknown"] == [] and output["suggested"] == []
    assert "full tool name" in output["note"]
    assert offered(provider.requests[1]) == [
        "read_file",
        "github__list_issues",
        "github__create_issue",
        TOOL_SEARCH_TOOL,
    ]
    assert [call.tool for call in tools.calls] == ["github__list_issues"]


async def test_misspelled_or_ambiguous_names_get_suggestions_but_load_nothing(tmp_path):
    entries = (_ALWAYS, ("a__echo", "Echo from A"), ("b__echo", "Echo from B"), *_DEFERRED)
    names = frozenset({"a__echo", "b__echo"}) | _DEFERRED_NAMES
    provider = ScriptedProvider([search("select:echo,github__list_issue,zzz"), answer()])
    async with runtime(tmp_path, provider, CatalogTools(entries), names=names) as agent:
        thread = await agent.create_thread(str(tmp_path))
        turn = await agent.run_turn(thread.thread_id, "用工具", request_id="r1")

    output = results(turn)[0].output
    assert output["loaded"] == [] and output["resolved"] == {}
    assert output["unknown"] == ["echo", "github__list_issue", "zzz"]
    assert output["suggested"][:3] == ["a__echo", "b__echo", "github__list_issues"]
    assert "similar names" in output["note"]
    assert offered(provider.requests[1]) == ["read_file", TOOL_SEARCH_TOOL]


async def test_invalid_arguments_fail_the_call_not_the_turn(tmp_path):
    _, turn, _ = await run(tmp_path, [call(TOOL_SEARCH_TOOL, {"query": "  "}), answer()])

    assert turn.status is TurnStatus.COMPLETED
    failed = results(turn)[0]
    assert failed.outcome == "failed" and failed.error.code == "tool_invalid_arguments"


async def test_calling_an_unloaded_tool_is_rejected_without_executing(tmp_path):
    _, turn, tools = await run(tmp_path, [call("github__create_issue"), answer()])

    assert turn.status is TurnStatus.COMPLETED
    assert tools.calls == []
    assert any(isinstance(item.content, ToolCallRejectionContent) for item in turn.items)


async def test_loaded_tools_stay_offered_in_later_turns(tmp_path):
    provider = ScriptedProvider([search("select:github__list_issues"), answer(), answer()])
    async with runtime(tmp_path, provider, CatalogTools()) as agent:
        thread = await agent.create_thread(str(tmp_path))
        await agent.run_turn(thread.thread_id, "加载", request_id="r1")
        await agent.run_turn(thread.thread_id, "再问", request_id="r2")

    assert "github__list_issues" in offered(provider.requests[2])


async def test_a_fork_inherits_the_loaded_tools(tmp_path):
    provider = ScriptedProvider([search("select:github__list_issues"), answer(), answer()])
    async with runtime(tmp_path, provider, CatalogTools()) as agent:
        thread = await agent.create_thread(str(tmp_path))
        await agent.run_turn(thread.thread_id, "加载", request_id="r1")
        fork = await agent.fork_thread(thread.thread_id, request_id="fork")
        await agent.run_turn(fork.thread_id, "分支里再问", request_id="r2")

    assert "github__list_issues" in offered(provider.requests[2])


def size(name: str) -> int:
    definition = next(d for d in CatalogTools().definitions() if d.name == name)
    return len(tool_document(definition).encode())


async def test_the_earliest_loaded_tool_is_unloaded_past_the_byte_limit(tmp_path):
    first, second = size("github__list_issues"), size("github__create_issue")
    provider, turn, _ = await run(
        tmp_path,
        [search("select:github__list_issues"), search("select:github__create_issue"), answer()],
        max_loaded_bytes=max(first, second) + (min(first, second) // 2),
    )

    second = results(turn)[1].output
    assert second["loaded"] == ["github__create_issue"]
    assert second["unloaded"] == ["github__list_issues"]
    assert "no longer offered" in second["note"]
    assert offered(provider.requests[2]) == ["read_file", "github__create_issue", TOOL_SEARCH_TOOL]


async def test_tools_that_do_not_fit_together_are_reported_over_limit(tmp_path):
    _, turn, _ = await run(
        tmp_path,
        [search("select:github__list_issues,github__create_issue"), answer()],
        max_loaded_bytes=1,
    )

    output = results(turn)[0].output
    assert output["loaded"] == ["github__list_issues"]
    assert output["over_limit"] == ["github__create_issue"]


async def test_at_most_64_tools_stay_loaded(tmp_path):
    entries = (_ALWAYS, *((f"t{i:03d}", "deferred") for i in range(70)))
    names = frozenset(name for name, _ in entries[1:])
    selects = [
        search("select:" + ",".join(f"t{i:03d}" for i in range(start, start + 20)))
        for start in (0, 20, 40, 60)
    ]
    provider = ScriptedProvider([*selects, answer()])
    async with runtime(tmp_path, provider, CatalogTools(entries), names=names) as agent:
        thread = await agent.create_thread(str(tmp_path))
        await agent.run_turn(thread.thread_id, "加载", request_id="r1")

    final = [name for name in offered(provider.requests[-1]) if re.fullmatch(r"t\d{3}", name)]
    assert len(final) == MAX_LOADED_TOOLS
    assert "t000" not in final and "t069" in final


@pytest.mark.parametrize(
    ("names", "limit"),
    [
        (frozenset(), _ROOMY),
        (frozenset({"nosuch"}), _ROOMY),
        (frozenset({"update_plan"}), _ROOMY),
        (_DEFERRED_NAMES, 0),
    ],
)
def test_deferral_must_name_host_tools_with_a_positive_limit(tmp_path, names, limit):
    with pytest.raises(KernelError) as error:
        AgentRuntime(
            SQLiteSessionStore(tmp_path / "s.db"),
            ScriptedProvider([]),
            ToolGateway(
                direct=CatalogTools(), deferred=DeferredTools(names=names, max_loaded_bytes=limit)
            ),
            options=RuntimeOptions(planning_enabled=True),
        )

    assert error.value.code == "tool_deferral_invalid"


class ForcingView:
    """强制调用一个还没有加载的按需工具，并把它与另一个按需工具放进互斥组。"""

    def select(self, turn: Turn, definitions: tuple[ToolDescriptor, ...]) -> ModelToolSelection:
        return ModelToolSelection(
            definitions,
            choice="required",
            forced_tool="github__list_issues",
            exclusive_tool_groups=(("github__list_issues", "github__create_issue"),),
        )


async def test_a_tool_forced_by_the_view_is_offered_even_if_not_loaded(tmp_path):
    provider, turn, _ = await run(
        tmp_path, [call("github__list_issues"), answer()], model_tool_view=ForcingView()
    )

    request = provider.requests[0]
    assert "github__list_issues" in offered(request)
    assert "github__create_issue" not in offered(request)
    assert request.forced_tool == "github__list_issues"
    assert results(turn)[0].outcome == "succeeded"


class OpenView:
    """从不收窄的视图。"""

    def select(self, turn: Turn, definitions: tuple[ToolDescriptor, ...]) -> ModelToolSelection:
        return ModelToolSelection(definitions)


async def test_loading_does_not_produce_catalog_notes(tmp_path):
    provider, _, _ = await run(
        tmp_path,
        [search("select:github__list_issues"), answer()],
        model_tool_view=OpenView(),
        options=RuntimeOptions(history_notes=True),
    )

    texts = [
        item.content.text
        for request in provider.requests
        for item in request.history
        if isinstance(item.content, TextContent)
    ]
    assert not any("Callable tools" in text for text in texts)


async def test_more_than_256_tools_in_one_step_fail_with_a_clear_code(tmp_path):
    entries = tuple((f"t{i:03d}", "many") for i in range(300))
    provider = ScriptedProvider([answer()])
    async with AgentRuntime(
        SQLiteSessionStore(tmp_path / "s.db"), provider, ToolGateway(direct=CatalogTools(entries))
    ) as agent:
        thread = await agent.create_thread(str(tmp_path))
        turn = await agent.run_turn(thread.thread_id, "你好", request_id="r1")

    assert turn.status is TurnStatus.FAILED
    assert turn.error.code == "tool_catalog_too_large"


async def test_deferring_most_of_300_tools_keeps_the_request_small(tmp_path):
    entries = tuple((f"t{i:03d}", "many") for i in range(300))
    names = frozenset(name for name, _ in entries[10:])
    provider = ScriptedProvider([answer()])
    async with runtime(tmp_path, provider, CatalogTools(entries), names=names) as agent:
        thread = await agent.create_thread(str(tmp_path))
        turn = await agent.run_turn(thread.thread_id, "你好", request_id="r1")

    assert turn.status is TurnStatus.COMPLETED
    assert len(offered(provider.requests[0])) == 11


def test_the_description_does_not_promise_that_every_tool_is_listed():
    """宿主的清单可能只列出一部分或没有放进本步：说明只说“可能列出了一些”，其余的用关键词找。

    此前写成“这些工具在指令里按名字列出”，16K窗口里清单被省略时，模型会先去工作区找说明
    （2026-12-08 诊断，ADR 0209第2版）。
    """
    description = tool_search_descriptor().description

    assert "may list some of them" in description
    assert "find the others with keywords" in description
    assert "are listed by name in the instructions" not in description
