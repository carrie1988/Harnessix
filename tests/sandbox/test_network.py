from __future__ import annotations

import pytest

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import NetworkMode
from harnessix.sandbox.contracts import NetworkDestination, NetworkPolicy
from harnessix.sandbox.network import resolve_network_policy

_DOMAIN = NetworkDestination(
    kind="domain", value="packages.example.com", protocol="https", ports=(443,)
)
_CIDR = NetworkDestination(kind="cidr", value="8.8.8.0/24", protocol="tcp", ports=(22,))


@pytest.mark.parametrize(
    "value",
    ["EXAMPLE.com", "example.com.", "localhost", "127.0.0.1", "a_b.example.com", "*.example.com"],
)
def test_domain_rules_require_canonical_exact_hostname(value: str) -> None:
    with pytest.raises(ValueError):
        NetworkDestination(kind="domain", value=value, protocol="https", ports=(443,))


@pytest.mark.parametrize(
    ("mode", "digest"),
    [
        ("none", "a3d376c16c778e4007d73de2c19e4abc87c86d0207bcd2236955a9932c9740e3"),
        ("full", "5ec4195a0e12a7eb002ac128449b5582d3a6e73cff7bd9bbe889b614ebae0dab"),
    ],
)
def test_none_and_full_policies_freeze_to_the_same_snapshot_every_time(
    mode: NetworkMode, digest: str
) -> None:
    # 快照摘要计入Sandbox Profile摘要与已批准的计划；摘要变了，升级前批准的计划就会过期。
    snapshot = resolve_network_policy(NetworkPolicy(mode=mode))

    assert snapshot.resolutions == ()
    assert snapshot.digest == digest
    assert resolve_network_policy(NetworkPolicy(mode=mode)) == snapshot


@pytest.mark.parametrize(
    "policy",
    [
        NetworkPolicy(mode="limited", destinations=(_DOMAIN,)),
        NetworkPolicy(mode="restricted", destinations=(_CIDR,), allow_private_addresses=True),
    ],
)
def test_selective_policies_are_refused_instead_of_frozen(policy: NetworkPolicy) -> None:
    with pytest.raises(KernelError) as refused:
        resolve_network_policy(policy)
    assert refused.value.code == "network_policy_unenforceable"
