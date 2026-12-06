from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, PolicyDecisionKind, RiskLevel
from harnessix.execution.contracts import (
    ExecutionIntent,
    ExecutionPlanV2,
    ExecutionPolicyBinding,
    SandboxBindingV2,
    SecretVersionBinding,
)
from harnessix.execution.planner import (
    build_capability_evidence_v2,
    build_execution_plan_v2,
)
from harnessix.execution.store import SQLiteExecutionPlanStore
from harnessix.sandbox.capabilities import probe_container_engine
from harnessix.sandbox.container import ContainerCommandBuilder
from harnessix.sandbox.contracts import (
    ContainerSandboxProfile,
    NetworkDestination,
    NetworkPolicy,
    NetworkPolicySnapshot,
    container_sandbox_profile_digest,
    network_policy_snapshot_digest,
)
from harnessix.sandbox.network import resolve_network_policy
from harnessix.sandbox.planner import build_container_command, build_container_sandbox_profile
from harnessix.secrets.provider import (
    EnvironmentSecretProvider,
    EnvironmentSecretSource,
    resolve_secret_environment,
)
from harnessix.workspace.contracts import WorkspaceResourceRequest
from harnessix.workspace.snapshot import capture_workspace_snapshot

IMAGE = "sha256:" + "a" * 64


def _runner(argv, timeout):
    assert timeout == 15.0
    assert argv[1] in {"version", "info"}
    if argv[1] == "version":
        output = "28.3.2|28.3.2\n"
    elif argv[-1] == "{{json .SecurityOptions}}":
        output = '["name=seccomp"]\n'
    else:
        output = "[true,true,true,true]"
    return subprocess.CompletedProcess(argv, 0, output, "")


def _inspect(argv, timeout):
    completed = _runner(argv, timeout)
    return subprocess.CompletedProcess(argv, completed.returncode, completed.stdout.encode(), b"")


def _limited_network_profile() -> ContainerSandboxProfile:
    """手工构造一份`limited`模式的Profile。

    规划函数不再生成选择性模式的快照与Profile，但两份合同仍接受这种写法，
    所以运行时必须自己拒绝它。合同要求选择性Profile带出口网关摘要，这里给一个固定值。
    """
    policy = NetworkPolicy(
        mode="limited",
        destinations=(
            NetworkDestination(kind="cidr", value="8.8.8.0/24", protocol="https", ports=(443,)),
        ),
    )
    network = NetworkPolicySnapshot(
        policy=policy,
        digest=network_policy_snapshot_digest(NetworkPolicySnapshot.model_construct(policy=policy)),
    )
    candidate = ContainerSandboxProfile.model_construct(
        image=IMAGE, workspace_mode="read_write", network=network, egress_gateway_digest="e" * 64
    )
    return ContainerSandboxProfile(
        image=IMAGE,
        workspace_mode="read_write",
        network=network,
        egress_gateway_digest="e" * 64,
        digest=container_sandbox_profile_digest(candidate),
    )


def _fixtures(root: Path, profile: ContainerSandboxProfile | None = None):
    engine = Path(sys.executable)
    probe = probe_container_engine(engine, engine="docker", runner=_runner)
    if profile is None:
        profile = build_container_sandbox_profile(
            image=IMAGE,
            workspace_mode="read_write",
            network=resolve_network_policy(NetworkPolicy(mode="none")),
        )
    mode = profile.network.policy.mode
    snapshot = capture_workspace_snapshot(
        root,
        resources=(
            WorkspaceResourceRequest(path=".", access="write"),
            WorkspaceResourceRequest(path="main.py", access="write"),
        ),
    )
    capabilities = build_capability_evidence_v2(
        platform=snapshot.platform,
        provider="docker",
        provider_version=probe.server_version,
        sandbox_levels=("container_strong",),
        network_modes=(mode,),
        supports_pty=False,
        supports_background=True,
        supports_process_tree=True,
        provider_evidence_digest=probe.digest,
    )
    sandbox = SandboxBindingV2(
        level="container_strong",
        backend="docker",
        backend_version=probe.server_version,
        network=mode,
        capability_digest=capabilities.evidence_digest,
        profile_digest=profile.digest,
    )
    command = build_container_command(("python", "-V"), profile_digest=profile.digest)
    intent = ExecutionIntent(
        source="builtin",
        source_id="harnessix",
        tool="sandbox.process",
        tool_version="v1",
        tool_fingerprint="b" * 64,
        arguments=command.model_dump(mode="json", warnings="error"),
        effect_class=EffectClass.NON_IDEMPOTENT_WRITE,
        risk_level=RiskLevel.HIGH,
        idempotency_key="turn/call",
    )
    policy_binding = ExecutionPolicyBinding(
        version="sandbox/v1",
        decision=PolicyDecisionKind.ALLOW,
        policy_id="container.default",
        reason_code="container_isolated",
    )
    secret_bindings = (SecretVersionBinding(name="registry", version="7", target="TOKEN"),)
    plan = build_execution_plan_v2(
        intent,
        snapshot,
        environment={"LANG": "C"},
        secrets=secret_bindings,
        sandbox=sandbox,
        policy=policy_binding,
        capabilities=capabilities,
    )
    return engine, probe, profile, command, plan


def test_container_argv_is_fixed_and_never_contains_secret_value(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("before", encoding="utf-8")
    engine, probe, profile, command, plan = _fixtures(tmp_path)
    provider = EnvironmentSecretProvider(
        (EnvironmentSecretSource("registry", "7", "HOST_TOKEN"),),
        environment={"HOST_TOKEN": "secret-canary-value"},
    )
    with resolve_secret_environment(
        plan.secrets, provider, platform=plan.workspace.platform
    ) as secret:
        launch = ContainerCommandBuilder(engine, probe, inspect_runner=_inspect).prepare(
            plan,
            None,
            profile,
            workspace=tmp_path,
            command=command,
            environment={"LANG": "C"},
            secrets=secret,
        )
        assert launch.materialize_environment()["TOKEN"] == "secret-canary-value"
        assert launch.redaction_values() == (b"secret-canary-value",)
    joined = "\0".join(launch.argv)
    assert "secret-canary-value" not in joined
    assert "secret-canary-value" not in repr(launch)
    with pytest.raises(KernelError) as closed:
        launch.materialize_environment()
    assert closed.value.code == "secret_scope_closed"
    for required in (
        "--read-only",
        "--cap-drop",
        "ALL",
        "no-new-privileges",
        "--pids-limit",
        "--memory",
        "--cpus",
        "--network",
        "none",
        "--pull",
        "never",
    ):
        assert required in launch.argv
    assert launch.argv[-4:] == ("--entrypoint", "python", profile.image, "-V")


def test_container_rechecks_workspace_environment_profile_and_approval(tmp_path: Path) -> None:
    target = tmp_path / "main.py"
    target.write_text("before", encoding="utf-8")
    engine, probe, profile, command, plan = _fixtures(tmp_path)
    provider = EnvironmentSecretProvider(
        (EnvironmentSecretSource("registry", "7", "HOST_TOKEN"),),
        environment={"HOST_TOKEN": "secret-canary-value"},
    )
    with resolve_secret_environment(
        plan.secrets, provider, platform=plan.workspace.platform
    ) as secret:
        changed_command = build_container_command(("python", "-VV"), profile_digest=profile.digest)
        with pytest.raises(KernelError) as changed:
            ContainerCommandBuilder(engine, probe, inspect_runner=_inspect).prepare(
                plan,
                None,
                profile,
                workspace=tmp_path,
                command=changed_command,
                environment={"LANG": "C"},
                secrets=secret,
            )
        assert changed.value.code == "sandbox_capability_mismatch"

        with pytest.raises(KernelError) as environment:
            ContainerCommandBuilder(engine, probe, inspect_runner=_inspect).prepare(
                plan,
                None,
                profile,
                workspace=tmp_path,
                command=command,
                environment={"LANG": "en_US.UTF-8"},
                secrets=secret,
            )
        assert environment.value.code == "execution_plan_stale"

        target.write_text("after", encoding="utf-8")
        with pytest.raises(KernelError) as workspace:
            ContainerCommandBuilder(engine, probe, inspect_runner=_inspect).prepare(
                plan,
                None,
                profile,
                workspace=tmp_path,
                command=command,
                environment={"LANG": "C"},
                secrets=secret,
            )
        assert workspace.value.code == "execution_plan_stale"


def test_selective_network_profile_is_refused_before_launch(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("before", encoding="utf-8")
    engine, probe, profile, command, plan = _fixtures(tmp_path, _limited_network_profile())
    provider = EnvironmentSecretProvider(
        (EnvironmentSecretSource("registry", "7", "HOST_TOKEN"),),
        environment={"HOST_TOKEN": "secret-canary-value"},
    )
    with resolve_secret_environment(
        plan.secrets, provider, platform=plan.workspace.platform
    ) as secret:
        with pytest.raises(KernelError) as refused:
            ContainerCommandBuilder(engine, probe, inspect_runner=_inspect).prepare(
                plan,
                None,
                profile,
                workspace=tmp_path,
                command=command,
                environment={"LANG": "C"},
                secrets=secret,
            )
    assert refused.value.code == "network_policy_unenforceable"


def test_profile_planner_refuses_a_selective_network_snapshot() -> None:
    with pytest.raises(KernelError) as refused:
        build_container_sandbox_profile(
            image=IMAGE,
            workspace_mode="read_write",
            network=_limited_network_profile().network,
        )
    assert refused.value.code == "sandbox_profile_invalid"


def test_profile_digest_still_covers_the_empty_gateway_field() -> None:
    # Profile摘要进入已批准的计划；摘要载荷里的`egress_gateway_digest: null`不能丢。
    network = resolve_network_policy(NetworkPolicy(mode="none"))
    image = "registry.example/harnessix/tests@sha256:" + "a" * 64

    plain = build_container_sandbox_profile(
        image=image, workspace_mode="read_write", network=network
    )
    extended = build_container_sandbox_profile(
        image=image,
        workspace_mode="snapshot",
        network=network,
        task_dependencies=True,
        workspace_path="/testbed",
        environment=(("LANG", "C.UTF-8"),),
    )

    assert plain.egress_gateway_digest is None
    assert plain.digest == "284fb223b03cd33b8cd24a2ad2888fbf8654e25750ff478a79ea29854ee3bf09"
    assert extended.digest == "3bf5bac8f86175c178e480042aeb57fd809befae0c500ce243fb55001aba5f07"


def test_execution_plan_v2_round_trips_through_durable_store(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "main.py").write_text("before", encoding="utf-8")
    _, _, _, _, plan = _fixtures(workspace)
    database = tmp_path / "private/execution.db"
    with SQLiteExecutionPlanStore(database) as store:
        store.save_plan(plan)
    with SQLiteExecutionPlanStore(database) as reopened:
        loaded = reopened.load_plan(plan.plan_id)
    assert isinstance(loaded, ExecutionPlanV2)
    assert loaded == plan
