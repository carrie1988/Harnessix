from __future__ import annotations

import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from harnessix.domain.errors import KernelError
from harnessix.product_config.action_codec import canonical_product_action_config_bytes
from harnessix.product_config.action_contracts import (
    build_product_action_config,
    build_product_process_profile,
)
from harnessix.product_config.contracts import ProductConfigV2
from harnessix.product_config.product_contracts import (
    ConfigurationDraft,
    ProductPreflightCheck,
    ProductPreflightReport,
)
from harnessix.product_config.wizard import build_product_config
from harnessix.product_runtime.preflight.runner import (
    ProductPreflightRequest,
    run_product_preflight,
)
from tests.product_config.conftest import write_config

_ENVIRONMENT = {
    "PRIMARY_API_KEY": "primary-secret",
    "BACKUP_API_KEY": "backup-secret",
}


def _request(
    tmp_path: Path,
    config_path: Path,
    *,
    profile_id: str | None = None,
    require_tui: bool = True,
    git_executable: Path | None = None,
) -> ProductPreflightRequest:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return ProductPreflightRequest(
        mode="doctor",
        config_path=config_path,
        action_config_path=None,
        profile_id=profile_id,
        workspace=workspace,
        state_directory=tmp_path / "state",
        git_executable=git_executable,
        require_tui=require_tui,
    )


def _dependencies(name: str) -> object | None:
    return object() if name in {"openai", "anthropic", "textual"} else None


def _checks(report: ProductPreflightReport) -> dict[str, ProductPreflightCheck]:
    return {item.check_id: item for item in report.checks}


def test_ready_report_is_ordered_hashed_redacted_and_read_only(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    canary = "preflight-secret-canary"
    environment = {**_ENVIRONMENT, "PRIMARY_API_KEY": canary}
    path = write_config(tmp_path / "config.json", config)
    request = _request(tmp_path, path)

    report = run_product_preflight(
        request,
        dependency_finder=_dependencies,
        environment=environment,
        monotonic_clock=lambda: 10.0,
    )

    assert report.ready is True
    assert [item.check_id for item in report.checks] == sorted(
        item.check_id for item in report.checks
    )
    assert all(item.duration_ms == 0 for item in report.checks)
    assert report.configuration is not None and report.configuration.ready
    assert report.actions is not None
    assert report.action_config_sha256 == report.actions.config_sha256
    assert report.actions.capabilities[0].capability_id == "apply_patch_batch"
    assert not request.state_directory.exists()
    encoded = report.model_dump_json()
    assert canary not in encoded
    assert str(tmp_path) not in encoded
    assert len(report.report_sha256) == len(report.workspace_fingerprint) == 64


def test_explicit_action_config_failure_blocks_but_capability_omission_is_advisory(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    path = write_config(tmp_path / "config.json", config)
    invalid = tmp_path / "invalid-actions.json"
    invalid.write_text("{invalid", encoding="utf-8")
    if os.name == "posix":
        invalid.chmod(0o600)
    failed = run_product_preflight(
        replace(_request(tmp_path, path), action_config_path=invalid),
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
    )
    assert _checks(failed)["product_action_config_source"].code == ("product_action_config_invalid")
    assert failed.actions is None and failed.ready is False

    profile = build_product_process_profile(
        profile_id="missing-engine",
        version="1",
        description="诊断缺失容器引擎",
        container_engine=str(tmp_path / "docker"),
        image="registry.example/tests@sha256:" + "a" * 64,
        program="/bin/true",
    )
    action_path = tmp_path / "actions.json"
    action_path.write_bytes(
        canonical_product_action_config_bytes(
            build_product_action_config(
                workspace_patch_enabled=False,
                process_profiles=(profile,),
            )
        )
    )
    if os.name == "posix":
        action_path.chmod(0o600)
    omitted = run_product_preflight(
        replace(_request(tmp_path, path), action_config_path=action_path),
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
    )
    assert omitted.ready is True
    assert omitted.actions is not None
    assert {item.status for item in omitted.actions.capabilities} == {"omitted"}
    action_checks = [item for item in omitted.checks if item.category == "action"]
    assert any(item.requirement == "advisory" and item.status == "failed" for item in action_checks)
    assert not (_request(tmp_path, path).state_directory).exists()


@pytest.mark.parametrize(
    ("kind", "expected_status", "expected_code"),
    [
        ("missing", "failed", "product_config_missing"),
        ("invalid", "failed", "product_config_invalid"),
    ],
)
def test_reports_missing_and_invalid_configuration(
    tmp_path: Path,
    config: ProductConfigV2,
    kind: str,
    expected_status: str,
    expected_code: str,
) -> None:
    path = tmp_path / "config.json"
    if kind == "invalid":
        path.write_text("{invalid", encoding="utf-8")
        path.chmod(0o600)

    report = run_product_preflight(
        _request(tmp_path, path),
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
    )
    checks = _checks(report)

    target = (
        checks["product_config_file"] if kind == "missing" else checks["product_config_contract"]
    )
    assert target.status == expected_status and target.code == expected_code
    assert checks["product_profile_selection"].status == "skipped"
    assert report.configuration is None and report.ready is False
    assert not (tmp_path / "state").exists()


def test_profile_dependency_and_secret_failures_remain_distinct(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    path = write_config(tmp_path / "config.json", config)
    missing_profile = run_product_preflight(
        _request(tmp_path, path, profile_id="missing"),
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
    )
    profile_checks = _checks(missing_profile)
    assert profile_checks["product_profile_selection"].code == "product_profile_not_found"
    assert profile_checks["product_provider_dependencies"].status == "skipped"

    missing_dependency = run_product_preflight(
        _request(tmp_path, path),
        dependency_finder=lambda name: object() if name == "textual" else None,
        environment=_ENVIRONMENT,
    )
    dependency_checks = _checks(missing_dependency)
    assert dependency_checks["product_provider_dependencies"].code == ("product_dependency_missing")
    assert dependency_checks["product_provider_secrets"].status == "passed"

    missing_secret = run_product_preflight(
        _request(tmp_path, path),
        dependency_finder=_dependencies,
        environment={},
    )
    secret_checks = _checks(missing_secret)
    assert secret_checks["product_provider_dependencies"].status == "passed"
    assert secret_checks["product_provider_secrets"].code == "secret_unavailable"


@pytest.mark.parametrize(
    ("base_url", "self_hosted", "key", "status", "code"),
    [
        ("http://127.0.0.1:8000/v1", False, "local", "failed", "self_hosted_key_too_short"),
        (
            "http://192.168.1.20:8000/v1",
            True,
            "local",
            "failed",
            "self_hosted_key_too_short",
        ),
        (
            "http://127.0.0.1:8000/v1",
            False,
            "0123456789abcdef",
            "passed",
            "product_self_hosted_key_length_ready",
        ),
        (
            "https://api.example.test/v1",
            False,
            "short",
            "passed",
            "product_self_hosted_key_length_ready",
        ),
    ],
)
def test_self_hosted_placeholder_key_must_be_long_enough(
    tmp_path: Path, base_url: str, self_hosted: bool, key: str, status: str, code: str
) -> None:
    config = build_product_config(
        ConfigurationDraft(
            provider_kind="openai_chat",
            base_url=base_url,
            model="local-model",
            self_hosted=self_hosted,
            environment_variable="PRIMARY_API_KEY",
        )
    )
    path = write_config(tmp_path / "config.json", config)

    report = run_product_preflight(
        _request(tmp_path, path),
        dependency_finder=_dependencies,
        environment={**_ENVIRONMENT, "PRIMARY_API_KEY": key},
    )

    check = _checks(report)["product_self_hosted_key_length"]
    assert (check.status, check.code) == (status, code)
    assert key not in report.model_dump_json()


def test_workspace_and_state_boundaries_fail_closed(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    inside_config = write_config(workspace / "config.json", config)
    request = ProductPreflightRequest(
        mode="startup",
        config_path=inside_config,
        action_config_path=None,
        profile_id=None,
        workspace=workspace,
        state_directory=tmp_path / "state",
        git_executable=None,
    )
    report = run_product_preflight(
        request,
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
    )
    assert _checks(report)["product_workspace_binding"].code == "product_config_overlap"
    assert _checks(report)["product_state_layout"].status == "passed"
    assert report.ready is False

    outside_config = write_config(tmp_path / "outside.json", config)
    overlap = replace(
        request,
        config_path=outside_config,
        state_directory=workspace / "state",
    )
    overlap_report = run_product_preflight(
        overlap,
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
    )
    assert _checks(overlap_report)["product_state_layout"].code == "product_state_overlap"

    action_path = workspace / "actions.json"
    action_path.write_bytes(canonical_product_action_config_bytes(build_product_action_config()))
    if os.name == "posix":
        action_path.chmod(0o600)
    action_overlap = run_product_preflight(
        replace(
            request,
            config_path=outside_config,
            action_config_path=action_path,
            state_directory=tmp_path / "action-state",
        ),
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
    )
    assert _checks(action_overlap)["product_workspace_binding"].code == (
        "product_action_config_overlap"
    )
    assert action_overlap.ready is False


def test_existing_state_directory_must_remain_private(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX私有目录权限语义")
    path = write_config(tmp_path / "config.json", config)
    request = _request(tmp_path, path)
    request.state_directory.mkdir(mode=0o700)
    request.state_directory.chmod(0o755)

    report = run_product_preflight(
        request,
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
    )

    checks = _checks(report)
    assert checks["product_state_layout"].status == "passed"
    privacy = checks["product_state_private"]
    assert (privacy.status, privacy.code, privacy.remediation_id) == (
        "failed",
        "product_state_not_private",
        "use_private_state_directory",
    )


def test_existing_store_directory_must_remain_private(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    """状态目录下的Store目录（runtime）按Agent Server打开时的规则检查，不等到服务端启动才失败。"""
    if os.name != "posix":
        pytest.skip("POSIX私有目录权限语义")
    path = write_config(tmp_path / "config.json", config)
    request = _request(tmp_path, path)
    request = replace(request, store_directory=request.state_directory / "runtime")
    request.state_directory.mkdir(mode=0o700)
    request.store_directory.mkdir(mode=0o700)
    request.store_directory.chmod(0o750)

    report = run_product_preflight(
        request, dependency_finder=_dependencies, environment=_ENVIRONMENT
    )

    privacy = _checks(report)["product_state_private"]
    assert (privacy.status, privacy.code) == ("failed", "product_state_not_private")
    request.store_directory.chmod(0o700)
    report = run_product_preflight(
        request, dependency_finder=_dependencies, environment=_ENVIRONMENT
    )
    assert _checks(report)["product_state_private"].status == "passed"


def test_copied_state_directory_is_explained_before_start_on_windows(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    """Windows上复制过来的状态目录继承上级目录的权限：预检就报告，而不是到Agent Server里才失败。"""
    if os.name != "nt":
        pytest.skip("Windows私有ACL语义")
    from harnessix.product_runtime.server import _private_root

    path = write_config(tmp_path / "config.json", config)
    original = replace(_request(tmp_path, path), store_directory=tmp_path / "state" / "runtime")
    _private_root(original.store_directory)
    report = run_product_preflight(
        original, dependency_finder=_dependencies, environment=_ENVIRONMENT
    )
    assert _checks(report)["product_state_private"].status == "passed"

    copied_root = tmp_path / "copied-state"
    shutil.copytree(original.state_directory, copied_root)
    copied = replace(original, state_directory=copied_root, store_directory=copied_root / "runtime")
    report = run_product_preflight(
        copied, dependency_finder=_dependencies, environment=_ENVIRONMENT
    )

    privacy = _checks(report)["product_state_private"]
    assert (privacy.status, privacy.code, privacy.remediation_id) == (
        "failed",
        "product_state_not_private",
        "use_private_state_directory",
    )
    assert not report.ready


def test_tui_and_git_requirement_semantics(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    path = write_config(tmp_path / "config.json", config)

    required_tui = run_product_preflight(
        _request(tmp_path, path),
        dependency_finder=lambda name: None if name == "textual" else object(),
        environment=_ENVIRONMENT,
    )
    assert _checks(required_tui)["product_tui_dependency"].requirement == "required"
    assert required_tui.ready is False

    optional_tui = run_product_preflight(
        _request(tmp_path, path, require_tui=False),
        dependency_finder=lambda name: None if name == "textual" else object(),
        environment=_ENVIRONMENT,
    )
    assert _checks(optional_tui)["product_tui_dependency"].status == "skipped"
    assert optional_tui.ready is True
    assert _checks(optional_tui)["product_git_binding"].requirement == "advisory"

    executable = tmp_path / "git"
    executable.write_text("binary", encoding="utf-8")
    explicit_git = run_product_preflight(
        _request(tmp_path, path, git_executable=executable),
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
    )
    git_check = _checks(explicit_git)["product_git_binding"]
    if os.name == "nt":
        assert git_check.code == "product_git_invalid"
    else:
        assert git_check.status == "passed" and git_check.requirement == "required"


def test_windows_explicit_git_is_rejected_without_exposing_path(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    path = write_config(tmp_path / "config.json", config)
    report = run_product_preflight(
        _request(tmp_path, path, git_executable=tmp_path / "secret-git-path"),
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
        platform_name="windows",
        workspace_probe=lambda workspace, _platform: workspace.resolve(strict=True),
    )
    check = _checks(report)["product_git_binding"]
    assert check.status == "failed"
    expected = "product_git_invalid" if os.name == "nt" else "product_git_platform_unsupported"
    assert check.code == expected
    assert "secret-git-path" not in report.model_dump_json()


@pytest.mark.skipif(os.name != "nt", reason="原生Windows Git只读Doctor")
def test_windows_doctor_accepts_native_git_without_creating_process_state(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    executable = shutil.which("git.exe")
    assert executable is not None
    path = write_config(tmp_path / "config.json", config)
    report = run_product_preflight(
        _request(tmp_path, path, git_executable=Path(executable)),
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
    )
    check = _checks(report)["product_git_binding"]
    assert check.status == "passed" and check.requirement == "required"
    assert not list(tmp_path.rglob("process-leases.db"))


def test_unknown_probe_failure_is_redacted_and_independent_checks_continue(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    path = write_config(tmp_path / "config.json", config)
    canary = "unexpected-secret-exception"

    def dependency(name: str) -> object:
        if name in {"openai", "anthropic"}:
            raise RuntimeError(canary)
        return object()

    report = run_product_preflight(
        _request(tmp_path, path),
        dependency_finder=dependency,
        environment=_ENVIRONMENT,
        workspace_probe=lambda *_: (_ for _ in ()).throw(RuntimeError(canary)),
    )
    checks = _checks(report)
    assert checks["product_provider_dependencies"].code == "product_internal_failure"
    assert checks["product_provider_secrets"].code == "product_internal_failure"
    assert checks["product_workspace_binding"].code == "product_internal_failure"
    assert checks["product_tui_dependency"].status == "passed"
    assert canary not in report.model_dump_json()


def test_unknown_platform_fails_before_constructing_ambiguous_report(tmp_path: Path) -> None:
    with pytest.raises(KernelError) as error:
        run_product_preflight(
            _request(tmp_path, tmp_path / "config.json"),
            platform_name="unsupported",
        )
    assert error.value.code == "product_tools_platform_unsupported"


def test_report_json_round_trip_preserves_digest(
    tmp_path: Path,
    config: ProductConfigV2,
) -> None:
    path = write_config(tmp_path / "config.json", config)
    report = run_product_preflight(
        _request(tmp_path, path),
        dependency_finder=_dependencies,
        environment=_ENVIRONMENT,
    )
    decoded = type(report).model_validate_json(json.dumps(report.model_dump(mode="json")))
    assert decoded == report
