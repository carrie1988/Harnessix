from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import subprocess
from collections.abc import AsyncGenerator, Sequence
from pathlib import Path
from uuid import uuid4

import pytest

from harnessix.agent.runtime import AgentRuntime
from harnessix.app_server.server import AgentProtocolServer
from harnessix.app_server.service import AgentApplicationService
from harnessix.context.contracts import ContextBuildInput
from harnessix.delivery.trusted_action import workspace_patch_supported
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.models.contracts import (
    ModelRequest,
    ProviderEvent,
    ResponseCompleted,
    ResponseStarted,
    ToolCallCompleted,
)
from harnessix.models.scripted import FakeProvider, ScriptedProvider
from harnessix.product_config.action_codec import (
    canonical_product_action_config_bytes,
    load_product_action_config,
    product_action_config_snapshot,
)
from harnessix.product_config.action_contracts import (
    build_product_action_config,
    build_product_process_profile,
)
from harnessix.product_config.action_store import SQLiteProductRuntimeConfigStore
from harnessix.product_config.agent_context import (
    _PLANNING_INSTRUCTIONS,
    _REGEX_CODING_INSTRUCTIONS_VERSION,
    ProductAgentContext,
    _coding_instructions,
)
from harnessix.product_config.cli import config_main
from harnessix.product_config.codec import load_product_config
from harnessix.product_config.contracts import ProductConfigSnapshot, ProductConfigV2
from harnessix.product_config.model_identity import MODEL_IDENTITY_SOURCE
from harnessix.product_config.process_profile import probe_product_process_profile
from harnessix.product_config.server import run_product_stdio
from harnessix.product_config.session_key.binding import open_product_session_binding
from harnessix.product_config.store import SQLiteProductConfigStore
from harnessix.protocol.contracts import (
    ApprovalRespondParams,
    PublicApprovalDecision,
    PublicBudget,
)
from harnessix.protocol.requests import SQLiteProtocolRequestStore
from harnessix.sdk.agent_client import AgentClient, AgentSDKError, InProcessAgentTransport
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import ToolResultContent
from tests.agent.helpers import answer
from tests.agent.test_publication import protected
from tests.product_config.conftest import write_config
from tests.product_config.test_migration_and_store import legacy_body

CANARY = "product-cli-secret-canary"


@pytest.mark.skipif(os.name != "nt", reason="原生Windows默认产品Git/SDK装配")
async def test_windows_product_sdk_git_diff_uses_private_redacted_owner(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harnessix.processes.git_read_windows import WindowsGitReadProcess
    from tests.tools.test_windows_git import _git, _repository

    _credentials(monkeypatch)
    original_git_run = WindowsGitReadProcess.run

    async def observe_git_failure(self, request, cancel):
        try:
            return await original_git_run(self, request, cancel)
        except KernelError as error:
            print("WINDOWS_GIT_FAILURE_CODE=" + error.code)
            # 仅固定分类及整数IO码；不公开错误正文、回执、MAC或宿主路径。
            import re

            for note in getattr(error, "__notes__", ()):
                if re.fullmatch(
                    r"receipt_io=\d+:\d+:attempt=\d+|"
                    r"receipt_snapshot_changed:attempt=\d+|"
                    r"receipt_stage=content_or_file_binding",
                    note,
                ):
                    print("WINDOWS_GIT_FAILURE_NOTE=" + note)
            raise

    monkeypatch.setattr(WindowsGitReadProcess, "run", observe_git_failure)
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    _repository(workspace)
    (workspace / "main.py").write_bytes((CANARY + "\n").encode())
    path = write_config(tmp_path / "config.json", config)

    class GitBundle(ScriptedProvider):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

    bundle = GitBundle(
        (
            (
                ResponseStarted(response_id="git-response"),
                ToolCallCompleted(call_id="git-call", tool="git_diff", arguments={}),
                ResponseCompleted(finish_reason="tool_calls"),
            ),
            answer("差异检查完成"),
        )
    )

    async def build(*_args: object, **_kwargs: object) -> GitBundle:
        return bundle

    async def drive(server: AgentProtocolServer, *_streams: object) -> None:
        client = AgentClient(InProcessAgentTransport(server))
        await client.initialize()
        thread = await client.create_thread(str(workspace), request_id="windows-git-create")
        await client.start_turn(thread.thread_id, "检查代码差异", request_id="windows-git-start")
        for _ in range(1500):
            current = await client.get_thread(thread.thread_id)
            if current.latest_turn is not None and current.latest_turn.status == "completed":
                break
            if current.latest_turn is not None and current.latest_turn.status in {
                "failed",
                "interrupted",
            }:
                code = current.latest_turn.error.code if current.latest_turn.error else "none"
                first = bundle.requests[0].tools if bundle.requests else ()
                offered = sorted(tool.name for tool in first)
                raise AssertionError(f"Windows默认Git编码链失败：{code}；首步工具：{offered}")
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("Windows默认Git编码链未在期限内结束")
        replay = await client.replay_events(thread.thread_id, limit=100)
        assert CANARY not in replay.model_dump_json()
        assert len(bundle.requests) == 2
        offered = {tool.name for tool in bundle.requests[0].tools}
        assert {"git_diff", "host_command.host-shell"} <= offered, offered
        result = next(
            item.content
            for item in reversed(bundle.requests[-1].history)
            if isinstance(item.content, ToolResultContent)
        )
        assert result.outcome == "succeeded" and isinstance(result.output, dict)
        assert "[REDACTED]" in result.output["text"]
        await client.close()

    monkeypatch.setattr("harnessix.product_config.server.build_provider_bundle", build)
    monkeypatch.setattr("harnessix.product_config.server.run_stdio", drive)
    await run_product_stdio(
        config_path=path,
        profile_id=None,
        workspace=workspace,
        state_directory=state,
        git_executable=_git(),
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
        # 与用户运行`harnessix code`相同：Windows零配置提供逐条批准的PowerShell（W2），
        # 有通用命令时不套用编码流程视图，git_diff首步可用。
        zero_config_actions=True,
    )
    assert (state / "process-owner/process-leases.db").is_file()
    captures = list((state / "process-owner/runs").glob("*/stdout.bin"))
    # 每次Git读取是三个进程（仓库根、helper检查、读取本身）。main.py开局已有未提交改动，
    # 会话基线（ADR 0131）在首步前观察一次、Turn完成前只就main.py复核一次，加上git_diff共三次读取；
    # 首次读取另有一次换行设置探测（tools/git_line_endings），之后复用其结果。
    assert len(captures) == 3 * 3 + 1
    assert all(CANARY.encode() not in capture.read_bytes() for capture in captures)
    from harnessix.product_config.state_backup.operations import (
        backup_product_state,
        verify_product_backup,
    )
    from tests.product_config.windows_backup_diagnostics import install_backup_diagnostics

    install_backup_diagnostics(monkeypatch)

    try:
        manifest = await backup_product_state(state, tmp_path / "backup")
    except KernelError:
        import json

        from tests.product_config.windows_state_permissions import state_permission_facts

        print("WINDOWS_STATE_PERMISSION_FACTS=" + json.dumps(state_permission_facts(state)))
        raise
    assert any(item.path == "process-owner/process-leases.db" for item in manifest.files)
    verified = await verify_product_backup(state, tmp_path / "backup")
    assert verified == manifest
    from hashlib import sha256
    from uuid import uuid4

    from harnessix.product_config.state_backup.files import PrivateStateTree, write_new
    from harnessix.product_config.state_restore.operations import restore_product_state

    original_key = (state / "session-auth/key.v1").read_bytes()
    marker = b"post-backup-private-state"
    added = "workspace-transactions/blobs/" + sha256(marker).hexdigest()
    with PrivateStateTree(state) as tree:
        write_new(tree, added, marker)
    restore_id = uuid4()
    restored = await restore_product_state(
        state, tmp_path / "backup", restore_id=restore_id, confirm_backup_id=manifest.backup_id
    )
    assert restored.status == "restored" and restored.retained_previous_state
    assert not (state / added).exists()
    previous = state.parent / f".harnessix-restore-{restore_id}.previous"
    assert (previous / added).read_bytes() == marker
    assert (state / "session-auth/key.v1").read_bytes() == original_key
    assert await verify_product_backup(state, tmp_path / "backup") == manifest

    async def reopen(server: AgentProtocolServer, *_streams: object) -> None:
        client = AgentClient(InProcessAgentTransport(server))
        await client.initialize()
        threads = await client.list_threads(limit=10)
        assert len(threads.threads) == 1
        history = await client.replay_events(threads.threads[0].thread_id, limit=100)
        assert CANARY not in history.model_dump_json()
        assert len(bundle.requests) == 2  # 只恢复旧事实，不重放原Git或请求新模型。
        await client.close()

    monkeypatch.setattr("harnessix.product_config.server.run_stdio", reopen)
    await run_product_stdio(
        config_path=path,
        profile_id=None,
        workspace=workspace,
        state_directory=state,
        git_executable=_git(),
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
        # 重新打开须与首次启动使用同一Action配置；产品拒绝在同一状态上静默切换。
        zero_config_actions=True,
    )
    # 重新打开只恢复旧事实，不启动新的Git进程：进程记录与首次运行时相同。
    assert len(list((state / "process-owner/runs").iterdir())) == len(captures)


def _credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIMARY_API_KEY", CANARY)
    monkeypatch.setenv("BACKUP_API_KEY", "backup-secret")


async def test_product_server_starts_and_closes_on_eof_without_model_request(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    path = write_config(tmp_path / "config.json", config)
    output = io.BytesIO()

    await run_product_stdio(
        config_path=path,
        profile_id=None,
        workspace=workspace,
        state_directory=state,
        input_stream=io.BytesIO(),
        output_stream=output,
    )

    assert output.getvalue() == b""
    snapshot = load_product_config(path)
    assert isinstance(snapshot, ProductConfigSnapshot)
    with SQLiteProductRuntimeConfigStore(state / "product-config.db") as store:
        assert store.active() == (snapshot.config_sha256, "primary")
        assert [event.operation for event in store.config_events()] == ["loaded", "activated"]
        reports = store.action_recovery_reports()
        assert len(reports) == 1 and reports[0].scanned_routes == 0
        scans = store.action_recovery_scans()
        assert len(scans) == 1 and scans[0].owner_generation == 1
    assert CANARY not in (state / "product-config.db").read_bytes().decode("utf-8", errors="ignore")
    assert (state / "execution-plans.db").is_file()
    assert (state / "action-audit.db").is_file()
    assert (state / "workspace-transactions/transactions.db").is_file()
    assert (state / "workspace-leases.db").is_file()


async def test_product_server_action_config_activation_requires_exact_cas(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    path = write_config(tmp_path / "config.json", config)
    await run_product_stdio(
        config_path=path,
        profile_id=None,
        workspace=workspace,
        state_directory=state,
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
    )
    with SQLiteProductRuntimeConfigStore(state / "product-config.db") as store:
        previous = store.active_action()
    assert previous is not None

    action_path = tmp_path / "actions.json"
    action_path.write_bytes(
        canonical_product_action_config_bytes(
            build_product_action_config(workspace_patch_enabled=False)
        )
    )
    if os.name == "posix":
        action_path.chmod(0o600)
    changed = load_product_action_config(action_path)

    with pytest.raises(KernelError) as conflict:
        await run_product_stdio(
            config_path=path,
            action_config_path=action_path,
            profile_id=None,
            workspace=workspace,
            state_directory=state,
            input_stream=io.BytesIO(),
            output_stream=io.BytesIO(),
        )
    assert conflict.value.code == "product_action_config_conflict"
    with SQLiteProductRuntimeConfigStore(state / "product-config.db") as store:
        assert store.active_action() == previous

    await run_product_stdio(
        config_path=path,
        action_config_path=action_path,
        profile_id=None,
        workspace=workspace,
        state_directory=state,
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
        expected_active_action_sha256=previous,
    )
    with SQLiteProductRuntimeConfigStore(state / "product-config.db") as store:
        assert store.active_action() == changed.config_sha256


async def test_product_server_rejects_action_config_changed_after_preflight(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    path = write_config(tmp_path / "config.json", config)
    action_path = tmp_path / "actions.json"
    action_path.write_bytes(canonical_product_action_config_bytes(build_product_action_config()))
    if os.name == "posix":
        action_path.chmod(0o600)
    changed = product_action_config_snapshot(
        build_product_action_config(workspace_patch_enabled=False)
    )

    monkeypatch.setattr(
        "harnessix.product_config.server.load_product_action_config",
        lambda _path: changed,
    )
    with pytest.raises(KernelError) as error:
        await run_product_stdio(
            config_path=path,
            action_config_path=action_path,
            profile_id=None,
            workspace=workspace,
            state_directory=state,
            input_stream=io.BytesIO(),
            output_stream=io.BytesIO(),
        )

    assert error.value.code == "product_action_config_changed"
    assert not state.exists()


async def test_product_server_model_catalog_reflects_verified_workspace_patch(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("遵守公开接口与失败恢复约束。", encoding="utf-8")
    state = tmp_path / "state"
    path = write_config(tmp_path / "config.json", config)

    class TrackingBundle(FakeProvider):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

    bundle = TrackingBundle()

    async def build(*_args: object, **_kwargs: object) -> TrackingBundle:
        return bundle

    async def drive(
        server: AgentProtocolServer,
        _input_stream: object,
        _output_stream: object,
    ) -> None:
        client = AgentClient(InProcessAgentTransport(server))
        await client.initialize()
        thread = await client.create_thread(str(workspace), request_id="create-actions")
        await client.start_turn(thread.thread_id, "报告能力", request_id="start-actions")
        for _ in range(100):
            current = await client.get_thread(thread.thread_id)
            if current.latest_turn is not None and current.latest_turn.status == "completed":
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("默认产品Turn未在有界时间内完成")
        await client.close()

    monkeypatch.setattr("harnessix.product_config.server.build_provider_bundle", build)
    monkeypatch.setattr("harnessix.product_config.server.run_stdio", drive)
    await run_product_stdio(
        config_path=path,
        profile_id=None,
        workspace=workspace,
        state_directory=state,
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
    )

    assert len(bundle.requests) == 1
    assert bundle.requests[0].instructions is not None
    instructions = json.loads(bundle.requests[0].instructions)
    assert instructions["schema"] == "harnessix.instructions/v1"
    runtime_fragment = next(
        item for item in instructions["fragments"] if item["kind"] == "runtime_instruction"
    )
    # 产品默认开启正则检索与计划工具：指令为正则版本，计划说明是独立片段。
    assert runtime_fragment["source"] == _REGEX_CODING_INSTRUCTIONS_VERSION
    assert runtime_fragment["content"] == _coding_instructions(True, enable_regex_search=True)
    assert any(item["content"] == _PLANNING_INSTRUCTIONS for item in instructions["fragments"])
    assert any(
        item["source"] == "AGENTS.md" and item["content"] == "遵守公开接口与失败恢复约束。"
        for item in instructions["fragments"]
    )
    # 被问到身份时按配置回答（Beta Issue #17）：说明写出配置的模型名。
    (identity,) = [
        item for item in instructions["fragments"] if item["source"] == MODEL_IDENTITY_SOURCE
    ]
    assert f'"{config.profiles[0].model}"' in identity["content"]
    tool_names = {tool.name for tool in bundle.requests[0].tools}
    assert "update_plan" in tool_names
    if workspace_patch_supported(workspace):
        assert "apply_patch_batch" in tool_names
    else:
        assert "apply_patch_batch" not in tool_names


@pytest.mark.skipif(os.name != "posix", reason="固定Container Profile产品接线使用POSIX Owner")
async def test_product_server_catalog_includes_only_verified_process_profile(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    path = write_config(tmp_path / "config.json", config)
    engine = tmp_path / "docker"
    engine.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    engine.chmod(0o755)
    image = "registry.example/harnessix/tests@sha256:" + "a" * 64
    profile = build_product_process_profile(
        profile_id="unit-tests",
        version="2026.09.1",
        description="在固定容器中运行单元测试",
        container_engine=str(engine),
        image=image,
        program="/bin/true",
    )

    def runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[1] == "version":
            output = "28.3.2|28.3.2\n"
        elif argv[1] == "info":
            output = (
                '["name=seccomp"]\n'
                if argv[-1] == "{{json .SecurityOptions}}"
                else "[true,true,true,true]"
            )
        else:
            output = json.dumps(["sha256:" + "b" * 64, [image]]) + "\n"
        return subprocess.CompletedProcess(argv, 0, output, "")

    def probe(profile, supervisor, secrets, *, snapshot_root=None):
        return probe_product_process_profile(
            profile,
            supervisor,
            secrets,
            snapshot_root=snapshot_root,
            probe_runner=runner,
        )

    class TrackingBundle(FakeProvider):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

    bundle = TrackingBundle()

    async def build(*_args: object, **_kwargs: object) -> TrackingBundle:
        return bundle

    async def drive(
        server: AgentProtocolServer,
        _input_stream: object,
        _output_stream: object,
    ) -> None:
        client = AgentClient(InProcessAgentTransport(server))
        await client.initialize()
        thread = await client.create_thread(str(workspace), request_id="create-process")
        await client.start_turn(thread.thread_id, "报告能力", request_id="start-process")
        for _ in range(100):
            current = await client.get_thread(thread.thread_id)
            if current.latest_turn is not None and current.latest_turn.status == "completed":
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("默认产品Turn未在有界时间内完成")
        await client.close()

    monkeypatch.setattr("harnessix.product_config.server.build_provider_bundle", build)
    monkeypatch.setattr("harnessix.product_config.server.run_stdio", drive)
    monkeypatch.setattr(
        "harnessix.product_config.action_runtime.probe_product_process_profile",
        probe,
    )
    await run_product_stdio(
        config_path=path,
        profile_id=None,
        workspace=workspace,
        state_directory=state,
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
        action_config=build_product_action_config(process_profiles=(profile,)),
    )

    tool_names = {tool.name for tool in bundle.requests[0].tools}
    assert {"apply_patch_batch", "run_profile.unit-tests"} <= tool_names
    assert (state / "process-owner/process-leases.db").is_file()


@pytest.mark.parametrize("source_drift", [False, True])
async def test_product_server_sdk_approves_review_and_applies_workspace_patch(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
    source_drift: bool,
) -> None:
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("old\n", encoding="utf-8")
    state = tmp_path / "state"
    path = write_config(tmp_path / "config.json", config)
    read = [
        ResponseStarted(response_id="read-before-patch-response"),
        ToolCallCompleted(
            call_id="read-before-patch-call",
            tool="read_file",
            arguments={"path": "app.py"},
        ),
        ResponseCompleted(finish_reason="tool_calls"),
    ]

    class TrackingBundle(ScriptedProvider):
        async def stream(
            self, request: ModelRequest, cancel: CancelToken
        ) -> AsyncGenerator[ProviderEvent, None]:
            if request.step == 2:
                result = next(
                    item.content
                    for item in reversed(request.history)
                    if isinstance(item.content, ToolResultContent)
                )
                assert result.outcome == "succeeded" and isinstance(result.output, dict)
                assert result.output["digest_status"] == "complete"
                digest = result.output["content_sha256"]
                assert isinstance(digest, str) and digest != result.output["revision"]
                # 修改前置条件只能来自真实默认读工具结果，不在Provider夹具中预埋SHA答案。
                action = (
                    ResponseStarted(response_id="patch-response"),
                    ToolCallCompleted(
                        call_id="patch-call",
                        tool="apply_patch_batch",
                        arguments={
                            "files": [
                                {
                                    "operation": "replace",
                                    "path": "app.py",
                                    "expected_sha256": digest,
                                    "content": "new\n",
                                    "mode": 0o644,
                                }
                            ]
                        },
                    ),
                    ResponseCompleted(finish_reason="tool_calls"),
                )
                self.steps = (self.steps[0], action, self.steps[2])
            async for event in super().stream(request, cancel):
                yield event

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

    bundle = TrackingBundle([read, (), answer("修改完成")])

    async def build(*_args: object, **_kwargs: object) -> TrackingBundle:
        return bundle

    async def drive(
        server: AgentProtocolServer,
        _input_stream: object,
        _output_stream: object,
    ) -> None:
        client = AgentClient(InProcessAgentTransport(server))
        await client.initialize()
        thread = await client.create_thread(str(workspace), request_id="create-patch")
        accepted = await client.start_turn(
            thread.thread_id,
            "修改 app.py",
            request_id="start-patch",
        )
        approval = None
        for _ in range(100):
            replay = await client.replay_events(thread.thread_id, limit=256)
            for event in replay.events:
                item = getattr(event.data, "item", None)
                content = getattr(item, "content", None)
                if getattr(content, "kind", None) == "approval_request":
                    approval = content
                    break
            if approval is not None:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("默认产品Patch未进入审批")
        assert approval.approval_type == "patch_batch"
        assert approval.diff_artifact is not None and approval.diff_artifact.complete
        page = await client.read_artifact(
            thread.thread_id,
            approval.diff_artifact.artifact_id,
            limit=200,
        )
        assert "app.py" in page.text and "old" in page.text and "new" in page.text
        if source_drift:
            target.write_bytes(b"external\n")
        await client.respond_approval(
            ApprovalRespondParams(
                request_id="approve-patch",
                thread_id=thread.thread_id,
                turn_id=accepted.turn_id,
                approval_id=approval.approval_id,
                fingerprint=approval.request_fingerprint,
                decision=PublicApprovalDecision(outcome="approved", actor="sdk-reviewer"),
            )
        )
        for _ in range(100):
            current = await client.get_thread(thread.thread_id)
            if current.latest_turn is not None and current.latest_turn.status in {
                "completed",
                "failed",
                "interrupted",
            }:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("默认产品Patch未在批准后完成")
        assert current.latest_turn is not None
        # 批准后来源被外部改写：计划以确定的失败结束（未执行），本轮继续并正常完成。
        assert current.latest_turn.status == "completed"
        if source_drift:
            replay = await client.replay_events(thread.thread_id, limit=256)
            failures = [
                content.error.code
                for event in replay.events
                if getattr(
                    content := getattr(getattr(event.data, "item", None), "content", None),
                    "kind",
                    None,
                )
                == "tool_result"
                and content.error is not None
            ]
            assert "execution_plan_stale" in failures
        await client.close()

    monkeypatch.setattr("harnessix.product_config.server.build_provider_bundle", build)
    monkeypatch.setattr("harnessix.product_config.server.run_stdio", drive)
    await run_product_stdio(
        config_path=path,
        profile_id=None,
        workspace=workspace,
        state_directory=state,
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
    )

    assert target.read_bytes() == (b"external\n" if source_drift else b"new\n")
    assert len(bundle.requests) == 3


async def test_product_server_advertises_default_scoped_artifact_reader(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    path = write_config(tmp_path / "config.json", config)
    initialize = {
        "jsonrpc": "2.0",
        "id": "initialize-artifacts",
        "method": "initialize",
        "params": {
            "protocolVersion": "2.0",
            "clientInfo": {"name": "product-artifact-test", "version": "1"},
            "clientInstanceId": str(uuid4()),
        },
    }
    initialized = {
        "jsonrpc": "2.0",
        "method": "notifications/initialized",
        "params": {},
    }
    read_missing_artifact = {
        "jsonrpc": "2.0",
        "id": "read-missing-artifact",
        "method": "artifact/read",
        "params": {
            "threadId": str(uuid4()),
            "artifactId": str(uuid4()),
            "offset": 0,
            "limit": 1,
        },
    }
    source = io.BytesIO(
        (json.dumps(initialize, separators=(",", ":")) + "\n").encode()
        + (json.dumps(initialized, separators=(",", ":")) + "\n").encode()
        + (json.dumps(read_missing_artifact, separators=(",", ":")) + "\n").encode()
    )
    output = io.BytesIO()

    await run_product_stdio(
        config_path=path,
        profile_id=None,
        workspace=workspace,
        state_directory=state,
        input_stream=source,
        output_stream=output,
    )

    messages = [json.loads(line) for line in output.getvalue().splitlines()]
    assert len(messages) == 2
    assert messages[0]["result"]["protocolVersion"] == "2.0"
    capabilities = messages[0]["result"]["capabilities"]
    assert capabilities["artifactPages"] is True
    assert "artifact/read" in capabilities["methods"]
    assert messages[1]["id"] == "read-missing-artifact"
    assert messages[1]["error"]["data"]["code"] == "thread_not_found"


async def test_provider_construction_failure_does_not_activate_config(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    path = write_config(tmp_path / "config.json", config)

    async def fail_build(*_args: object, **_kwargs: object) -> None:
        raise KernelError("product_provider_unavailable", "Provider构造失败")

    monkeypatch.setattr("harnessix.product_config.server.build_provider_bundle", fail_build)
    with pytest.raises(KernelError) as error:
        await run_product_stdio(
            config_path=path,
            profile_id=None,
            workspace=workspace,
            state_directory=state,
            input_stream=io.BytesIO(),
            output_stream=io.BytesIO(),
        )
    assert error.value.code == "product_provider_unavailable"
    with SQLiteProductConfigStore(state / "product-config.db") as store:
        assert store.active() is None
        assert [event.operation for event in store.config_events()] == ["loaded"]


async def test_session_initialization_failure_never_constructs_provider_bundle(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    path = write_config(tmp_path / "config.json", config)

    class TrackingBundle:
        def __init__(self) -> None:
            self.closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: object) -> None:
            self.closed = True

    bundle = TrackingBundle()

    constructed = []

    async def build(*_args: object, **_kwargs: object):
        constructed.append(bundle)
        return bundle

    async def fail_initialize(_store: SQLiteSessionStore) -> None:
        raise KernelError("storage_unavailable", "Session初始化失败")

    monkeypatch.setattr("harnessix.product_config.server.build_provider_bundle", build)
    monkeypatch.setattr(SQLiteSessionStore, "initialize", fail_initialize)
    with pytest.raises(KernelError) as error:
        await run_product_stdio(
            config_path=path,
            profile_id=None,
            workspace=workspace,
            state_directory=state,
            input_stream=io.BytesIO(),
            output_stream=io.BytesIO(),
        )
    assert error.value.code == "storage_unavailable"
    assert not constructed and not bundle.closed  # Session失效先于Provider构造。
    with SQLiteProductConfigStore(state / "product-config.db") as store:
        assert store.active() is None


async def test_runtime_owner_conflict_does_not_activate_or_open_protocol(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    path = write_config(tmp_path / "config.json", config)
    state.mkdir(mode=0o700)
    with protected() as scope:
        async with open_product_session_binding(state, scope) as binding:
            sessions = SQLiteSessionStore(state / "sessions.db", publication=binding)
            await sessions.initialize()
            output = io.BytesIO()

            async with sessions.runtime_owner():
                with pytest.raises(KernelError) as error:
                    await run_product_stdio(
                        config_path=path,
                        profile_id=None,
                        workspace=workspace,
                        state_directory=state,
                        input_stream=io.BytesIO(),
                        output_stream=output,
                    )
    assert error.value.code == "runtime_busy"
    assert output.getvalue() == b""
    with SQLiteProductConfigStore(state / "product-config.db") as store:
        assert store.active() is None
        assert [event.operation for event in store.config_events()] == ["loaded"]


async def test_product_server_rejects_configuration_inside_workspace(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = write_config(workspace / "config.json", config)
    with pytest.raises(KernelError) as error:
        await run_product_stdio(
            config_path=path,
            profile_id=None,
            workspace=workspace,
            state_directory=tmp_path / "state",
            input_stream=io.BytesIO(),
            output_stream=io.BytesIO(),
        )
    assert error.value.code == "product_config_overlap"
    assert not (tmp_path / "state").exists()

    outside = write_config(tmp_path / "outside.json", config)
    nested_state = workspace / "state"
    with pytest.raises(KernelError) as error:
        await run_product_stdio(
            config_path=outside,
            profile_id=None,
            workspace=workspace,
            state_directory=nested_state,
            input_stream=io.BytesIO(),
            output_stream=io.BytesIO(),
        )
    assert error.value.code == "product_state_overlap"
    assert not nested_state.exists()


async def test_fixed_workspace_rejects_other_thread_roots(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    other = tmp_path / "other"
    workspace.mkdir()
    other.mkdir()
    store = SQLiteSessionStore(tmp_path / "sessions.db")
    async with AgentRuntime(store, FakeProvider()) as runtime:
        service = AgentApplicationService(
            runtime,
            store,
            SQLiteProtocolRequestStore(store.path),
            workspace=workspace,
        )
        client = AgentClient(InProcessAgentTransport(AgentProtocolServer(service)))
        await client.initialize()
        created = await client.create_thread(str(workspace), request_id="configured")
        assert created.workspace == str(workspace.resolve())
        if os.name == "nt":
            alias = await client.create_thread(
                str(workspace.resolve()).swapcase(), request_id="configured-case-alias"
            )
            assert Path(alias.workspace) == workspace.resolve()
        with pytest.raises(AgentSDKError) as error:
            await client.create_thread(str(other), request_id="other")
        assert error.value.code == "workspace_not_configured"
        with pytest.raises(AgentSDKError) as error:
            await client.create_thread(str(tmp_path / "missing"), request_id="missing")
        assert error.value.code == "workspace_not_configured"
        await client.close()


def test_config_diagnose_and_migrate_commands_emit_bounded_json(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _credentials(monkeypatch)
    path = write_config(tmp_path / "config.json", config)
    state = tmp_path / "diagnostic.db"
    with pytest.raises(SystemExit) as completed:
        config_main(["diagnose", "--config", str(path), "--state-database", str(state)])
    assert completed.value.code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ready"] is True
    assert CANARY not in json.dumps(report)

    source = legacy_body(config)
    legacy = tmp_path / "legacy.json"
    legacy.write_bytes(source)
    legacy.chmod(0o600)

    config_main(
        [
            "migrate",
            "--config",
            str(legacy),
            "--expected-source-sha256",
            hashlib.sha256(source).hexdigest(),
            "--state-database",
            str(tmp_path / "migration.db"),
        ]
    )
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["changed"] is True
    assert CANARY not in json.dumps(receipt)


def test_config_cli_redacts_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(_path: str) -> None:
        raise RuntimeError(CANARY)

    monkeypatch.setattr("harnessix.product_config.cli.load_product_config", fail)
    with pytest.raises(SystemExit) as failure:
        config_main(["diagnose", "--config", "/missing"])
    assert failure.value.code == 2
    captured = capsys.readouterr()
    error = json.loads(captured.err)
    assert error == {
        "code": "product_internal_failure",
        "message": "产品配置操作发生内部错误",
        "retryable": False,
    }
    assert CANARY not in captured.err and captured.out == ""


def test_profile_chain_shares_the_smallest_declared_context_window() -> None:
    from harnessix.product_config.contracts import ModelProfile
    from harnessix.product_config.server import _chain_context_window

    def profile(profile_id: str, window: int | None) -> ModelProfile:
        return ModelProfile(
            profile_id=profile_id,
            provider_id="primary",
            model="local-model",
            context_window_tokens=window,
        )

    assert _chain_context_window([profile("a", 262_144), profile("b", 131_072)]) == 131_072
    # 任一Fallback未声明窗口时，整条链沿用固定上限，不按较大窗口放宽。
    assert _chain_context_window([profile("a", 262_144), profile("b", None)]) is None


async def _served_context_options(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
    *,
    action_config: Path | None = None,
) -> tuple[dict[str, object], ProductAgentContext]:
    """启动产品Server并截获Context装配参数与结果；协议循环不运行。"""
    from harnessix.product_config import server

    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = write_config(tmp_path / "config.json", config)
    captured: dict[str, object] = {}
    built: list[ProductAgentContext] = []
    real_build = server.build_product_agent_context

    def build(*args, **kwargs) -> ProductAgentContext:
        captured.update(kwargs)
        built.append(real_build(*args, **kwargs))
        return built[-1]

    async def idle(*_args: object) -> None:
        return None

    monkeypatch.setattr(server, "build_product_agent_context", build)
    monkeypatch.setattr(server, "run_stdio", idle)
    await run_product_stdio(
        config_path=path,
        action_config_path=action_config,
        profile_id=None,
        workspace=workspace,
        state_directory=tmp_path / "state",
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
    )
    (context,) = built
    return captured, context


@pytest.mark.parametrize(
    ("configured", "trigger", "target"),
    [(None, 393_216, 196_608), ("third_window", 262_144, 131_072)],
)
async def test_product_server_compacts_declared_windows_at_the_configured_point(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
    configured: str | None,
    trigger: int,
    target: int,
) -> None:
    """产品默认在声明窗口一半处压缩、压到四分之一；配置third_window时在三分之一处、压到六分之一。"""
    windowed = config.model_copy(
        update={
            "profiles": tuple(
                profile.model_copy(update={"context_window_tokens": 262_144})
                for profile in config.profiles
            ),
            **({"compaction": configured} if configured is not None else {}),
        }
    )
    options, context = await _served_context_options(
        tmp_path, ProductConfigV2.model_validate_json(windowed.model_dump_json()), monkeypatch
    )
    assert options["context_compaction"] == (configured or "half_window")
    assert context.compaction.trigger_history_tokens == trigger
    assert context.compaction.policy.target_history_tokens == target


async def _served_runtime_options(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
    *,
    unattended: bool = False,
) -> dict[str, object]:
    """启动产品Server并截获AgentRuntime的装配参数；协议循环不运行。"""
    from harnessix.product_config import server

    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = write_config(tmp_path / "config.json", config)
    captured: dict[str, object] = {}
    real_runtime = server.AgentRuntime

    def runtime(*args, **kwargs):
        captured.update(kwargs)
        return real_runtime(*args, **kwargs)

    async def idle(*_args: object) -> None:
        return None

    monkeypatch.setattr(server, "AgentRuntime", runtime)
    monkeypatch.setattr(server, "run_stdio", idle)
    await run_product_stdio(
        config_path=path,
        action_config_path=None,
        profile_id=None,
        workspace=workspace,
        state_directory=tmp_path / "state",
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
        unattended=unattended,
    )
    return captured


@pytest.mark.parametrize("unattended", [False, True])
async def test_only_unattended_product_servers_tell_the_model_its_limits(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
    unattended: bool,
) -> None:
    """`harnessix exec`到时限直接中止、没有最终答复：只有它在Turn开头告知上限（ADR 0180）。

    终端界面的时限由运行时间检查点负责、用户在场，不告知；是否有稳定前缀不影响这一项。
    """
    options = await _served_runtime_options(tmp_path, config, monkeypatch, unattended=unattended)
    assert options["limits_notice"] is unattended
    assert options["history_notes"] is False


@pytest.mark.parametrize("unattended", [False, True])
async def test_an_unattended_turn_starts_with_the_limits_the_client_set(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
    unattended: bool,
) -> None:
    """真实产品Server：`harnessix exec`传入的时限与调用上限在首个模型请求之前告知模型（ADR 0180）。

    说明在公开事件里是Harnessix发出的用户消息，不算操作者输入；交互的Server（终端界面）不写。
    """
    _credentials(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = write_config(tmp_path / "config.json", config)

    class Bundle(ScriptedProvider):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

    # 没有改动就作答时，完成守卫可能再问一次：多备一步，两种模式都能正常结束。
    bundle = Bundle([answer("完成"), answer("没有需要修改的内容，已完成")])
    public_user_messages: list[tuple[str | None, str]] = []

    async def build(*_args: object, **_kwargs: object) -> Bundle:
        return bundle

    async def drive(server: AgentProtocolServer, _input: object, _output: object) -> None:
        client = AgentClient(InProcessAgentTransport(server))
        await client.initialize()
        thread = await client.create_thread(str(workspace), request_id="create-limits")
        budget = PublicBudget(
            max_steps=300,
            max_tokens=6_000_000,
            timeout_seconds=7200.0,
            max_output_chars=65_536,
            max_tool_calls_per_step=32,
        )
        await client.start_turn(
            thread.thread_id, "实现需求", request_id="start-limits", budget=budget
        )
        for _ in range(200):
            current = await client.get_thread(thread.thread_id)
            if current.latest_turn is not None and current.latest_turn.status == "completed":
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("Turn未完成")
        replayed = await client.replay_events(thread.thread_id, limit=256)
        for event in replayed.events:
            content = getattr(getattr(event.data, "item", None), "content", None)
            if getattr(content, "kind", None) == "user_message":
                public_user_messages.append((content.origin, content.text))
        await client.close()

    monkeypatch.setattr("harnessix.product_config.server.build_provider_bundle", build)
    monkeypatch.setattr("harnessix.product_config.server.run_stdio", drive)
    await run_product_stdio(
        config_path=path,
        profile_id=None,
        workspace=workspace,
        state_directory=tmp_path / "state",
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
        unattended=unattended,
    )

    requests = bundle.requests
    texts = [
        item.content.text
        for item in requests[0].history
        if getattr(item.content, "kind", None) == "user_message"
    ]
    notice = (
        "[Harnessix host notice] This run has fixed limits: about 120 minutes "
        "and 300 model calls (a token budget also applies). When a limit is reached the run is "
        "cut off at once and ends as failed, without a final answer. Have your work in place and "
        "give your final answer before then. Later notices will tell you how much is left."
    )
    # 首个请求：操作者的任务之后紧跟上限说明（无人值守）；交互的Server只有任务本身。
    assert texts == (["实现需求", notice] if unattended else ["实现需求"])
    # 之后的请求里说明仍只有这一条；公开事件里它是Harnessix发出的，不是操作者输入。
    later = [item.content.text for item in requests[-1].history if hasattr(item.content, "text")]
    assert later.count(notice) == (1 if unattended else 0)
    assert ("user", "实现需求") in public_user_messages
    assert (("harnessix", notice) in public_user_messages) is unattended
    assert ("user", notice) not in public_user_messages


@pytest.mark.parametrize("stable_prefix", [False, True])
async def test_product_server_keeps_requests_append_only_for_stable_prefix_providers(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
    stable_prefix: bool,
) -> None:
    """靠服务端前缀缓存的Provider：宿主说明落为历史Item（ADR 0132）；其余Provider沿用逐请求说明。"""
    providers = tuple(
        provider.model_copy(update={"stable_prompt_prefix": stable_prefix})
        for provider in config.providers
    )
    options = await _served_runtime_options(
        tmp_path,
        ProductConfigV2.model_validate_json(
            config.model_copy(update={"providers": providers}).model_dump_json()
        ),
        monkeypatch,
    )
    assert options["history_notes"] is stable_prefix


@pytest.mark.parametrize("window", [None, 262_144])
async def test_product_server_calibrates_compaction_only_for_declared_windows(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
    window: int | None,
) -> None:
    """声明了模型窗口才把真实Token口径交给Runtime校准压缩点；未声明时沿用固定上限、不校准。"""
    profiles = tuple(
        profile.model_copy(update={"context_window_tokens": window}) for profile in config.profiles
    )
    options = await _served_runtime_options(
        tmp_path,
        ProductConfigV2.model_validate_json(
            config.model_copy(update={"profiles": profiles}).model_dump_json()
        ),
        monkeypatch,
    )
    calibration = options["compaction_window"]
    if window is None:
        assert calibration is None
    else:
        assert calibration.window_tokens == window and calibration.trigger_divisor == 2
        assert calibration.max_input_bytes == 786_432


def test_native_command_backends_select_instructions_that_match_them() -> None:
    """只按实际验证通过的原生命令后端选择指令；外部边界从不得到本机沙箱指令。"""
    from harnessix.product_config.native_process import native_tool_name
    from harnessix.product_config.server import _native_instructions
    from tests.product_config.test_native_process_profile import native_profile

    profiles = {
        backend: native_profile(profile_id=backend.replace("_", "-"), backend=backend)
        for backend in ("external_boundary", "seatbelt", "bubblewrap", "host")
    }

    def select(*verified_backends: str) -> str | None:
        verified = {native_tool_name(profiles[backend]) for backend in verified_backends}
        return _native_instructions(verified | {"exec_command.container"}, tuple(profiles.values()))

    assert select() is None  # 只有容器命令：沿用通用执行指令
    assert select("external_boundary") == "external_boundary"
    for local in ("seatbelt", "bubblewrap", "host"):
        assert select(local) == "native"
        assert select(local, "external_boundary") == "native"
    assert _native_instructions(set(), ()) is None


@pytest.mark.skipif(os.name != "posix", reason="外部边界只支持POSIX Process Owner")
@pytest.mark.parametrize("asserted", [True, False])
async def test_product_server_gives_external_boundary_commands_their_own_instructions(
    tmp_path: Path,
    config: ProductConfigV2,
    monkeypatch: pytest.MonkeyPatch,
    asserted: bool,
) -> None:
    """外部边界命令经环境断言验证后才可用，此时系统指令换成外部边界版本；未断言时没有命令工具。"""
    from harnessix.product_config.native_process import EXTERNAL_BOUNDARY_ENVIRONMENT
    from tests.product_config.test_native_process_profile import native_profile

    if asserted:
        monkeypatch.setenv(EXTERNAL_BOUNDARY_ENVIRONMENT, "1")
    else:
        monkeypatch.delenv(EXTERNAL_BOUNDARY_ENVIRONMENT, raising=False)
    action_path = tmp_path / "actions.json"
    action_path.write_bytes(
        canonical_product_action_config_bytes(
            build_product_action_config(native_process_profiles=(native_profile(),))
        )
    )
    action_path.chmod(0o600)
    options, context = await _served_context_options(
        tmp_path, config, monkeypatch, action_config=action_path
    )
    assert options["generic_execution"] is asserted
    assert options["external_boundary_execution"] is asserted
    assert options["native_execution"] is False
    prepared = await context.context.prepare(
        ContextBuildInput(
            thread_id=uuid4(), turn_id=uuid4(), model_step=1, workspace=str(tmp_path / "workspace")
        ),
        CancelToken(),
    )
    sources = {
        item["source"]
        for item in json.loads(prepared.instructions or "")["fragments"]
        if item["kind"] == "runtime_instruction"
    }
    external_source = "harnessix.external-boundary-execution-instructions/v4"
    if asserted:
        assert external_source in sources and "harnessix.working-habits/v3" in sources
        assert not any(
            "generic-execution" in item or "native-execution" in item for item in sources
        )
    else:
        assert external_source not in sources and _REGEX_CODING_INSTRUCTIONS_VERSION in sources
