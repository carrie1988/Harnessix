"""可选模型规划指令是一个独立的Context片段，必须显式开启。"""

import json

import pytest

from harnessix.domain.cancellation import CancelToken
from harnessix.product_runtime.agent_context import build_product_agent_context
from tests.product_runtime.test_agent_context import _request


async def test_context_opt_in_adds_one_independent_fragment_default_remains_exact(tmp_path):
    default = await build_product_agent_context(tmp_path).context.prepare(
        _request(tmp_path), CancelToken()
    )
    disabled = await build_product_agent_context(tmp_path, enable_planning=False).context.prepare(
        _request(tmp_path), CancelToken()
    )
    enabled = await build_product_agent_context(tmp_path, enable_planning=True).context.prepare(
        _request(tmp_path), CancelToken()
    )
    assert default.instructions == disabled.instructions
    plain = json.loads(default.instructions)["fragments"]
    extra = json.loads(enabled.instructions)["fragments"]
    planning = [
        fragment for fragment in extra if fragment["source"] == "harnessix.coding-planning/v1"
    ]
    assert len(planning) == 1 and planning[0]["trust"] == "runtime"
    assert [fragment for fragment in extra if fragment not in planning] == plain
    assert "self-report" in planning[0]["content"]


@pytest.mark.parametrize("invalid", [1, None, "true"])
def test_context_rejects_implicit_enablement(tmp_path, invalid):
    with pytest.raises(ValueError):
        build_product_agent_context(tmp_path, enable_planning=invalid)
