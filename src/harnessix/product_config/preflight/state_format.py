"""产品预检的旧数据检查：状态目录里已有的数据是否由当前格式写成。"""

from __future__ import annotations

from pathlib import Path
from typing import Final

from harnessix.product_config.preflight.support import PreflightRecorder
from harnessix.product_config.state_format.inspection import (
    OLD_STATE_ERROR_CODE,
    find_old_state_format,
)

# 旧数据检查的检查标识。
STATE_FORMAT_CHECK_ID: Final = "product_state_format"
# 发现旧数据时的修复标识；界面据此给出“用原版本导出、再清理”的说明
# （`product_ui/preflight_text.py`）。
EXPORT_OLD_STATE_REMEDIATION: Final = "export_and_delete_old_state"


def check_state_format(store_directory: Path | None, recorder: PreflightRecorder) -> None:
    """登记旧数据检查`product_state_format`；没有给出Store目录时不登记。

    检查只读（见`state_format.inspection.find_old_state_format`），目录不存在时没有任何Store，记为
    通过。发现旧数据时记为必需项失败：原因码`product_state_version_unsupported`，修复标识
    `export_and_delete_old_state`。检查自身出现意外异常（例如没有权限读取状态目录）时记为失败，
    原因码`product_internal_failure`，没有修复标识。

    Args:
        store_directory: 产品各Store所在的目录（`harnessix code`状态目录下的`runtime`）；None表示
            调用方不要求这项检查（`agent-server`在取得状态目录独占锁之后另行检查）。
        recorder: 登记检查结果的记录器。
    """
    if store_directory is None:
        return
    began = recorder.started()
    try:
        finding = find_old_state_format(store_directory)
    except Exception:
        recorder.record(
            STATE_FORMAT_CHECK_ID,
            "state",
            "required",
            "failed",
            "product_internal_failure",
            None,
            began,
        )
        return
    if finding is None:
        recorder.record(
            STATE_FORMAT_CHECK_ID,
            "state",
            "required",
            "passed",
            "product_state_format_current",
            None,
            began,
        )
        return
    recorder.record(
        STATE_FORMAT_CHECK_ID,
        "state",
        "required",
        "failed",
        OLD_STATE_ERROR_CODE,
        EXPORT_OLD_STATE_REMEDIATION,
        began,
    )
