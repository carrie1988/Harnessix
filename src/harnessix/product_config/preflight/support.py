"""产品预检内部支撑：平台归一化、耗时记录与脱敏工作区标识。"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable

from harnessix.domain.errors import KernelError
from harnessix.product_config.product_contracts import (
    PreflightCategory,
    PreflightPlatform,
    PreflightRequirement,
    PreflightStatus,
    ProductPreflightCheck,
)

# 可注入的单调时钟，返回秒。
MonotonicClock = Callable[[], float]


class PreflightRecorder:
    """把独立检查结果收敛为稳定、脱敏且按标识可排序的事实。

    一次预检创建一个实例，各检查函数依次登记；不是线程安全的。
    """

    def __init__(self, clock: MonotonicClock) -> None:
        """创建空的记录器。

        Args:
            clock: 单调时钟，返回秒；用来计算每项检查的耗时。
        """
        self._clock = clock
        self._checks: dict[str, ProductPreflightCheck] = {}

    def started(self) -> float:
        """读取一项检查的开始时刻；时钟出错时返回0.0，计时故障不影响检查本身。

        Returns:
            时钟读数，单位是秒；时钟抛出异常时为 0.0。
        """
        try:
            return self._clock()
        except Exception:
            return 0.0

    def record(
        self,
        check_id: str,
        category: PreflightCategory,
        requirement: PreflightRequirement,
        status: PreflightStatus,
        code: str,
        remediation_id: str | None,
        started: float,
    ) -> None:
        """登记一项检查的结果；同一个`check_id`再次登记时覆盖先前的结果。

        Args:
            check_id: 检查的稳定标识。
            category: 检查所属的类别。
            requirement: `required`的检查不通过会使报告不就绪；`advisory`只作提示。
            status: 通过、失败或跳过。
            code: 结果的稳定原因码，不含异常原文或路径。
            remediation_id: 修复建议的标识；通过时为None。
            started: `started()`返回的开始时刻，用来计算耗时。
        """
        self._checks[check_id] = ProductPreflightCheck(
            check_id=check_id,
            category=category,
            requirement=requirement,
            status=status,
            code=code,
            remediation_id=remediation_id,
            duration_ms=self._duration_ms(started),
        )

    def ordered(self) -> tuple[ProductPreflightCheck, ...]:
        """返回已登记的全部检查，按`check_id`升序排列。

        Returns:
            已登记的检查结果；同一`check_id`只保留最后一次登记。
        """
        return tuple(self._checks[key] for key in sorted(self._checks))

    def _duration_ms(self, started: float) -> int:
        """计算从`started`到现在的毫秒数，限制在0到300000之间；时钟出错时记0。

        Args:
            started: `started()`返回的开始时刻，单位是秒。

        Returns:
            耗时毫秒数（向下取整），不小于 0、不大于 300000（5 分钟，合同上限）。
        """
        try:
            elapsed = max(0.0, self._clock() - started)
        except Exception:
            return 0
        return min(300_000, int(elapsed * 1000))


def workspace_fingerprint(path: os.PathLike[str]) -> str:
    """返回不可逆的规范工作区标识，避免报告暴露宿主路径。

    标识是“域前缀`harnessix-product-preflight-workspace/v1`加NUL”与规范化路径UTF-8字节的
    SHA-256；规范化先取绝对路径，再按平台规则折叠大小写（`os.path.normcase`）。

    Args:
        path: Workspace路径。

    Returns:
        64 个小写十六进制字符。
    """

    normalized = os.path.normcase(os.path.abspath(path))
    return hashlib.sha256(
        b"harnessix-product-preflight-workspace/v1\0"
        + normalized.encode("utf-8", errors="surrogatepass")
    ).hexdigest()


def native_platform(value: str | None) -> PreflightPlatform:
    """把宿主平台名收敛为产品合同允许的两种值。

    Args:
        value: 显式给出的平台名（`posix`、`nt`或`windows`）；None或空字符串表示取`os.name`。

    Returns:
        `posix`或`windows`。

    Raises:
        KernelError: `product_tools_platform_unsupported`，平台名不是上述值之一。
    """

    selected = value or os.name
    if selected == "posix":
        return "posix"
    if selected in {"nt", "windows"}:
        return "windows"
    raise KernelError("product_tools_platform_unsupported", "产品运行平台不受支持")
