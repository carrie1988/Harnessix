"""启动Agent Server时的配置切换前提：读取工作区当前生效的配置指针，让用户改过的配置生效。

Agent Server按CAS切换工作区的活动配置（ADR 0075第2.5节）：配置文件变了而调用方不给旧指针时，
Server以`product_config_conflict`退出。产品入口此前从不提供旧指针，用户用`configure`换了模型后，
用过的工作区就再也打不开（界面只显示server_closed，0.10.0b6在macOS实测）。入口在启动前只读取
当前指针并原样作为前提交出；读取与切换之间若有其他进程改动，Server仍按CAS拒绝。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.product_config.action_store import SQLiteProductRuntimeConfigStore

# （产品配置的SHA-256，Profile标识，Action配置的SHA-256）；某一项为None表示对它不设前提。
Activation = tuple[str | None, str | None, str | None]
# 运行时状态目录里记录活动配置指针的数据库文件名。
_RUNTIME_CONFIG_DATABASE = "product-config.db"
# 与`Activation`三项一一对应的Agent Server命令行参数。
_FLAGS = (
    "--expected-active-sha256",
    "--expected-active-profile",
    "--expected-active-action-sha256",
)


def activation_arguments(runtime_state: Path, explicit: Activation) -> tuple[str, ...]:
    """给出Agent Server命令行的切换前提参数；没有前提的项不出现。

    Args:
        runtime_state: Agent Server的运行状态目录（状态目录下的`runtime`）。
        explicit: 用户在命令行显式给出的三项前提；全为None时读取当前活动指针。

    Returns:
        按`_FLAGS`顺序的“参数名、值”序列；三项都没有前提时为空元组。
    """

    expected = expected_activation(runtime_state, explicit)
    return tuple(
        part
        for flag, value in zip(_FLAGS, expected, strict=True)
        if value is not None
        for part in (flag, value)
    )


def expected_activation(runtime_state: Path, explicit: Activation) -> Activation:
    """决定切换前提：调用方显式给出任一前提时原样使用；否则用工作区当前生效的指针。

    Args:
        runtime_state: Agent Server的运行状态目录。
        explicit: 显式给出的三项前提。

    Returns:
        三项前提（配置SHA-256、Profile、Action配置SHA-256），某项为None表示不设前提。
    """

    if any(value is not None for value in explicit):
        return explicit
    return current_activation(runtime_state)


def current_activation(runtime_state: Path) -> Activation:
    """只读当前活动指针；没有状态库或读不出时返回空前提，交由Server按原规则判断。

    以只读方式打开`product-config.db`，读完即关闭，不修改它。

    Args:
        runtime_state: Agent Server的运行状态目录。

    Returns:
        （活动配置的SHA-256，活动Profile，活动Action配置的SHA-256）；数据库不存在、打不开或某项
        读不出时对应项为None。
    """

    path = runtime_state / _RUNTIME_CONFIG_DATABASE
    if not path.is_file():
        return None, None, None
    try:
        store = SQLiteProductRuntimeConfigStore(path, read_only=True)
    except (KernelError, sqlite3.Error, OSError):
        return None, None, None
    try:
        active = _read(store.active)
        action = _read(store.active_action)
    finally:
        store.close()
    config_sha256, profile_id = active if active is not None else (None, None)
    return config_sha256, profile_id, action


def _read[T](reader: Callable[[], T]) -> T | None:
    """调用一个读取函数；读取失败时返回None而不抛出。

    Args:
        reader: 从状态库读出一项指针的函数。

    Returns:
        读取结果；抛出`KernelError`或`sqlite3.Error`时为None。
    """
    try:
        return reader()
    except (KernelError, sqlite3.Error):
        return None
