"""Secret发布作用域：把宿主登记的Secret冻结成一份内存快照，执行与公开保护都以它为准。

`SecretPublicationScope`同时是`SecretProvider`（给执行注入用的值）和公开结果保护的实现
（`domain.publication`里的各个Protocol）。同一份快照约束两边：执行拿到的值一定在公开保护
登记的范围内；之后环境里的值即使变化，快照也不变。

材料的归属：作用域从Provider取值后立刻清零Provider交出的那份，自己只保留一份可变副本，
`close()`时清零；`resolve`交出的每份副本归调用方清零。明文不写入磁盘、日志或错误消息，
`publication_context()`只给出名称与版本。

本模块只做检查：发现受保护的值就拒绝，不替换正文；内容超过资源上限（字节、节点、深度、
工作量）时同样拒绝，不做部分检查。替换式脱敏见`redaction`与`guard`。
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, Self, TypeGuard
from uuid import UUID, uuid4

from pydantic import JsonValue

from harnessix.domain.errors import KernelError
from harnessix.domain.publication import BinaryStreamDecoder, PublicTextStep
from harnessix.execution.contracts import SecretVersionBinding
from harnessix.secrets.provider import MAX_SECRET_BYTES, SecretMaterial, SecretProvider
from harnessix.secrets.redaction import secret_patterns

# 一个作用域（或一次`require`）接受的绑定条数上限：1024 条，含同名重复的绑定。
MAX_SCOPE_BINDINGS = 1024
# 一个作用域去重后的Secret名称数上限：32 个。
MAX_SCOPE_NAMES = 32
# 由全部值派生的匹配模式（原值及其各种编码）的总字节上限：2 MiB（2097152 字节）。
MAX_PATTERN_BYTES = 2 * 1024 * 1024


class SecretVersionReference(Protocol):
    """仅材料身份，不把模型凭据伪装成Process环境注入目标。"""

    @property
    def name(self) -> str:
        """Secret的逻辑名称。"""
        ...

    @property
    def version(self) -> str:
        """登记时冻结的版本标识。"""
        ...


def _unavailable() -> KernelError:
    """构造`trusted_action_secret_unavailable`错误；消息固定，不含名称、版本或明文。

    Returns:
        新的`KernelError`。
    """
    return KernelError("trusted_action_secret_unavailable", "Action输出缺少匹配的Secret保护能力")


def _capture_material(
    provider: SecretProvider, binding: SecretVersionReference, remaining: int
) -> SecretMaterial:
    """从Provider取一份材料，核对身份与形状后返回作用域自己的副本。

    Provider交出的那份在返回前清零，无论成功还是失败（类型不对或超过`MAX_SECRET_BYTES`的
    对象不去改写）。任何失败——包括Provider抛出的异常——都收敛为同一个错误，不带原因，
    避免异常文本带出明文。

    Args:
        provider: 宿主的Secret Provider。
        binding: 要取的Secret的名称与冻结版本。
        remaining: 本作用域还可以接收的字节数。

    Returns:
        作用域自己的一份材料副本（新的`bytearray`），归作用域所有。

    Raises:
        KernelError: Provider抛出任何`Exception`，或交出的材料身份、类型、长度不符时，统一为
            `trusted_action_secret_unavailable`；`BaseException`（如取消）原样传播。
    """
    raw = None
    try:
        raw = provider.resolve(binding.name)
        if not _is_expected_material(raw, binding, remaining):
            raise _unavailable()
        return SecretMaterial(raw.name, raw.version, bytearray(raw.value))
    except Exception:
        raise _unavailable() from None
    finally:
        # 成功与失败都清零Provider交出的那份；类型不对或值超过`MAX_SECRET_BYTES`字节的对象不去改写。
        if (
            type(raw) is SecretMaterial
            and type(raw.value) is bytearray
            and len(raw.value) <= MAX_SECRET_BYTES
        ):
            raw.clear()


def _is_expected_material(
    raw: object, binding: SecretVersionReference, remaining: int
) -> TypeGuard[SecretMaterial]:
    """判断Provider交出的对象是否是登记的那份材料，并且形状可以接收。

    要求：类型确是`SecretMaterial`；名称与版本等于绑定；值确是`bytearray`，长度在 4 到
    `remaining`字节之间，且不含NUL字节。

    Args:
        raw: Provider交出的对象，不可信。
        binding: 登记的名称与版本。
        remaining: 本作用域还可以接收的字节数。

    Returns:
        全部条件成立时返回True（并据此把`raw`的类型收窄为`SecretMaterial`），否则返回False。
    """
    return (
        type(raw) is SecretMaterial
        and (raw.name, raw.version) == (binding.name, binding.version)
        and type(raw.value) is bytearray
        and 4 <= len(raw.value) <= remaining
        and b"\0" not in raw.value
    )


# 一次检查的资源上限：累计扫描的UTF-8字节数、JSON节点数、嵌套深度，以及模式比较的总工作量
# （计法见_ScanBudget.scan_bytes）。超过任何一项都以trusted_action_output_limit拒绝。
# 累计扫描的UTF-8字节上限：1 MiB（1048576 字节）。
MAX_SCAN_BYTES = 1024 * 1024
# JSON节点数的默认上限：10256 个（键与值各计 1 个）；JSONL与模型请求的检查把它放宽为
# `MAX_SCAN_BYTES`。
MAX_SCAN_NODES = 10256
# 嵌套深度上限：根节点为第 1 层，超过第 64 层即拒绝。
MAX_SCAN_DEPTH = 64
# 模式比较的总工作量上限：64 Mi（67108864）个计量单位，单位见`_ScanBudget.scan_bytes`。
MAX_SCAN_WORK = 64 * 1024 * 1024


@dataclass
class _ScanBudget:
    """一次检查的资源计数器；同一次检查里的全部节点、文本与模式共用一个实例。

    Attributes:
        checkpoint: 取消或期限检查点，每个节点、每个模式比较前后调用。
        nodes: 已访问的JSON节点数。
        size: 已计入的UTF-8字节数。
        work: 已花费的模式比较工作量。
        max_nodes: 节点数上限的覆盖值；None时用`MAX_SCAN_NODES`。
    """

    checkpoint: Callable[[], None]
    nodes: int = 0
    size: int = 0
    work: int = 0
    max_nodes: int | None = None

    @property
    def node_limit(self) -> int:
        """本次检查生效的节点数上限。"""
        return MAX_SCAN_NODES if self.max_nodes is None else self.max_nodes

    def step(self, depth: int) -> None:
        """进入一个节点：调用检查点并计数，节点数或深度超限时拒绝。

        Args:
            depth: 节点所在层数，根节点为 1。

        Raises:
            KernelError: 节点数超过`node_limit`或深度超过`MAX_SCAN_DEPTH`时为
                `trusted_action_output_limit`。
        """
        self.checkpoint()
        self.nodes += 1
        if self.nodes > self.node_limit or depth > MAX_SCAN_DEPTH:
            self.reject()

    @staticmethod
    def reject() -> None:
        """以`trusted_action_output_limit`拒绝：内容超过资源上限，检查没有做完。"""
        raise KernelError("trusted_action_output_limit", "Action输出投影超过资源上限")

    def scan(self, text: str, patterns: tuple[bytes, ...], *, account_size: bool = True) -> None:
        """在一段文本里查找全部模式，命中即以`trusted_action_secret_leak`拒绝。

        Args:
            text: 要扫描的文本。
            patterns: 由受保护Secret派生的字节模式。
            account_size: 是否把这段文本计入累计字节数。对已经计过的内容再扫描一遍（例如
                整体序列化结果）时传False，此时只要求这一段自身不超过`MAX_SCAN_BYTES`。

        Raises:
            KernelError: 命中模式时为`trusted_action_secret_leak`；超过字节或工作量上限时为
                `trusted_action_output_limit`；文本不能按UTF-8编码（含孤立代理字符）时为
                `trusted_action_output_mismatch`。
        """
        remaining = MAX_SCAN_BYTES - self.size if account_size else MAX_SCAN_BYTES
        if len(text) > remaining:
            self.reject()
        try:
            encoded = text.encode("utf-8")
        except UnicodeError:
            raise KernelError("trusted_action_output_mismatch", "公开结果类型无效") from None
        self.scan_bytes(encoded, patterns, account_size=account_size)

    def scan_bytes(
        self, encoded: bytes, patterns: tuple[bytes, ...], *, account_size: bool = True
    ) -> None:
        """二进制流无需UTF8解码；原JSON和解码字节共用工作量计数。

        对每个模式：调用检查点，按“文本长度 + 模式长度”（模式比文本长时只计 1）累计工作量，
        再查找该模式。

        Args:
            encoded: 要扫描的字节。
            patterns: 由受保护Secret派生的字节模式。
            account_size: 是否把这段字节计入累计字节数；含义同`scan`。

        Raises:
            KernelError: 命中模式时为`trusted_action_secret_leak`；超过字节或工作量上限时为
                `trusted_action_output_limit`。
        """
        remaining = MAX_SCAN_BYTES - self.size if account_size else MAX_SCAN_BYTES
        if account_size:
            self.size += len(encoded)
        if len(encoded) > remaining or self.size > MAX_SCAN_BYTES:
            self.reject()
        for pattern in patterns:
            self.checkpoint()
            # 计入实际比较量：比模式短的文本不可能包含它，查找立即结束，只计1。此前每个短键、短值
            # 都按“文本+模式”计，长凭据下约5.8万个节点的Grep存档（不到1 MiB）就超过工作上限，
            # 整个Turn以public_output_limit终止（Beta Issue #37）。每个节点、每个模式仍逐一检查。
            self.work += len(encoded) + len(pattern) if len(pattern) <= len(encoded) else 1
            if self.work > MAX_SCAN_WORK:
                self.reject()
            if pattern in encoded:
                raise KernelError("trusted_action_secret_leak", "Action输出包含受保护Secret")
        self.checkpoint()


def _scan_json_tree(
    value: JsonValue,
    patterns: tuple[bytes, ...],
    checkpoint: Callable[[], None],
    *,
    budget: _ScanBudget | None = None,
) -> None:
    """有界原生树扫描与快照生命周期分离，预算作用于全部键、标量和模式。

    先逐个检查键与标量（数字、布尔和null按其JSON文本检查），再把整棵树按规范JSON序列化后
    整体检查一遍。只接受原生JSON类型，其余以`trusted_action_output_mismatch`拒绝。

    遍历用显式栈：每弹出一个节点先计入预算（节点数与深度），容器把子节点压栈，键与标量按文本
    查找全部模式。任一受保护值出现时抛出`trusted_action_secret_leak`；超过任何资源上限时抛出
    `trusted_action_output_limit`，不做部分检查。

    Args:
        value: 待公开的JSON值。
        patterns: 由受保护Secret派生的字节模式。
        checkpoint: 取消或期限检查点；它抛出的异常原样传播。
        budget: 与调用方共用的资源计数器；None时新建一个，使用默认节点上限。
    """
    budget = budget or _ScanBudget(checkpoint)
    # 待访问的（节点，层数）；根节点为第 1 层。
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        budget.step(depth)
        if type(node) is dict or type(node) is list:
            _push_children(stack, node, depth, budget)
        else:
            budget.scan(_scalar_text(node), patterns)
    checkpoint()
    # 树已被原生预算验证；规范JSON再检查结构边界，避免数字或整段JSON凭据旁路。
    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    budget.scan(serialized, patterns, account_size=False)
    checkpoint()


def _push_children(
    stack: list[tuple[object, int]], node: object, depth: int, budget: _ScanBudget
) -> None:
    """把对象或数组的子节点压栈，压栈前先确认已访问与待访问的节点总数不超过上限。

    对象的每个成员压入两个节点：键与值，键也要扫描。对象的键不是字符串时以
    `trusted_action_output_mismatch`拒绝。

    Args:
        stack: 遍历用的显式栈，元素是（节点，层数）。
        node: 当前的对象或数组。
        depth: 当前节点的层数；子节点为`depth + 1`。
        budget: 本次检查的资源计数器。

    Raises:
        KernelError: 节点总数将超过上限时为`trusted_action_output_limit`；键不是字符串时为
            `trusted_action_output_mismatch`。
    """
    if type(node) is dict:
        if budget.nodes + len(stack) + len(node) * 2 > budget.node_limit:
            budget.reject()
        for key, child in node.items():
            if type(key) is not str:
                raise KernelError("trusted_action_output_mismatch", "公开结果类型无效")
            stack.extend(((key, depth + 1), (child, depth + 1)))
    elif type(node) is list:
        if budget.nodes + len(stack) + len(node) > budget.node_limit:
            budget.reject()
        stack.extend((child, depth + 1) for child in node)


def _scalar_text(node: object) -> str:
    """返回标量被扫描的文本：字符串原样，null、布尔与浮点数用JSON文本，整数用十进制文本。

    Args:
        node: 一个非容器节点。

    Returns:
        用于查找模式的文本。

    Raises:
        KernelError: `trusted_action_output_mismatch`；不是原生JSON标量，整数超过128位，
            或浮点数不是有限值。
    """
    if type(node) is str:
        return node
    if node is None or type(node) is bool:
        return json.dumps(node)
    if type(node) is int and node.bit_length() <= 128:
        return str(node)
    if type(node) is float and math.isfinite(node):
        return json.dumps(node, allow_nan=False)
    raise KernelError("trusted_action_output_mismatch", "公开结果类型无效")


def _unique_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    """`json.loads`的对象钩子：拒绝重复的键，避免后一个键遮住前一个键的值而漏检。

    Args:
        pairs: 一个JSON对象按出现顺序的键值对。

    Returns:
        由这些键值对组成的字典。

    Raises:
        ValueError: 出现重复的键时抛出（调用方换成`trusted_action_output_mismatch`）。
    """
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("重复JSON键")
        result[key] = value
    return result


def _scan_jsonl(
    body: bytes, patterns: tuple[bytes, ...], checkpoint: Callable[[], None]
) -> _ScanBudget:
    """检查一段JSONL：先查全文原文，再逐行解析并检查每个键与值；返回用过的预算供后续共用。

    节点数上限放宽到`MAX_SCAN_BYTES`，即实际只由累计字节上限约束；深度与工作量上限不变。

    Args:
        body: 完整的JSONL原字节，不超过`MAX_SCAN_BYTES`。
        patterns: 由受保护Secret派生的字节模式。
        checkpoint: 取消与期限检查点。

    Returns:
        本次检查用过的资源计数器，供随后检查解码出的二进制流时共用工作量。

    Raises:
        KernelError: 命中模式时为`trusted_action_secret_leak`；超限时为
            `trusted_action_output_limit`；不是UTF-8、某行不是JSON或有重复键时为
            `trusted_action_output_mismatch`。
    """
    if type(body) is not bytes or len(body) > MAX_SCAN_BYTES:
        _ScanBudget.reject()
    budget = _ScanBudget(checkpoint, max_nodes=MAX_SCAN_BYTES)
    checkpoint()
    try:
        text = body.decode("utf-8")
        budget.scan(text, patterns, account_size=False)
        for line in text.splitlines():
            checkpoint()
            value = json.loads(line, object_pairs_hook=_unique_object)
            _scan_json_tree(value, patterns, checkpoint, budget=budget)
    except (ValueError, UnicodeError, RecursionError):
        raise KernelError("trusted_action_output_mismatch", "公开结果类型无效") from None
    checkpoint()
    return budget


def _assert_binary_jsonl(
    body: bytes,
    patterns: tuple[bytes, ...],
    decoder: BinaryStreamDecoder,
    checkpoint: Callable[[], None],
) -> None:
    """在已检查原JSON预算内调用受信解码桥，二进制字节不要求UTF8。

    流程：先按`_scan_jsonl`检查原JSONL；再用`decoder`解出二进制流，要求结果是最多 2 个`bytes`
    组成的元组、合计不超过`MAX_SCAN_BYTES`；最后逐个流查找模式，与原JSONL共用工作量计数。

    Args:
        body: 完整的JSONL原字节。
        patterns: 由受保护Secret派生的字节模式。
        decoder: 受信Artifact层提供的解码函数。
        checkpoint: 取消与期限检查点。

    Raises:
        KernelError: 命中模式时为`trusted_action_secret_leak`；解码结果形状不符或超限时为
            `trusted_action_output_limit`；原JSONL不合规时为`trusted_action_output_mismatch`。
    """
    budget = _scan_jsonl(body, patterns, checkpoint)
    checkpoint()
    streams = decoder(body, checkpoint)
    checkpoint()
    if (
        type(streams) is not tuple
        or len(streams) > 2
        or any(type(stream) is not bytes for stream in streams)
        or sum(map(len, streams)) > MAX_SCAN_BYTES
    ):
        _ScanBudget.reject()
    for stream in streams:
        budget.scan_bytes(stream, patterns, account_size=False)
    checkpoint()


def _capture_scope_materials(
    bindings: Sequence[SecretVersionReference], provider: SecretProvider
) -> dict[str, SecretMaterial]:
    """按身份去重并限制原材料池；任何捕获失败都清零已接收材料。

    同名绑定只取一次；同名而版本不同时拒绝，防止同一名称在一个作用域里对应两份值。

    Args:
        bindings: 宿主登记的绑定，可以含同名重复项。
        provider: 宿主的Secret Provider。

    Returns:
        名称到作用域自有材料的映射；全部值合计不超过`MAX_SECRET_BYTES`字节。

    Raises:
        KernelError: 同名不同版本、名称超过`MAX_SCOPE_NAMES`、或某份材料取不到时为
            `trusted_action_secret_unavailable`；任何失败（含取消）前已取得的材料都先清零。
    """
    materials: dict[str, SecretMaterial] = {}
    # 已接收材料的字节数合计，用来计算下一份材料允许的最大长度。
    total = 0
    try:
        for binding in bindings:
            existing = materials.get(binding.name)
            if existing is not None:
                if existing.version != binding.version:
                    raise _unavailable()
                continue
            if len(materials) >= MAX_SCOPE_NAMES:
                raise _unavailable()
            material = _capture_material(provider, binding, MAX_SECRET_BYTES - total)
            materials[binding.name] = material
            total += len(material.value)
        return materials
    except BaseException:
        for material in materials.values():
            material.clear()
        raise


def _scope_patterns(materials: dict[str, SecretMaterial]) -> tuple[bytes, ...]:
    """由快照里的全部值派生匹配模式；模式总字节超过`MAX_PATTERN_BYTES`时拒绝建立作用域。

    Args:
        materials: 作用域的全部材料。

    Returns:
        原值及其常见编码形式的字节模式（见`redaction.secret_patterns`）。

    Raises:
        KernelError: 模式总字节超限时为`trusted_action_secret_unavailable`；模式个数超限时为
            `secret_patterns`抛出的`secret_redaction_unsafe`。
    """
    patterns = secret_patterns(tuple(bytes(m.value) for m in materials.values()))
    if sum(map(len, patterns)) > MAX_PATTERN_BYTES:
        raise _unavailable()
    return patterns


def _publication_context(identity: UUID, materials: dict[str, SecretMaterial]) -> dict[str, object]:
    """每次重建无材料值的元数据副本，不暴露Scope持有的可变容器。

    Args:
        identity: 作用域创建时生成的随机标识。
        materials: 作用域的全部材料；只读取名称与版本。

    Returns:
        `{"scope_id": 标识文本, "bindings": [{"name", "version"}, ...]}`，绑定按名称升序。
    """
    return {
        "scope_id": str(identity),
        "bindings": [
            {"name": material.name, "version": material.version}
            for _, material in sorted(materials.items())
        ],
    }


class SecretPublicationScope:
    """显式宿主作用域；不枚举环境、不持久化值，关闭后拒绝解析或公开检查。

    生命周期：构造时一次性从`provider`取齐全部值并派生匹配模式，之后不再访问`provider`；
    作为上下文管理器使用，退出时清零。关闭后每个方法都以
    `trusted_action_secret_unavailable`拒绝。

    本类的检查方法都是同步的、不修改正文；它们抛出`trusted_action_*`错误码，经
    `domain.publication`的`protect_*`协程调用时被换成对应的`public_output_*`错误码。
    """

    def __init__(
        self, bindings: Sequence[SecretVersionReference], provider: SecretProvider
    ) -> None:
        """冻结`bindings`指名的Secret；同名绑定只取一次。

        Args:
            bindings: 宿主登记的Secret名称与版本。
            provider: 宿主的Secret Provider；只在构造时访问。

        Raises:
            KernelError: `trusted_action_secret_unavailable`——绑定超过`MAX_SCOPE_BINDINGS`、
                名称超过`MAX_SCOPE_NAMES`、同名不同版本、Provider给不出与绑定一致的值，或值与
                模式的总字节超过容量；`secret_redaction_unsafe`——派生的模式个数超过
                `redaction.MAX_REDACTION_PATTERNS`（由`secret_patterns`抛出，原样传播）。
                失败时已取得的材料全部清零。
        """
        self._publication_context_id = uuid4()
        self._materials: dict[str, SecretMaterial] = {}
        self._patterns: tuple[bytes, ...] = ()
        self._closed = False
        if len(bindings) > MAX_SCOPE_BINDINGS:
            raise _unavailable()
        try:
            self._materials = _capture_scope_materials(bindings, provider)
            self._patterns = _scope_patterns(self._materials)
        except BaseException:
            self.close()
            raise

    def resolve(self, name: str) -> SecretMaterial:
        """返回执行用独立可清零副本，调用者无法修改公开保护快照。

        Args:
            name: Secret的逻辑名称。

        Returns:
            快照中该名称材料的新副本，归调用方所有，用完须`clear()`。

        Raises:
            KernelError: 作用域已关闭或名称不在快照里时为`trusted_action_secret_unavailable`。
        """
        self._ensure_open()
        material = self._materials.get(name)
        if material is None:
            raise _unavailable()
        return SecretMaterial(material.name, material.version, bytearray(material.value))

    def require(self, bindings: Sequence[SecretVersionBinding]) -> None:
        """正文必须由原冻结name/version材料保护，不以当前新版本代替。

        Args:
            bindings: 执行计划引用的Secret名称与版本。

        Raises:
            KernelError: 作用域已关闭、绑定超过`MAX_SCOPE_BINDINGS`条，或任一绑定的名称不在
                快照里、版本与快照不同时为`trusted_action_secret_unavailable`。
        """
        self._ensure_open()
        if len(bindings) > MAX_SCOPE_BINDINGS or any(
            binding.name not in self._materials
            or self._materials[binding.name].version != binding.version
            for binding in bindings
        ):
            raise _unavailable()

    def assert_safe(
        self,
        value: JsonValue,
        bindings: Sequence[SecretVersionBinding],
        *,
        checkpoint: Callable[[], None],
    ) -> None:
        """扫描原生树与规范JSON；不执行用户钩子或替换正文，所有模式共用工作预算。

        扫描使用快照里全部值派生的模式，而不只是`bindings`里的那些。

        Args:
            value: 待公开的JSON值。
            bindings: 执行计划引用的Secret，必须都在快照里（见`require`）。
            checkpoint: 取消与期限检查点。

        Raises:
            KernelError: `require`的错误码，或`_scan_json_tree`的`trusted_action_*`错误码。
        """
        self.require(bindings)
        _scan_json_tree(value, self._patterns, checkpoint)

    def assert_public_json(self, value: JsonValue, *, checkpoint: Callable[[], None]) -> None:
        """保护宿主登记的全部值，不增加执行计划的Secret注入权限。

        Args:
            value: 待公开的JSON值。
            checkpoint: 取消与期限检查点。

        Raises:
            KernelError: 同`assert_safe`。
        """
        self.assert_safe(value, (), checkpoint=checkpoint)

    def assert_public_request(self, value: JsonValue, *, checkpoint: Callable[[], None]) -> None:
        """模型请求：节点数随历史与字节同比增长，与JSONL全文同例只由1MiB累计字节约束节点数；
        深度、工作量与全部模式检查不变。

        Args:
            value: 发往模型的请求JSON。
            checkpoint: 取消与期限检查点。

        Raises:
            KernelError: 作用域已关闭时为`trusted_action_secret_unavailable`；其余同
                `_scan_json_tree`。
        """
        self.require(())
        budget = _ScanBudget(checkpoint, max_nodes=MAX_SCAN_BYTES)
        _scan_json_tree(value, self._patterns, checkpoint, budget=budget)

    def assert_public_jsonl(self, body: bytes, *, checkpoint: Callable[[], None]) -> None:
        """检查全部原始JSONL与解码键值；仅预览不能授权Artifact全文。

        Args:
            body: 完整的JSONL原字节。
            checkpoint: 取消与期限检查点。

        Raises:
            KernelError: 作用域已关闭时为`trusted_action_secret_unavailable`；其余同`_scan_jsonl`。
        """
        self._ensure_open()
        _scan_jsonl(body, self._patterns, checkpoint)

    def assert_public_binary_jsonl(
        self, body: bytes, decoder: BinaryStreamDecoder, *, checkpoint: Callable[[], None]
    ) -> None:
        """原JSON和正式解码双流共享预算，检查同一流跨Chunk值。

        Args:
            body: 完整的JSONL原字节。
            decoder: 受信Artifact层提供的解码函数。
            checkpoint: 取消与期限检查点。

        Raises:
            KernelError: 作用域已关闭时为`trusted_action_secret_unavailable`；其余同
                `_assert_binary_jsonl`。
        """
        self._ensure_open()
        _assert_binary_jsonl(body, self._patterns, decoder, checkpoint)

    def begin_public_text_step(self, *, checkpoint: Callable[[], None]) -> PublicTextStep:
        """为一个模型步骤创建流式文本检查器；作用域关闭后，该步骤的后续调用同样被拒绝。

        Args:
            checkpoint: 取消与期限检查点；创建前调用一次。

        Returns:
            共用本作用域模式的`SecretTextStep`。

        Raises:
            KernelError: 作用域已关闭时为`trusted_action_secret_unavailable`。
        """
        from harnessix.secrets.text_publication import SecretTextStep

        self._ensure_open()
        checkpoint()
        return SecretTextStep(self._patterns, self._ensure_open)

    def publication_context(self) -> dict[str, object]:
        """冻结快照的独立身份与版本元数据；没有材料值，不据此重新授权旧正文。

        Returns:
            新建的字典，结构见`_publication_context`。

        Raises:
            KernelError: 作用域已关闭时为`trusted_action_secret_unavailable`。
        """
        self._ensure_open()
        return _publication_context(self._publication_context_id, self._materials)

    def output_redaction_values(self) -> tuple[bytes, ...]:
        """仅提供持久前保护原值副本；不授予目标进程任何环境注入权限。

        Returns:
            每个Secret值的不可变`bytes`副本；`close()`无法清零这些副本，调用方不得长期保留。

        Raises:
            KernelError: 作用域已关闭时为`trusted_action_secret_unavailable`。
        """
        self._ensure_open()
        return tuple(bytes(material.value) for material in self._materials.values())

    def close(self) -> None:
        """幂等清零可变材料并丢弃模式；不承诺Python不可变副本已被完全擦除。"""
        if not self._closed:
            for material in self._materials.values():
                material.clear()
            self._materials.clear()
            self._patterns = ()
            self._closed = True

    def _ensure_open(self) -> None:
        """要求作用域尚未关闭。

        Raises:
            KernelError: 已关闭时为`trusted_action_secret_unavailable`。
        """
        if self._closed:
            raise _unavailable()

    def __enter__(self) -> Self:
        """进入上下文并返回本作用域；已关闭时以`trusted_action_secret_unavailable`拒绝。"""
        self._ensure_open()
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时清零材料（见`close`），不吞掉异常。"""
        self.close()
