"""可负担请求提示：由账本实际用量推算，只进入预算说明，准入仍预付最长文本。"""

from __future__ import annotations

from harnessix.agent.turn_budget_hint import affordable_request_hint


def test_hint_is_absent_without_complete_usage(tmp_path):
    class _Turn:
        model_attempts = ()
        accounted_attempts = ()

    assert affordable_request_hint(_Turn()) is None  # type: ignore[arg-type]
