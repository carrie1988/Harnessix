"""以最后提交标记发布Soak Run，并从磁盘独立校验证据。"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field, ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import ContractModel
from scripts.soak_action_proof import (
    ACTION_PROOF_FILENAME,
    MAX_ACTION_PROOF_BYTES,
    SoakActionProof,
)
from scripts.soak_artifact_proof import (
    ARTIFACT_PROOF_FILENAME,
    MAX_ARTIFACT_PROOF_BYTES,
    SoakArtifactProof,
    verify_artifact_proof,
)
from scripts.soak_context_proof import (
    CONTEXT_PROOF_FILENAME,
    MAX_CONTEXT_PROOF_BYTES,
    SoakContextProof,
)
from scripts.soak_manifest import (
    SoakManifest,
    SoakManifestV2,
    SoakManifestV3,
    SoakManifestV4,
    SoakManifestV5,
    SoakManifestV6,
    SoakManifestV7,
    verify_action_manifest,
    verify_artifact_manifest,
    verify_context_proof,
    verify_manifest_samples,
    verify_restart_manifest,
    verify_sdk_manifest,
    verify_thread_manifest,
)
from scripts.soak_restart_proof import (
    MAX_RESTART_PROOF_BYTES,
    RESTART_PROOF_FILENAME,
    SoakRestartProof,
)
from scripts.soak_sample_file import SAMPLE_FILENAME, read_sample_file, write_sample_file
from scripts.soak_samples import SoakSample
from scripts.soak_sdk_proof import MAX_SDK_PROOF_BYTES, SDK_PROOF_FILENAME, SoakSdkProof
from scripts.soak_thread_proof import MAX_THREAD_PROOF_BYTES, THREAD_PROOF_FILENAME, SoakThreadProof

MANIFEST_FILENAME = "manifest.json"
COMMIT_FILENAME = "COMMITTED.json"
MAX_MANIFEST_BYTES = 128 * 1024
MAX_COMMIT_BYTES = 1024
_RUN_FILES_V1 = frozenset({SAMPLE_FILENAME, MANIFEST_FILENAME, COMMIT_FILENAME})
_RUN_FILES_V2 = _RUN_FILES_V1 | {CONTEXT_PROOF_FILENAME}
_RUN_FILES_V3 = _RUN_FILES_V1 | {ARTIFACT_PROOF_FILENAME}
_RUN_FILES_V4 = _RUN_FILES_V1 | {SDK_PROOF_FILENAME}
_RUN_FILES_V5 = _RUN_FILES_V1 | {RESTART_PROOF_FILENAME}
_RUN_FILES_V6 = _RUN_FILES_V1 | {THREAD_PROOF_FILENAME}
_RUN_FILES_V7 = _RUN_FILES_V1 | {ACTION_PROOF_FILENAME}


class SoakCommit(ContractModel):
    """只绑定Manifest原始字节摘要，避免自引用。"""

    spec_version: Literal["harnessix.soak-commit/v1"]
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _ensure_private_root(path: Path) -> None:
    """在POSIX检查0700所有权，Windows拒绝重解析目录。"""

    try:
        if path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)()):
            raise OSError
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError
        if os.name == "posix" and (
            info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise OSError
    except OSError:
        raise KernelError("soak_evidence_root_invalid", "Soak证据根目录不安全") from None


def _sync_directory(path: Path) -> None:
    """POSIX同步目录元数据；Windows靠重启后重新校验提交标记。"""

    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_file(directory: Path, name: str, body: bytes, max_bytes: int) -> None:
    if not 0 < len(body) <= max_bytes:
        raise KernelError("soak_evidence_invalid", "Soak证据文件大小无效")
    target = directory / name
    temporary = directory / f".{name}.{uuid4().hex}.tmp"
    descriptor: int | None = None
    try:
        if target.exists() or target.is_symlink():
            raise OSError
        descriptor = os.open(
            temporary,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0),
            0o600,
        )
        remaining = memoryview(body)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError
            remaining = remaining[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        if target.exists() or target.is_symlink():
            raise OSError
        os.replace(temporary, target)
        _sync_directory(directory)
    except OSError:
        raise KernelError("soak_evidence_write_failed", "Soak证据写入失败") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def _read_file(directory: Path, name: str, max_bytes: int) -> bytes:
    target = directory / name
    try:
        info = target.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= max_bytes:
            raise OSError
        body = target.read_bytes()
        if len(body) != info.st_size or not body.endswith(b"\n"):
            raise OSError
    except OSError:
        raise KernelError("soak_evidence_invalid", "Soak证据文件无效") from None
    return body


def publish_run(
    evidence_root: Path,
    manifest: SoakManifest
    | SoakManifestV2
    | SoakManifestV3
    | SoakManifestV4
    | SoakManifestV5
    | SoakManifestV6
    | SoakManifestV7,
    samples: tuple[SoakSample, ...],
    *,
    context_proof: SoakContextProof | None = None,
    artifact_proof: SoakArtifactProof | None = None,
    sdk_proof: SoakSdkProof | None = None,
    restart_proof: SoakRestartProof | None = None,
    thread_proof: SoakThreadProof | None = None,
    action_proof: SoakActionProof | None = None,
    fault: Callable[[str], None] | None = None,
) -> tuple[Path, str]:
    """排他创建Run目录；样本、Manifest校验后最后写入提交标记。"""

    if (
        sum(
            proof is not None
            for proof in (
                context_proof,
                artifact_proof,
                sdk_proof,
                restart_proof,
                thread_proof,
                action_proof,
            )
        )
        > 1
    ):
        raise KernelError("soak_evidence_invalid", "同一Run不能混用场景证明")
    if isinstance(manifest, SoakManifestV7):
        if action_proof is None:
            raise KernelError("soak_action_proof_invalid", "v7 Run缺少Action证明")
        try:
            verify_action_manifest(manifest, action_proof, samples)
        except ValueError:
            raise KernelError("soak_action_proof_invalid", "Action证明与样本不一致") from None
        action_body = (action_proof.model_dump_json() + "\n").encode("utf-8")
        if sha256(action_body).hexdigest() != manifest.action_proof_sha256:
            raise KernelError("soak_action_proof_invalid", "Action证明摘要不匹配")
    elif action_proof is not None:
        raise KernelError("soak_action_proof_invalid", "非v7 Run不得包含Action证明")
    if isinstance(manifest, SoakManifestV6):
        if thread_proof is None:
            raise KernelError("soak_thread_proof_invalid", "v6 Run缺少多Thread证明")
        try:
            verify_thread_manifest(manifest, thread_proof, samples)
        except ValueError:
            raise KernelError("soak_thread_proof_invalid", "多Thread证明与样本不一致") from None
        thread_body = (thread_proof.model_dump_json() + "\n").encode("utf-8")
        if sha256(thread_body).hexdigest() != manifest.thread_proof_sha256:
            raise KernelError("soak_thread_proof_invalid", "多Thread证明摘要不匹配")
    elif thread_proof is not None:
        raise KernelError("soak_thread_proof_invalid", "非v6 Run不得包含多Thread证明")
    if isinstance(manifest, SoakManifestV5):
        if restart_proof is None:
            raise KernelError("soak_restart_proof_invalid", "v5 Run缺少重启证明")
        try:
            verify_restart_manifest(manifest, restart_proof, samples)
        except ValueError:
            raise KernelError("soak_restart_proof_invalid", "重启证明与样本不一致") from None
        restart_body = (restart_proof.model_dump_json() + "\n").encode("utf-8")
        if sha256(restart_body).hexdigest() != manifest.restart_proof_sha256:
            raise KernelError("soak_restart_proof_invalid", "重启证明摘要不匹配")
    elif restart_proof is not None:
        raise KernelError("soak_restart_proof_invalid", "非v5 Run不得包含重启证明")
    if isinstance(manifest, SoakManifestV4):
        if sdk_proof is None:
            raise KernelError("soak_sdk_proof_invalid", "v4 Run缺少SDK证明")
        try:
            verify_sdk_manifest(manifest, sdk_proof, samples)
        except ValueError:
            raise KernelError("soak_sdk_proof_invalid", "SDK证明与样本不一致") from None
        sdk_body = (sdk_proof.model_dump_json() + "\n").encode("utf-8")
        if sha256(sdk_body).hexdigest() != manifest.sdk_proof_sha256:
            raise KernelError("soak_sdk_proof_invalid", "SDK证明摘要不匹配")
    elif sdk_proof is not None:
        raise KernelError("soak_sdk_proof_invalid", "非v4 Run不得包含SDK证明")
    if isinstance(manifest, SoakManifestV3):
        if artifact_proof is None or context_proof is not None:
            raise KernelError("soak_artifact_proof_invalid", "v3 Run缺少Artifact证明")
        try:
            verify_artifact_manifest(manifest, artifact_proof)
            verify_artifact_proof(
                artifact_proof,
                run_id=manifest.run_id,
                artifact_count=manifest.load.artifact_count,
                warmup_count=manifest.load.warmup_count,
                samples=samples,
                artifact_before_bytes=manifest.file_watermarks.artifact_before_bytes,
                artifact_after_bytes=manifest.file_watermarks.artifact_after_bytes,
            )
        except ValueError:
            raise KernelError("soak_artifact_proof_invalid", "Artifact证明与样本不一致") from None
        proof_body = (artifact_proof.model_dump_json() + "\n").encode("utf-8")
        if sha256(proof_body).hexdigest() != manifest.artifact_proof_sha256:
            raise KernelError("soak_artifact_proof_invalid", "Artifact证明摘要不匹配")
    elif artifact_proof is not None:
        raise KernelError("soak_artifact_proof_invalid", "非v3 Run不得包含Artifact证明")
    if isinstance(manifest, SoakManifestV2):
        if context_proof is None:
            raise KernelError("soak_context_proof_invalid", "v2 Run缺少Context证明")
        verify_context_proof(manifest, context_proof)
        proof_body = (context_proof.model_dump_json() + "\n").encode("utf-8")
        if sha256(proof_body).hexdigest() != manifest.context_proof_sha256:
            raise KernelError("soak_context_proof_invalid", "Context证明摘要不匹配")
    elif context_proof is not None:
        raise KernelError("soak_context_proof_invalid", "v1 Run不得包含Context证明")
    _ensure_private_root(evidence_root)
    run_directory = evidence_root / manifest.run_id
    try:
        run_directory.mkdir(mode=0o700, exist_ok=False)
        _sync_directory(evidence_root)
    except OSError:
        raise KernelError("soak_run_exists", "Soak Run目录已存在或不可创建") from None
    digest, statistics = write_sample_file(
        run_directory,
        samples,
        run_id=manifest.run_id,
        scenario_id=manifest.scenario_id,
        expected_measured=manifest.sample_counts,
    )
    if digest != manifest.evidence_sha256[SAMPLE_FILENAME] or statistics != manifest.statistics:
        raise KernelError("soak_manifest_mismatch", "Soak Manifest与样本不一致")
    verify_manifest_samples(manifest, run_directory)
    if context_proof is not None:
        _write_file(run_directory, CONTEXT_PROOF_FILENAME, proof_body, MAX_CONTEXT_PROOF_BYTES)
    if artifact_proof is not None:
        _write_file(run_directory, ARTIFACT_PROOF_FILENAME, proof_body, MAX_ARTIFACT_PROOF_BYTES)
    if sdk_proof is not None:
        _write_file(run_directory, SDK_PROOF_FILENAME, sdk_body, MAX_SDK_PROOF_BYTES)
    if restart_proof is not None:
        _write_file(run_directory, RESTART_PROOF_FILENAME, restart_body, MAX_RESTART_PROOF_BYTES)
    if thread_proof is not None:
        _write_file(run_directory, THREAD_PROOF_FILENAME, thread_body, MAX_THREAD_PROOF_BYTES)
    if action_proof is not None:
        _write_file(run_directory, ACTION_PROOF_FILENAME, action_body, MAX_ACTION_PROOF_BYTES)
    if fault is not None:
        fault("after_samples")
    body = (manifest.model_dump_json() + "\n").encode("utf-8")
    _write_file(run_directory, MANIFEST_FILENAME, body, MAX_MANIFEST_BYTES)
    manifest_digest = sha256(body).hexdigest()
    if fault is not None:
        fault("after_manifest")
    commit = SoakCommit(
        spec_version="harnessix.soak-commit/v1",
        manifest_sha256=manifest_digest,
    )
    marker = (commit.model_dump_json() + "\n").encode("utf-8")
    if fault is not None:
        fault("before_commit")
    _write_file(run_directory, COMMIT_FILENAME, marker, MAX_COMMIT_BYTES)
    return run_directory, manifest_digest


def read_published_run(
    run_directory: Path,
) -> tuple[
    SoakManifest
    | SoakManifestV2
    | SoakManifestV3
    | SoakManifestV4
    | SoakManifestV5
    | SoakManifestV6
    | SoakManifestV7,
    str,
]:
    """提交标记、Manifest和样本全部可重算时才接受Run。"""

    try:
        if not stat.S_ISDIR(run_directory.stat(follow_symlinks=False).st_mode):
            raise OSError
        names = {path.name for path in run_directory.iterdir()}
        if names not in (
            _RUN_FILES_V1,
            _RUN_FILES_V2,
            _RUN_FILES_V3,
            _RUN_FILES_V4,
            _RUN_FILES_V5,
            _RUN_FILES_V6,
            _RUN_FILES_V7,
        ):
            raise OSError
        marker_body = _read_file(run_directory, COMMIT_FILENAME, MAX_COMMIT_BYTES)
        marker = SoakCommit.model_validate_json(marker_body)
        if marker_body != (marker.model_dump_json() + "\n").encode("utf-8"):
            raise ValueError
        manifest_body = _read_file(run_directory, MANIFEST_FILENAME, MAX_MANIFEST_BYTES)
        if sha256(manifest_body).hexdigest() != marker.manifest_sha256:
            raise ValueError
        version = json.loads(manifest_body)["spec_version"]
        if version == "harnessix.soak-manifest/v1":
            manifest = SoakManifest.model_validate_json(manifest_body)
            if names != _RUN_FILES_V1:
                raise ValueError
        elif version == "harnessix.soak-manifest/v2":
            manifest = SoakManifestV2.model_validate_json(manifest_body)
            if names != _RUN_FILES_V2:
                raise ValueError
            proof_body = _read_file(run_directory, CONTEXT_PROOF_FILENAME, MAX_CONTEXT_PROOF_BYTES)
            if sha256(proof_body).hexdigest() != manifest.context_proof_sha256:
                raise ValueError
            proof = SoakContextProof.model_validate_json(proof_body)
            if proof_body != (proof.model_dump_json() + "\n").encode("utf-8"):
                raise ValueError
            verify_context_proof(manifest, proof)
        elif version == "harnessix.soak-manifest/v3":
            manifest = SoakManifestV3.model_validate_json(manifest_body)
            if names != _RUN_FILES_V3:
                raise ValueError
            proof_body = _read_file(
                run_directory, ARTIFACT_PROOF_FILENAME, MAX_ARTIFACT_PROOF_BYTES
            )
            if sha256(proof_body).hexdigest() != manifest.artifact_proof_sha256:
                raise ValueError
            artifact_proof = SoakArtifactProof.model_validate_json(proof_body)
            if proof_body != (artifact_proof.model_dump_json() + "\n").encode("utf-8"):
                raise ValueError
            samples, _, _ = read_sample_file(
                run_directory,
                expected_sha256=manifest.evidence_sha256[SAMPLE_FILENAME],
                run_id=manifest.run_id,
                scenario_id=manifest.scenario_id,
                expected_measured=manifest.sample_counts,
            )
            verify_artifact_manifest(manifest, artifact_proof)
            verify_artifact_proof(
                artifact_proof,
                run_id=manifest.run_id,
                artifact_count=manifest.load.artifact_count,
                warmup_count=manifest.load.warmup_count,
                samples=samples,
                artifact_before_bytes=manifest.file_watermarks.artifact_before_bytes,
                artifact_after_bytes=manifest.file_watermarks.artifact_after_bytes,
            )
        elif version == "harnessix.soak-manifest/v4":
            manifest = SoakManifestV4.model_validate_json(manifest_body)
            if names != _RUN_FILES_V4:
                raise ValueError
            proof_body = _read_file(run_directory, SDK_PROOF_FILENAME, MAX_SDK_PROOF_BYTES)
            if sha256(proof_body).hexdigest() != manifest.sdk_proof_sha256:
                raise ValueError
            sdk_proof = SoakSdkProof.model_validate_json(proof_body)
            if proof_body != (sdk_proof.model_dump_json() + "\n").encode("utf-8"):
                raise ValueError
            samples, _, _ = read_sample_file(
                run_directory,
                expected_sha256=manifest.evidence_sha256[SAMPLE_FILENAME],
                run_id=manifest.run_id,
                scenario_id=manifest.scenario_id,
                expected_measured=manifest.sample_counts,
            )
            verify_sdk_manifest(manifest, sdk_proof, samples)
        elif version == "harnessix.soak-manifest/v5":
            manifest = SoakManifestV5.model_validate_json(manifest_body)
            if names != _RUN_FILES_V5:
                raise ValueError
            proof_body = _read_file(run_directory, RESTART_PROOF_FILENAME, MAX_RESTART_PROOF_BYTES)
            if sha256(proof_body).hexdigest() != manifest.restart_proof_sha256:
                raise ValueError
            restart_proof = SoakRestartProof.model_validate_json(proof_body)
            if proof_body != (restart_proof.model_dump_json() + "\n").encode("utf-8"):
                raise ValueError
            samples, _, _ = read_sample_file(
                run_directory,
                expected_sha256=manifest.evidence_sha256[SAMPLE_FILENAME],
                run_id=manifest.run_id,
                scenario_id=manifest.scenario_id,
                expected_measured=manifest.sample_counts,
            )
            verify_restart_manifest(manifest, restart_proof, samples)
        elif version == "harnessix.soak-manifest/v6":
            manifest = SoakManifestV6.model_validate_json(manifest_body)
            if names != _RUN_FILES_V6:
                raise ValueError
            proof_body = _read_file(run_directory, THREAD_PROOF_FILENAME, MAX_THREAD_PROOF_BYTES)
            if sha256(proof_body).hexdigest() != manifest.thread_proof_sha256:
                raise ValueError
            thread_proof = SoakThreadProof.model_validate_json(proof_body)
            if proof_body != (thread_proof.model_dump_json() + "\n").encode("utf-8"):
                raise ValueError
            samples, _, _ = read_sample_file(
                run_directory,
                expected_sha256=manifest.evidence_sha256[SAMPLE_FILENAME],
                run_id=manifest.run_id,
                scenario_id=manifest.scenario_id,
                expected_measured=manifest.sample_counts,
            )
            verify_thread_manifest(manifest, thread_proof, samples)
        elif version == "harnessix.soak-manifest/v7":
            manifest = SoakManifestV7.model_validate_json(manifest_body)
            if names != _RUN_FILES_V7:
                raise ValueError
            proof_body = _read_file(run_directory, ACTION_PROOF_FILENAME, MAX_ACTION_PROOF_BYTES)
            if sha256(proof_body).hexdigest() != manifest.action_proof_sha256:
                raise ValueError
            action_proof = SoakActionProof.model_validate_json(proof_body)
            if proof_body != (action_proof.model_dump_json() + "\n").encode("utf-8"):
                raise ValueError
            samples, _, _ = read_sample_file(
                run_directory,
                expected_sha256=manifest.evidence_sha256[SAMPLE_FILENAME],
                run_id=manifest.run_id,
                scenario_id=manifest.scenario_id,
                expected_measured=manifest.sample_counts,
            )
            verify_action_manifest(manifest, action_proof, samples)
        else:
            raise ValueError
        if manifest_body != (manifest.model_dump_json() + "\n").encode("utf-8"):
            raise ValueError
        if run_directory.name != manifest.run_id:
            raise ValueError
        verify_manifest_samples(manifest, run_directory)
    except (OSError, ValueError, KeyError, TypeError, UnicodeError, ValidationError, KernelError):
        raise KernelError("soak_run_invalid", "Soak Run提交证据无效") from None
    return manifest, marker.manifest_sha256
