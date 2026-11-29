"""已知Git/Workspace审阅在原发布Guard的全文保护；不计为认证会话正控。"""

from __future__ import annotations

from harnessix.artifacts.publication import ArtifactPublicationGuard
from harnessix.secrets.provider import EnvironmentSecretProvider, EnvironmentSecretSource
from harnessix.secrets.publication import SecretPublicationScope
from tests.artifacts.test_authenticated_body import SecretReference


def scope(value):
    """固定合成凭据，不读取宿主环境或钥匙串。"""
    return SecretPublicationScope(
        (SecretReference(name="review", version="1"),),
        EnvironmentSecretProvider(
            (EnvironmentSecretSource("review", "1", "SYNTHETIC_REVIEW_KEY"),),
            environment={"SYNTHETIC_REVIEW_KEY": value},
        ),
    )


async def test_original_generic_action_review_format_remains_readable():
    with scope("unrelated-synthetic-value") as protection:
        await ArtifactPublicationGuard(protection).check_body(
            b'{"view":"plan","complete":true}\n', purpose="action_review"
        )
