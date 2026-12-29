"""启动前的检查：每一项都指出原因与处理办法，只读取信息，不泄露密钥与路径。"""

import ast
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from harnessix.product_config.action_codec import canonical_product_action_config_bytes
from harnessix.product_config.action_contracts import (
    build_product_action_config,
    build_product_native_process_profile,
)
from harnessix.product_config.contracts import ProductConfigV2
from harnessix.product_config.product_contracts import (
    ConfigurationDraft,
    ProductPreflightCheck,
    ProductPreflightReport,
)
from harnessix.product_config.wizard import build_product_config
from harnessix.product_runtime import preflight
from harnessix.product_runtime.preflight import (
    NATIVE_SANDBOX_CHECK_ID,
    ProductPreflightRequest,
    run_product_preflight,
)
from harnessix.product_ui.cli import _render_preflight
from harnessix.product_ui.controller import ProductControllerState
from harnessix.product_ui.main_view import _status_text
from harnessix.product_ui.preflight_text import remediation_text, sandbox_status_line
from harnessix.sandbox.probe import SandboxStatus
from tests.product_config.conftest import write_config

_KEYS = {"PRIMARY_API_KEY": "primary-secret-canary", "BACKUP_API_KEY": "backup-secret-canary"}

type Inspect = Callable[..., ProductPreflightReport]


@pytest.fixture
def inspect(tmp_path: Path, config: ProductConfigV2) -> Inspect:
    """检查一份有效的配置，各参数可以替换其中的一部分。"""
    write_config(tmp_path / "config.json", config)
    (tmp_path / "workspace").mkdir()

    def run(
        *,
        environment: dict[str, str] = _KEYS,
        missing: tuple[str, ...] = (),
        sandbox: SandboxStatus | None = None,
        **changes: object,
    ) -> ProductPreflightReport:
        request = {
            "mode": "doctor",
            "config_path": tmp_path / "config.json",
            "action_config_path": None,
            "profile_id": None,
            "workspace": tmp_path / "workspace",
            "state_directory": tmp_path / "state",
            "git_executable": None,
            **changes,
        }
        return run_product_preflight(
            ProductPreflightRequest(**request),
            dependency_finder=lambda name: None if name in missing else object(),
            environment=environment,
            probe=lambda: sandbox or SandboxStatus("bubblewrap"),
        )

    return run


def _checks(report: ProductPreflightReport) -> dict[str, ProductPreflightCheck]:
    return {item.check_id: item for item in report.checks}


def _failures(report: ProductPreflightReport) -> set[str]:
    return {item.code for item in report.checks if item.status == "failed"}


def test_a_ready_report_reveals_nothing_and_changes_nothing(
    inspect: Inspect, tmp_path: Path
) -> None:
    report = inspect()
    assert report.ready and report.configuration is not None and report.configuration.ready
    assert [*_checks(report)] == sorted(_checks(report))
    text = report.model_dump_json()
    assert "canary" not in text and str(tmp_path) not in text
    assert not (tmp_path / "state").exists()
    assert ProductPreflightReport.model_validate_json(text) == report


@pytest.mark.parametrize(
    ("content", "code"),
    [(None, "product_config_missing"), ("{invalid", "product_config_invalid")],
)
def test_a_configuration_that_cannot_be_used(
    inspect: Inspect, tmp_path: Path, content: str | None, code: str
) -> None:
    path = tmp_path / "other.json"
    if content:
        path.write_text(content, encoding="utf-8")
        path.chmod(0o600)
    report = inspect(config_path=path)
    assert _failures(report) == {code} and not report.ready
    assert _checks(report)["product_profile_selection"].status == "skipped"


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"profile_id": "missing"}, "product_profile_not_found"),
        ({"missing": ("openai", "anthropic")}, "product_dependency_missing"),
        ({"environment": {}}, "secret_unavailable"),
        ({"missing": ("textual",)}, "tui_dependency_missing"),
        ({"git_executable": Path("/nowhere/git")}, "product_git_invalid"),
        ({"workspace": Path("/nowhere")}, "product_workspace_invalid"),
    ],
)
def test_each_problem_is_reported_on_its_own(inspect: Inspect, changes: dict, code: str) -> None:
    report = inspect(**changes)
    assert _failures(report) == {code} and not report.ready


def test_programs_that_are_not_needed_are_not_required(inspect: Inspect) -> None:
    report = inspect(missing=("textual",), require_tui=False)
    assert report.ready
    assert _checks(report)["product_tui_dependency"].status == "skipped"
    assert _checks(report)["product_git_binding"].requirement == "advisory"


@pytest.mark.parametrize(
    ("base_url", "self_hosted", "key", "accepted"),
    [
        ("http://127.0.0.1:8000/v1", False, "local", False),
        ("http://192.168.1.20:8000/v1", True, "local", False),
        ("http://127.0.0.1:8000/v1", False, "0123456789abcdef", True),
        ("https://api.example.test/v1", False, "short", True),
    ],
)
def test_the_placeholder_key_of_a_self_hosted_model_must_be_long(
    inspect: Inspect, tmp_path: Path, base_url: str, self_hosted: bool, key: str, accepted: bool
) -> None:
    draft = ConfigurationDraft(
        provider_kind="openai_chat",
        base_url=base_url,
        model="local-model",
        self_hosted=self_hosted,
        environment_variable="PRIMARY_API_KEY",
    )
    path = write_config(tmp_path / "local.json", build_product_config(draft))
    report = inspect(config_path=path, environment={"PRIMARY_API_KEY": key})
    assert _failures(report) == (set() if accepted else {"self_hosted_key_too_short"})


def test_files_the_model_could_change_are_kept_apart(
    inspect: Inspect, tmp_path: Path, config: ProductConfigV2
) -> None:
    """模型可以修改工作区，因此配置与状态不能放在里面。"""
    workspace = tmp_path / "workspace"
    inside = write_config(workspace / "config.json", config)
    assert _failures(inspect(config_path=inside)) == {"product_config_overlap"}
    assert _failures(inspect(state_directory=workspace / "state")) == {"product_state_overlap"}
    actions = workspace / "actions.json"
    actions.write_bytes(canonical_product_action_config_bytes(build_product_action_config()))
    actions.chmod(0o600)
    assert _failures(inspect(action_config_path=actions)) == {"product_action_config_overlap"}


@pytest.mark.skipif(os.name == "nt", reason="Windows 用访问控制列表，不用权限位")
@pytest.mark.parametrize("opened", ["state", "state/runtime"])
def test_state_directories_must_be_private(inspect: Inspect, tmp_path: Path, opened: str) -> None:
    store = tmp_path / "state" / "runtime"
    store.mkdir(parents=True, mode=0o700)
    (tmp_path / "state").chmod(0o700)
    assert inspect(store_directory=store).ready
    (tmp_path / opened).chmod(0o750)
    check = _checks(inspect(store_directory=store))["product_state_private"]
    assert (check.code, check.remediation_id) == (
        "product_state_not_private",
        "use_private_state_directory",
    )


def test_an_unexpected_error_is_hidden_and_does_not_stop_other_checks(
    inspect: Inspect, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_: object) -> None:
        raise RuntimeError("unexpected-canary")

    monkeypatch.setattr(preflight, "_require_workspace", broken)
    report = inspect()
    assert _checks(report)["product_workspace_binding"].code == "product_internal_failure"
    assert _checks(report)["product_tui_dependency"].status == "passed"
    assert "canary" not in report.model_dump_json()


@pytest.mark.parametrize(
    ("backend", "environment", "code"),
    [
        ("bubblewrap", {}, None),
        ("seatbelt", {}, "native_backend_platform_mismatch"),
        ("external_boundary", {}, "external_boundary_unasserted"),
        ("external_boundary", {"HARNESSIX_EXTERNAL_BOUNDARY": "1"}, None),
    ],
)
def test_the_configured_backend_must_be_usable(
    inspect: Inspect, tmp_path: Path, backend: str, environment: dict, code: str | None
) -> None:
    profile = build_product_native_process_profile(
        profile_id="local",
        version="1",
        description="命令",
        backend=backend,
        program="/bin/bash",
        arguments=("-c",),
    )
    path = tmp_path / "actions.json"
    actions = build_product_action_config(native_process_profiles=(profile,))
    path.write_bytes(canonical_product_action_config_bytes(actions))
    path.chmod(0o600)
    report = inspect(action_config_path=path, environment=_KEYS | environment)
    assert _failures(report) == ({code} if code else set())


def test_an_available_sandbox_is_shown(inspect: Inspect) -> None:
    report = inspect(zero_config_actions=True)
    assert _checks(report)[NATIVE_SANDBOX_CHECK_ID].code == "native_sandbox_bubblewrap"
    line = sandbox_status_line(report)
    assert line == "沙箱：已启用（bubblewrap）"
    assert line in _status_text(ProductControllerState(sandbox=line))


def test_without_a_sandbox_the_product_starts_and_explains_the_fix(inspect: Inspect) -> None:
    missing = SandboxStatus("bubblewrap", "bubblewrap_not_installed")
    report = inspect(zero_config_actions=True, sandbox=missing)
    assert report.ready
    assert sandbox_status_line(report) == (
        "沙箱：不可用，命令逐条审批（运行 harnessix code doctor 查看原因）"
    )
    assert "install_bubblewrap（安装bubblewrap（Debian/Ubuntu：sudo apt install" in (
        _render_preflight(report)
    )


def test_the_sandbox_is_not_mentioned_when_the_user_wrote_the_configuration(
    inspect: Inspect,
) -> None:
    report = inspect()
    assert NATIVE_SANDBOX_CHECK_ID not in _checks(report)
    assert sandbox_status_line(report) is None


def test_every_remedy_has_a_readable_text() -> None:
    """源码中出现的每一个处理建议都有给用户看的说明。"""
    tree = ast.parse(Path(preflight.__file__).read_text(encoding="utf-8"))
    used = {
        node.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword)
        and node.arg == "remedy"
        and isinstance(node.value, ast.Constant)
    } | {*preflight._REMEDIES.values()}
    assert "run_configure" in used
    assert [item for item in sorted(used) if remediation_text(item) is None] == []
