"""实际认证 SDK 的末端变化回归；故障注入不代表业务 Git 执行成功。"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest

from harnessix.artifacts.contracts import ArtifactRef
from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.session.sqlite import SQLiteSessionStore


@pytest.mark.parametrize("operation", ["read", "verify"])
async def test_read_only_artifact_missing_session_never_creates_database(tmp_path, operation):
    """缺失文件 API 负控：不建立原认证宿主，不把普通声明当作阳性凭据。"""
    path = tmp_path / "missing-session.db"
    store = SQLiteArtifactStore(SQLiteSessionStore(path))
    ref = ArtifactRef(
        artifact_id=uuid4(),
        sha256="0" * 64,
        size_bytes=1,
        records=1,
        complete=True,
        expires_at=utc_now() + timedelta(hours=1),
    )
    with pytest.raises(KernelError):
        if operation == "read":
            await store.read(uuid4(), "0" * 64, ref.artifact_id, read_only=True)
        else:
            await store.verify_reference(
                uuid4(),
                uuid4(),
                ref,
                workspace_scope="0" * 64,
                purpose="action_review",
                read_only=True,
            )
    assert not path.exists() and not list(tmp_path.iterdir())
