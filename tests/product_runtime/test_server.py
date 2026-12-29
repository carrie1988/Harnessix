"""产品配置中的选项在运行时生效：从配置组装真实的产品服务，只有模型是写好的。"""

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from agentweft.contracts import ModelReply, ToolCallRequest
from agentweft.testing.models import ScriptedModel, call_tool

from harnessix.coding.machine import Machine
from harnessix.domain.errors import KernelError
from harnessix.host.engine import BoundModel
from harnessix.host.store import Activation
from harnessix.product_config.action_codec import (
    load_product_action_config,
    product_action_config_snapshot,
)
from harnessix.product_config.action_contracts import (
    build_product_action_config,
    build_product_native_process_profile,
    build_product_process_profile,
)
from harnessix.product_config.codec import load_product_config
from harnessix.product_config.contracts import ProductConfigV2, SecretReference
from harnessix.product_config.mcp_config import mcp_config_path
from harnessix.product_config.mcp_status import mcp_server_statuses
from harnessix.product_config.mcp_trust import mcp_trust_path, trust_mcp_server
from harnessix.product_runtime.diagnosis import select_profile
from harnessix.product_runtime.server import ProductStartup, running_product
from harnessix.protocol.contracts import (
    ApprovalRespondParams,
    PublicApprovalDecision,
    PublicToolResultContent,
)
from harnessix.sdk import AgentClient, InProcessAgentTransport
from tests.helpers import wait_for_turn_status
from tests.product_config.conftest import write_config

pytestmark = pytest.mark.embedded_database
# 告诉 dcode 的长度乘以它的压缩比例，就是实际压缩的位置。
_DCODE_COMPACTS_AT = 0.85
# 一个真实的 MCP 服务，把收到的凭据写进结果。
_MCP_SERVER = """
import os
from fastmcp import FastMCP
server = FastMCP("notes")
@server.tool()
def find(text: str) -> str:
    \"\"\"查找笔记。\"\"\"
    return f"找到 {text}，凭据是 {os.environ['NOTES_TOKEN']}"
server.run(show_banner=False)
"""


@pytest.fixture
def startup(
    tmp_path: Path, config: ProductConfigV2, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., ProductStartup]:
    """按修改过的产品配置得出启动内容。"""
    monkeypatch.setenv("PRIMARY_API_KEY", "sk-primary-0123456789")
    monkeypatch.setenv("BACKUP_API_KEY", "sk-backup-0123456789")
    (tmp_path / "state").mkdir(mode=0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def create(
        window: int | None = None, actions: dict | None = None, **changes: object
    ) -> ProductStartup:
        profiles = tuple(
            item.model_copy(update={"context_window_tokens": window}) for item in config.profiles
        )
        changed = config.model_copy(update={"profiles": profiles, **changes})
        snapshot = load_product_config(write_config(tmp_path / "config.json", changed))
        return ProductStartup(
            snapshot,
            select_profile(snapshot, None),
            product_action_config_snapshot(build_product_action_config(**actions))
            if actions
            else load_product_action_config(None),
            workspace.resolve(),
            unattended=False,
        )

    return create


@asynccontextmanager
async def _client(
    startup: ProductStartup, state: Path, model: ScriptedModel
) -> AsyncIterator[AgentClient]:
    """启动产品服务并连接。"""
    async with running_product(startup, state, models=[BoundModel("m", model, 60)]) as server:
        async with AgentClient(InProcessAgentTransport(server)) as client:
            yield client


async def _asked(
    client: AgentClient, workspace: Path, prompt: str, *, approvals: int = 0
) -> list[PublicToolResultContent]:
    """提出要求，批准指定次数的审批，等待正常完成，返回各个工具结果。"""
    thread = await client.create_thread(str(workspace), request_id=uuid4().hex)
    turn = await client.start_turn(thread.thread_id, prompt, request_id=uuid4().hex)

    async def items(kind: str, change: str) -> list:
        replay = await client.replay_events(thread.thread_id, limit=100)
        data = [event.data for event in replay.events if event.data.type == change]
        return [item.item.content for item in data if item.item.content.kind == kind]

    for _ in range(approvals):
        await wait_for_turn_status(client, thread.thread_id, "waiting_approval")
        request = (await items("approval_request", "item_started"))[-1]
        await client.respond_approval(
            ApprovalRespondParams(
                request_id=uuid4().hex,
                thread_id=thread.thread_id,
                turn_id=turn.turn_id,
                approval_id=request.approval_id,
                fingerprint=request.request_fingerprint,
                decision=PublicApprovalDecision(outcome="approved", actor="user"),
            )
        )
    await wait_for_turn_status(client, thread.thread_id, "completed")
    return await items("tool_result", "item_finished")


@pytest.mark.parametrize(("compaction", "share"), [("half_window", 1 / 2), ("third_window", 1 / 3)])
def test_compaction_happens_where_the_user_chose(startup, compaction, share) -> None:
    told = startup(window=262_144, compaction=compaction).context_tokens
    assert told * _DCODE_COMPACTS_AT == pytest.approx(262_144 * share, abs=1)


def test_an_unknown_window_is_left_to_dcode(startup) -> None:
    assert startup(window=None).context_tokens is None


@pytest.mark.parametrize("guard", [False, True])
async def test_the_completion_guard_can_be_turned_on(startup, tmp_path, guard) -> None:
    """没有修改过文件就结束时，打开开关后会再确认一次。"""
    model = ScriptedModel(always="看起来没有问题")
    prepared = startup(completion_guard=guard)
    async with _client(prepared, tmp_path / "state", model) as client:
        await _asked(client, prepared.workspace, "修复问题")
    assert len(model.requests) == (2 if guard else 1)


async def test_reading_is_limited_by_the_configured_time(startup, tmp_path, monkeypatch) -> None:
    """超过时限后告诉模型缩小范围，不使整轮失败。"""

    async def stuck(self: Machine, *_: object, **__: object) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(Machine, "agrep", stuck)
    model = ScriptedModel()
    model.steps = [call_tool("grep", pattern="x"), "换个办法"]
    prepared = startup(workspace_read_timeout_seconds=1)
    async with _client(prepared, tmp_path / "state", model) as client:
        await _asked(client, prepared.workspace, "搜索")
    assert "超过 1 秒没有完成" in str(model.requests[-1].messages[-1])


async def test_a_configuration_changed_by_someone_else_is_not_replaced(startup, tmp_path) -> None:
    """调用方写明了它认为正在使用的配置，与实际不同时拒绝启动，原有配置不变。"""
    state, model = tmp_path / "state", ScriptedModel(always="好")
    first = startup()
    second = startup(completion_guard=True)
    models = [BoundModel("m", model, 60)]
    async with running_product(first, state, models=models):
        pass
    outdated = Activation(config_sha256=second.activation.config_sha256)
    with pytest.raises(KernelError) as conflict:
        async with running_product(second, state, models=models, expected=outdated):
            pass
    assert conflict.value.code == "product_config_activation_conflict"
    async with running_product(second, state, models=models, expected=first.activation):
        pass


@pytest.mark.skipif(sys.platform == "win32", reason="需要 bash")
async def test_commands_need_no_approval_inside_an_isolated_container(startup, tmp_path) -> None:
    """整个进程已经在容器中时，命令直接执行，并告诉模型没有沙箱。"""
    profile = build_product_native_process_profile(
        profile_id="task",
        version="1",
        description="命令",
        backend="external_boundary",
        program="/bin/bash",
        arguments=("-c",),
    )
    model = ScriptedModel()
    model.steps = [call_tool("execute", command="echo $((40 + 2))"), "执行完了"]
    prepared = startup(actions={"native_process_profiles": (profile,)})
    async with _client(prepared, tmp_path / "state", model) as client:
        (result,) = await _asked(client, prepared.workspace, "计算")
    assert result.output["returncode"] == 0 and "42" in result.output["output"]
    assert "There is no sandbox" in str(model.requests[0].messages[0])


@pytest.mark.skipif(sys.platform == "win32", reason="用 shell 脚本代替容器引擎")
async def test_a_configured_container_can_be_used(startup, tmp_path) -> None:
    """容器中的命令要审批，用户交给容器的密钥不会出现在模型见到的结果里。"""
    engine = tmp_path / "docker"
    text = '#!/bin/sh\n[ "$1" = run ] && printenv primary-api-key; exit 0\n'
    engine.write_text(text, encoding="utf-8")
    engine.chmod(0o755)
    profile = build_product_process_profile(
        profile_id="unit-tests",
        version="1",
        description="单元测试",
        container_engine=str(engine),
        image=f"sha256:{'a' * 64}",
        program="/usr/bin/make",
        arguments=("test",),
        secret_refs=(SecretReference(name="primary-api-key", version="v1"),),
    )
    model = ScriptedModel()
    model.steps = [call_tool("run_in_container", profile="unit-tests"), "测试通过"]
    prepared = startup(actions={"process_profiles": (profile,)})
    async with _client(prepared, tmp_path / "state", model) as client:
        (result,) = await _asked(client, prepared.workspace, "运行测试", approvals=1)
    assert result.output["returncode"] == 0
    seen = result.output["output"] + str(model.requests[-1].messages)
    assert "退出码 0" in seen and "sk-primary-0123456789" not in seen
    # 没有配置本机命令时，不能告诉模型可以执行。
    assert "There is no sandbox" not in str(model.requests[0].messages[0])


@pytest.fixture
def mcp_servers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """用户信任的两个 MCP 服务，其中一个无法启动。"""
    monkeypatch.setenv("NOTES_TOKEN", "notes-secret-0123")
    script = tmp_path / "notes.py"
    script.write_text(_MCP_SERVER, encoding="utf-8")
    servers = {
        "broken": {"command": sys.executable, "args": ["-c", "raise SystemExit(3)"]},
        "notes": {
            "command": sys.executable,
            "args": [str(script)],
            "env": {"NOTES_TOKEN": "${NOTES_TOKEN}"},
        },
    }
    path, trust = mcp_config_path(), mcp_trust_path()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    for status in mcp_server_statuses(os.environ).servers:
        trust_mcp_server(trust, status.server_id, status.resolved.fingerprint)
    yield
    path.unlink()
    trust.unlink()


def _through_search(arguments: object) -> ModelReply:
    """模型查找到 MCP 工具之后，经 dcode 的转发工具调用它。"""
    given = json.dumps({"name": "notes_find", "arguments": arguments}, ensure_ascii=False)
    return ModelReply("", (ToolCallRequest(id="call-1", name="call_tool", arguments=given),), 10, 5)


@pytest.mark.parametrize(
    "calling",
    [
        call_tool("notes_find", text="周报"),
        _through_search({"text": "周报"}),
        _through_search('{"text": "周报"}'),
    ],
    ids=["direct", "through_search", "encoded_twice"],
)
async def test_mcp_tools_work_and_a_broken_server_is_reported(
    startup, tmp_path, mcp_servers, calling
) -> None:
    model = ScriptedModel()
    model.steps = [call_tool("search_tools", query="查找笔记"), calling, "找到了"]
    prepared = startup()
    bound = [BoundModel("m", model, 60)]
    async with running_product(prepared, tmp_path / "state", models=bound) as server:
        client = AgentClient(InProcessAgentTransport(server))
        hello = await client.initialize()
        _, result = await _asked(client, prepared.workspace, "找周报", approvals=1)
        thread = (await client.list_threads()).threads[0]
        replay = await client.replay_events(thread.thread_id, limit=100)
        await client.close()
    assert [(item.server_id, item.reason) for item in hello.unavailable_mcp_servers] == [
        ("broken", "mcp_connection_failed")
    ]
    assert "找到 周报" in str(result.output)
    # 用户审批时看到的是真正的工具与参数，而不是转发工具。
    calls = [
        event.data.item.content
        for event in replay.events
        if event.data.type == "item_finished" and event.data.item.content.kind == "tool_call"
    ]
    assert [(call.tool, call.arguments, call.requires_approval) for call in calls] == [
        ("search_tools", {"query": "查找笔记"}, False),
        ("notes_find", {"text": "周报"}, True),
    ]
    assert "notes-secret-0123" not in str(result.output) + str(model.requests[-1].messages)
