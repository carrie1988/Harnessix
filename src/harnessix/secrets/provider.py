"""Secret解析与脱敏：按名称和版本解析Secret并管理明文生命周期。

明文的归属规则：`SecretProvider.resolve`每次返回一份新的`SecretMaterial`，归调用方所有，
调用方用完必须`clear()`；`ResolvedSecretEnvironment`拥有它收到的全部材料，关闭时统一清零。
清零只针对可变的`bytearray`副本——环境变量里的原值，以及`as_text()`、`raw_values()`交出的
不可变副本不在清零范围内，所以这些副本只应存在于启动子进程所需的最短时间里。
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import SecretVersionBinding
from harnessix.workspace.contracts import PlatformKind

# 单个Secret值的UTF-8字节上限：64 KiB（65536 字节）；一次解析（一个执行环境或一个发布作用域）
# 的全部值合计也不得超过它。
MAX_SECRET_BYTES = 64 * 1024


@dataclass(slots=True)
class SecretMaterial:
    """一份Secret明文及其身份；持有者负责在用完后调用`clear()`。

    Attributes:
        name: Secret的逻辑名称。
        version: 该值对应的版本标识。
        value: 明文字节。用可变的`bytearray`保存以便原地清零；不出现在`repr`里。
    """

    name: str
    version: str
    value: bytearray = field(repr=False)

    def clear(self) -> None:
        """把明文原地改写为全零；长度不变，可重复调用。"""
        self.value[:] = b"\0" * len(self.value)


class SecretProvider(Protocol):
    """按逻辑名称取出Secret当前值的端口。"""

    def resolve(self, name: str) -> SecretMaterial:
        """返回`name`当前的值与版本。

        每次调用返回一份新的材料，归调用方所有，调用方用完必须`clear()`。

        Args:
            name: Secret的逻辑名称。

        Returns:
            新的材料，值是可变的`bytearray`。

        Raises:
            KernelError: 名称未登记或值不可用。
        """
        ...


@dataclass(frozen=True, slots=True)
class EnvironmentSecretSource:
    """一条宿主配置：逻辑名称为`name`、版本为`version`的Secret从哪个环境变量读取。

    只保存变量名，不保存值。

    Attributes:
        name: Secret的逻辑名称：字母开头，其后是字母、数字、`_`、`.`、`-`，最长 128 个字符。
        version: 宿主声明的版本标识，去掉空白后非空，最长 128 个字符；执行计划按它冻结版本。
        environment_variable: 读取值的环境变量名：字母或`_`开头，其后是字母、数字、`_`，最长
            128 个字符。
    """

    name: str
    version: str
    environment_variable: str


class EnvironmentSecretProvider:
    """宿主白名单映射；领域配置只保存环境变量名，不保存值。

    只有登记过的名称可以解析；值在每次`resolve`时才从环境读取，Provider自己不缓存明文。
    """

    def __init__(
        self,
        sources: Sequence[EnvironmentSecretSource],
        *,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        """登记可解析的Secret来源。

        Args:
            sources: 白名单；名称不得重复，至少一条。
            environment: 读取值的环境映射，缺省为进程的`os.environ`。

        Raises:
            KernelError: `secret_provider_invalid`，白名单为空、名称重复，或名称、版本、
                变量名的形状不合法。
        """
        self._environment = os.environ if environment is None else environment
        self._sources = {source.name: source for source in sources}
        has_duplicate_names = len(self._sources) != len(sources)
        if (
            not self._sources
            or has_duplicate_names
            or any(not _is_valid_source(source) for source in sources)
        ):
            raise KernelError("secret_provider_invalid", "Secret Provider配置无效")

    def resolve(self, name: str) -> SecretMaterial:
        """从环境变量读取`name`的值，返回归调用方所有的一份材料。

        Args:
            name: Secret的逻辑名称，必须在白名单里。

        Returns:
            新的材料：名称与版本取自白名单，值是环境变量值的UTF-8字节。

        Raises:
            KernelError: `secret_unavailable`，名称未登记、变量未设置，或值为空、含NUL、
                不能按UTF-8编码、超过`MAX_SECRET_BYTES`。
        """
        source = self._sources.get(name)
        if source is None:
            raise KernelError("secret_unavailable", "Secret引用不存在")
        value = self._environment.get(source.environment_variable)
        if value is None:
            raise KernelError("secret_unavailable", "Secret值不可用")
        try:
            encoded = value.encode("utf-8")
        except UnicodeError:
            raise KernelError("secret_unavailable", "Secret值编码无效") from None
        if not encoded or b"\0" in encoded or len(encoded) > MAX_SECRET_BYTES:
            raise KernelError("secret_unavailable", "Secret值大小或内容无效")
        return SecretMaterial(name=source.name, version=source.version, value=bytearray(encoded))


class ResolvedSecretEnvironment:
    """短生命周期明文；关闭时尽力清零可变字节副本。

    一次进程执行要注入的全部Secret：键是注入目标（子进程里的环境变量名），值是对应的材料。
    实例拥有这些材料，应作为上下文管理器使用；关闭后任何读取都以`secret_scope_closed`拒绝。
    """

    def __init__(self, values: dict[str, SecretMaterial]) -> None:
        """接管全部材料的所有权。

        Args:
            values: 注入目标到材料的映射；调用方交出后不得再使用这些材料。
        """
        self._values = values
        self._closed = False

    def as_text(self) -> dict[str, str]:
        """返回“注入目标 → 明文字符串”，用于构造子进程环境。

        返回的字符串是不可变副本，`close()`无法清零它们，调用方不得保留或记录。

        Returns:
            注入目标到明文字符串的新字典。

        Raises:
            KernelError: `secret_scope_closed`，已经关闭；`secret_unavailable`，某个值不是
                合法的UTF-8。
        """
        if self._closed:
            raise KernelError("secret_scope_closed", "Secret作用域已经关闭")
        try:
            return {
                target: bytes(material.value).decode("utf-8")
                for target, material in self._values.items()
            }
        except UnicodeError:
            raise KernelError("secret_unavailable", "Secret不能注入文本环境") from None

    def raw_values(self) -> tuple[bytes, ...]:
        """返回全部明文字节的副本，供输出脱敏登记匹配模式；同样不在清零范围内。

        Returns:
            每份材料值的不可变`bytes`副本，按注入目标的插入顺序排列。

        Raises:
            KernelError: `secret_scope_closed`，已经关闭。
        """
        if self._closed:
            raise KernelError("secret_scope_closed", "Secret作用域已经关闭")
        return tuple(bytes(material.value) for material in self._values.values())

    def bindings(self) -> tuple[tuple[str, str, str], ...]:
        """返回按目标排序的`(注入目标, 名称, 版本)`，不含明文；用于与执行计划的绑定核对。

        Returns:
            三元组的元组，按注入目标升序；没有材料时为空元组。

        Raises:
            KernelError: `secret_scope_closed`，已经关闭。
        """
        if self._closed:
            raise KernelError("secret_scope_closed", "Secret作用域已经关闭")
        return tuple(
            sorted(
                (target, material.name, material.version)
                for target, material in self._values.items()
            )
        )

    def close(self) -> None:
        """清零并丢弃全部材料；可重复调用。"""
        if not self._closed:
            for material in self._values.values():
                material.clear()
            self._values.clear()
            self._closed = True

    def __enter__(self) -> ResolvedSecretEnvironment:
        """进入上下文，返回本对象。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时清零全部材料，不吞掉异常。"""
        self.close()


def resolve_secret_environment(
    bindings: Sequence[SecretVersionBinding],
    provider: SecretProvider,
    *,
    platform: PlatformKind,
) -> ResolvedSecretEnvironment:
    """按执行计划冻结的绑定逐个解析Secret，得到一次进程执行要注入的环境。

    计划里记录的是批准时的名称与版本；Provider现在给出的版本不同就拒绝，不拿新值顶替。
    任何一步失败，已经取得的材料全部清零后再抛出。

    Args:
        bindings: 执行计划里的Secret绑定（名称、版本、注入目标），最多32条。
        provider: 取值的来源。
        platform: 目标平台；Windows的环境变量名不区分大小写，重复目标按折叠后的名字判断。

    Returns:
        拥有全部材料的环境；调用方负责关闭。

    Raises:
        KernelError: `secret_limit_exceeded`，绑定超过32条或值合计超过`MAX_SECRET_BYTES`；
            `secret_target_conflict`，注入目标重复；`secret_provider_invalid`，Provider返回了
            别的名称；`secret_version_changed`，版本与计划不一致；以及Provider自身抛出的错误。
    """
    if len(bindings) > 32:
        raise KernelError("secret_limit_exceeded", "Secret引用超过数量上限")
    values: dict[str, SecretMaterial] = {}
    # 已用过的注入目标比较键（Windows上折叠大小写），用来发现重复目标。
    comparison_targets: set[str] = set()
    # 已取得材料的字节数合计，不得超过`MAX_SECRET_BYTES`。
    total = 0
    try:
        for binding in bindings:
            # Windows的环境变量名不区分大小写，`PATH`与`Path`是同一个注入目标。
            target_key = binding.target.casefold() if platform == "windows" else binding.target
            if target_key in comparison_targets:
                raise KernelError("secret_target_conflict", "Secret注入目标重复")
            comparison_targets.add(target_key)
            material = provider.resolve(binding.name)
            _require_bound_material(material, binding)
            total += len(material.value)
            if total > MAX_SECRET_BYTES:
                material.clear()
                raise KernelError("secret_limit_exceeded", "Secret总字节超过上限")
            values[binding.target] = material
        return ResolvedSecretEnvironment(values)
    except BaseException:
        for material in values.values():
            material.clear()
        raise


def _is_valid_source(source: EnvironmentSecretSource) -> bool:
    """判断一条来源配置的形状是否合法。

    名称以字母开头、最多128个字符（字母、数字、`_`、`.`、`-`）；版本去掉空白后不为空且最多
    128个字符；环境变量名以字母或`_`开头、最多128个字符（字母、数字、`_`）。

    Args:
        source: 一条来源配置。

    Returns:
        三项都合法时返回True，否则返回False。
    """
    return (
        re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,127}", source.name) is not None
        and bool(source.version.strip())
        and len(source.version) <= 128
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", source.environment_variable) is not None
    )


def _require_bound_material(material: SecretMaterial, binding: SecretVersionBinding) -> None:
    """要求Provider给出的材料正是计划绑定的名称与版本；不符时先清零材料再抛出。

    Args:
        material: Provider刚交出的材料。
        binding: 执行计划冻结的绑定。

    Raises:
        KernelError: `secret_provider_invalid`（名称不符）、`secret_version_changed`（版本不符，
            不拿新版本的值顶替批准时的版本）。
    """
    if material.name != binding.name:
        material.clear()
        raise KernelError("secret_provider_invalid", "Secret Provider返回错误引用")
    if material.version != binding.version:
        material.clear()
        raise KernelError("secret_version_changed", "Secret版本已经变化")
