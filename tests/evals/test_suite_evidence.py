from __future__ import annotations

from pathlib import Path

import pytest

from harnessix.domain.errors import KernelError
from harnessix.evals.suite_evidence import (
    distinct_evidence_roots,
    validate_publishable_suite_evidence,
)


def test_suite_evidence_rejects_content_fields_paths_and_private_fragments() -> None:
    validate_publishable_suite_evidence(
        {"safe": ["urn:harnessix:provider-suite", "relative/path.py"]}
    )
    with pytest.raises(KernelError, match="禁止字段"):
        validate_publishable_suite_evidence({"prompt": "private"})
    with pytest.raises(KernelError, match="绝对路径"):
        validate_publishable_suite_evidence({"value": "/private/run"})
    with pytest.raises(KernelError, match="绝对路径"):
        validate_publishable_suite_evidence({"value": "C:\\private\\run"})
    with pytest.raises(KernelError, match="私有运行身份"):
        validate_publishable_suite_evidence(
            {"value": "prefix/private-id/suffix"},
            forbidden_fragments=("private-id",),
        )


def test_suite_private_and_public_roots_must_be_disjoint(tmp_path: Path) -> None:
    work, evidence = distinct_evidence_roots(tmp_path / "work", tmp_path / "evidence")
    assert work != evidence
    with pytest.raises(KernelError, match="相互分离"):
        distinct_evidence_roots(tmp_path / "work", tmp_path / "work" / "evidence")
    with pytest.raises(KernelError, match="相互分离"):
        distinct_evidence_roots(tmp_path / "work" / "nested", tmp_path / "work")
