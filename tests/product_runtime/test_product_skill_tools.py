"""产品里的Skill调用走工具网关直接层（ADR 0210）：真实产品启动，只替换网络Provider。"""

from __future__ import annotations

import io
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from harnessix.models.contracts import ResponseCompleted, ResponseStarted, ToolCallCompleted
from harnessix.product_config.contracts import ProductConfigV2
from harnessix.product_runtime.server import run_product_stdio
from harnessix.sdk.agent_client import AgentClient, InProcessAgentTransport
from harnessix.thread.models import ToolCallContent, ToolResultContent
from tests.agent.helpers import answer
from tests.product_config.conftest import write_config
from tests.product_runtime.test_product_rollback_sdk import ProductBundle, wait_turn
from tests.product_runtime.test_server_and_cli import _credentials


def _skill(root: Path, name: str, body: str) -> Path:
    directory = root / ".harnessix" / "skills" / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Use for {name}\n---\n{body}\n", "utf-8"
    )
    return directory


def _skill_step() -> tuple[object, ...]:
    return (
        ResponseStarted(response_id="skills"),
        ToolCallCompleted(call_id="load", tool="skill.load", arguments={"name": "review"}),
        ToolCallCompleted(
            call_id="resource",
            tool="skill.read_resource",
            arguments={"name": "review", "path": "checklist.md"},
        ),
        ToolCallCompleted(call_id="read", tool="read_file", arguments={"path": "notes.txt"}),
        ToolCallCompleted(call_id="missing", tool="skill.load", arguments={"name": "nope"}),
        ResponseCompleted(finish_reason="tool_calls"),
    )


async def test_product_skill_calls_run_in_the_direct_tier_without_action_plans(
    tmp_path: Path, config: ProductConfigV2, monkeypatch: pytest.MonkeyPatch
) -> None:
    _credentials(monkeypatch)
    home, root, state = tmp_path / "home", tmp_path / "workspace", tmp_path / "state"
    home.mkdir()
    root.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    (root / "notes.txt").write_text("hello\n", "utf-8")
    (_skill(root, "review", "REVIEW_BODY") / "checklist.md").write_text("CHECK", "utf-8")
    _skill(home, "style", "STYLE_BODY")
    bundle = ProductBundle([])

    async def build(*_args: object, **_kwargs: object) -> ProductBundle:
        return bundle

    async def drive(server: object, *_streams: object) -> None:
        client = AgentClient(InProcessAgentTransport(server))
        await client.initialize()
        try:
            thread = await client.create_thread(str(root), request_id="skills-thread")
            bundle.steps = (_skill_step(), tuple(answer("done")))
            await client.start_turn(thread.thread_id, "go", request_id="skills-turn")
            await wait_turn(client, thread.thread_id, "completed")
        finally:
            await client.close()

    monkeypatch.setattr("harnessix.product_runtime.server.build_provider_bundle", build)
    monkeypatch.setattr("harnessix.product_runtime.server.run_stdio", drive)
    await run_product_stdio(
        config_path=write_config(tmp_path / "config.json", config),
        profile_id=None,
        workspace=root,
        state_directory=state,
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
    )

    first, last = bundle.requests[0], bundle.requests[-1]
    names = [tool.name for tool in first.tools]
    # 直接层先是编码工具，再是Skill工具；受管层（补丁）在后。
    assert names.index("skill.load") == names.index("read_artifact") + 1
    assert names.index("skill.read_resource") == names.index("skill.load") + 1
    assert names.index("skill.read_resource") < names.index("apply_patch_batch")

    # 产品会把模型给的调用ID换成自己的稳定ID，所以按调用的持久顺序取结果。
    call_ids = [
        item.content.call_id for item in last.history if isinstance(item.content, ToolCallContent)
    ]
    results = {
        item.content.call_id: item.content
        for item in last.history
        if isinstance(item.content, ToolResultContent)
    }
    load, resource, read, missing = (results[call_id] for call_id in call_ids)
    assert load.outcome == "succeeded" and isinstance(load.output, dict)
    assert load.output["content"] == "REVIEW_BODY"
    assert resource.outcome == "succeeded" and isinstance(resource.output, dict)
    assert resource.output["content"] == "CHECK"
    assert missing.outcome == "failed" and missing.error is not None
    assert missing.error.code == "skill_not_found"
    assert read.outcome == "succeeded"
    for result in (load, resource, missing):
        assert result.action_id is None and result.trusted_action is None

    with closing(sqlite3.connect(state / "action-audit.db")) as audit:
        plans = [payload for (payload,) in audit.execute("SELECT payload FROM action_route_plans")]
    assert not [payload for payload in plans if "skill." in payload]


async def test_a_skill_larger_than_one_tool_result_fails_only_that_load(
    tmp_path: Path, config: ProductConfigV2, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正文超过单个工具结果上限的Skill：只这次加载失败，本轮照常完成（ADR 0213）。

    0.10.0b65：整轮以tool_output_too_large失败，同一步里读文件的结果也没有交给模型。
    """
    _credentials(monkeypatch)
    home, root, state = tmp_path / "home", tmp_path / "workspace", tmp_path / "state"
    home.mkdir()
    root.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    (root / "notes.txt").write_text("hello\n", "utf-8")
    # 约10万个字符：小于Skill正文的256 KiB上限，大于单个工具结果的默认上限65536个字符。
    _skill(root, "huge", "".join(f"rule {n:05d}: keep it simple\n" for n in range(3500)))
    bundle = ProductBundle([])
    step = (
        ResponseStarted(response_id="huge"),
        ToolCallCompleted(call_id="load", tool="skill.load", arguments={"name": "huge"}),
        ToolCallCompleted(call_id="read", tool="read_file", arguments={"path": "notes.txt"}),
        ResponseCompleted(finish_reason="tool_calls"),
    )

    async def build(*_args: object, **_kwargs: object) -> ProductBundle:
        return bundle

    async def drive(server: object, *_streams: object) -> None:
        client = AgentClient(InProcessAgentTransport(server))
        await client.initialize()
        try:
            thread = await client.create_thread(str(root), request_id="huge-thread")
            bundle.steps = (step, tuple(answer("the skill is too large")))
            await client.start_turn(thread.thread_id, "go", request_id="huge-turn")
            await wait_turn(client, thread.thread_id, "completed")
        finally:
            await client.close()

    monkeypatch.setattr("harnessix.product_runtime.server.build_provider_bundle", build)
    monkeypatch.setattr("harnessix.product_runtime.server.run_stdio", drive)
    await run_product_stdio(
        config_path=write_config(tmp_path / "config.json", config),
        profile_id=None,
        workspace=root,
        state_directory=state,
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
    )

    last = bundle.requests[-1]
    call_ids = [
        item.content.call_id for item in last.history if isinstance(item.content, ToolCallContent)
    ]
    results = {
        item.content.call_id: item.content
        for item in last.history
        if isinstance(item.content, ToolResultContent)
    }
    load, read = (results[call_id] for call_id in call_ids)
    assert load.outcome == "failed" and load.output is None
    assert load.error is not None and load.error.code == "tool_output_too_large"
    assert "tell the user that it was too large to show" in load.error.message
    assert "rule 00001" not in last.model_dump_json()
    assert read.outcome == "succeeded"
    assert len(bundle.requests) == 2
