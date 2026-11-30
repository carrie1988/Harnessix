"""Harbor执行方式：把零自动重试的Job目录导入为一个组别的全部槽位，并提供奖励判分器。

导入只读冻结输入锁和原始结果，不读日志或异常正文，不联网、不重跑；缺失结果保留为missing。
智能体专属字段由按智能体名称选择的解析器给出，只进入system_refs。

Harbor 0.25.0的Job目录形状（本模块只读取其中列出的文件）：
- `<Job>/lock.json`：冻结输入锁，含`schema_version`、`created_at`、`harbor.version`、
  `retry.max_retries`与每个试次的输入锁列表`trials`（本模块读取其中的`task.name`、
  `task.digest`、`agent`与`environment`，并以整个试次锁的摘要匹配结果目录）；
- `<Job>/result.json`：Job结果，含Job的`id`、`n_total_trials`、`finished_at`、`stats.n_retries`；
- `<Job>/<试次目录>/lock.json`与`result.json`：单个试次的输入锁与结果；
- `<试次目录>/verifier/`下的奖励与判分报告，`<试次目录>/agent/environment.json`运行环境记录。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from evalkit.contracts import (
    ArmSpec,
    ArtifactRef,
    GraderSpec,
    RunPlan,
    Score,
    TrialRecord,
    TrialStatus,
    Usage,
)
from evalkit.errors import EvalkitError
from evalkit.files import artifact_ref, read_artifact, read_json_object

# 唯一接受的Harbor版本，必须等于Job输入锁中的`harbor.version`；适配器基于这一版本的
# 已安装接口验证，升级前需重新验证结果合同。
HARBOR_VERSION = "0.25.0"
# 试次`result.json`登记为制品时使用的名称；奖励判分器与逐步记录导出按这个名称查找它。
RESULT_ARTIFACT = "harbor_result"
# Harbor验收写在verifier/下的小文件；按存在登记，判分器可按名读取。
# 键是`verifier/`下的文件名，值是登记的制品名称。
VERIFIER_ARTIFACTS = {
    "reward.txt": "harbor_verifier_reward_txt",
    "reward.json": "harbor_verifier_reward_json",
    "report.json": "harbor_verifier_report",
}
# Harbor输入锁、结果、验收文件与运行环境记录的大小上限，单位是字节（8 MiB）。
_MAX_SOURCE_BYTES = 8 * 1024 * 1024
# SWE-bench补丁是整个仓库的改动，可含二进制文件；超过上限的智能体制品只影响本试次（见_record）。
# 单位是字节（64 MiB），与官方判分器（`integrations/swebench/official_grader.py`）读取补丁的
# 上限相同。
_MAX_AGENT_ARTIFACT_BYTES = 64 * 1024 * 1024
# executor_refs中的键：值为因超过`_MAX_AGENT_ARTIFACT_BYTES`而没有登记的智能体制品名称，
# 以英文逗号分隔；官方判分器据此把补丁缺失记为超限而不是读取失败。
OVERSIZED_ARTIFACTS_REF = "oversized_artifacts"
# executor_refs中Harbor为一次试次分配的唯一标识。
TRIAL_REF = "harbor_trial_id"
# 智能体适配器在安装阶段写入agent/的任务环境系统信息（integrations/harbor/environment_facts.py）；
# 文件不合规时只是不记录，不中止导入。
ENVIRONMENT_FILE = "environment.json"
# 运行环境记录的`spec_version`；版本不同的记录被忽略。
ENVIRONMENT_SPEC = "evalkit.agent-environment/v1"
# 运行环境记录登记为制品时使用的名称。
ENVIRONMENT_ARTIFACT = "harbor_agent_environment"
# executor_refs中的键：智能体实际运行的操作系统，例如`Debian GNU/Linux 12`。
AGENT_OS_REF = "agent_os"
# executor_refs中的键：智能体实际运行的CPU架构，例如`x86_64`。
AGENT_ARCH_REF = "agent_arch"
# 运行环境记录的字段名 → executor_refs的键；`source`为`runtime`（运行时探测）或
# `task_image`（事后用任务镜像补读）。
_ENVIRONMENT_REFS = {"os": AGENT_OS_REF, "arch": AGENT_ARCH_REF, "source": "environment_source"}
# 评测主机的系统、内核与架构字段；取到的值以空格连接为executor_refs的`host_os`。
_HOST_FIELDS = ("host_os", "host_kernel", "host_arch")
# Harbor异常类型名的格式：ASCII字母开头的标识符，至多 128 个字符；只有类型名进入
# executor_refs，防止异常正文或其他任意文本混入。
_EXCEPTION_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,127}")
# 归因于智能体（被测系统）的Harbor异常类型：非零退出码、安全拒绝、超时。
# 不在其中的异常类型一律视为基础设施失败。
_AGENT_EXCEPTIONS = frozenset(
    {"NonZeroAgentExitCodeError", "AgentSafetyRefusalError", "AgentTimeoutError"}
)


@dataclass(frozen=True)
class AgentResult:
    """智能体专属解析结果。status为None表示智能体自身报告正常结束，由通用规则决定。

    由`HarborResultParser.parse`为每个有结果的试次创建一次，`_record`读取后合并进试次记录；
    创建后不可变。

    Attributes:
        status: 智能体自报的试次状态；`None`或`completed`时由通用规则（Harbor异常类型与
            智能体名称）决定状态；其他取值优先于智能体异常，但不优先于基础设施异常与超时
            （判定顺序见`_status`）。
        reason: 与`status`配套的原因码；`None`时以`status`的取值作为原因码。
        usage: 智能体自报的用量；`None`时改用Harbor结果中的Token数，完整性记为`partial`。
        artifact_files: 制品名称 → 试次目录内的文件路径；超过 64 MiB 的文件不登记，
            名称记入executor_refs的`oversized_artifacts`。默认没有制品。
        system_refs: 被测系统自报的引用（键为小写蛇形标识），原样写入试次的`system_refs`。
    """

    status: TrialStatus | None = None
    reason: str | None = None
    usage: Usage | None = None
    artifact_files: Mapping[str, Path] = field(default_factory=dict)
    system_refs: Mapping[str, str] = field(default_factory=dict)


class HarborResultParser(Protocol):
    """按Harbor结果中的智能体名称选择。unique_refs中的引用在同一Job内必须唯一。

    由被测系统一侧实现（例如`integrations.harnessix_eval.harbor_parser.HarnessixResultParser`），
    命令行以`--parser 模块:类`加载并无参数实例化。

    Attributes:
        agent_name: 本解析器处理的智能体名称，与试次结果的`agent_info.name`相等时被选中。
        unique_refs: `system_refs`中的键；同一Job内这些键的值不得重复，防止同一次系统运行
            被计为多个独立试次（例如Harnessix的`turn_id`）。
    """

    agent_name: str
    unique_refs: tuple[str, ...]

    def parse(self, trial_dir: Path, result: Mapping[str, Any]) -> AgentResult:
        """从一个试次目录与结果中提取智能体专属的状态、用量、制品与引用。

        Args:
            trial_dir: 试次目录（位于Job目录内）。
            result: 已读取的试次`result.json`对象。

        Returns:
            智能体专属解析结果；没有可提取的信息时返回全部默认值的`AgentResult()`。

        Raises:
            ValueError: 结果不合规时抛出；`import_harbor_job`把它转换为`harbor_source_invalid`。
        """
        ...


# ---------------------------------------------------------------- 源证据读取


def _object(value: Any) -> dict[str, Any]:
    """把Harbor源字段规整为字典，供链式`.get`读取。

    Args:
        value: Harbor JSON中的一个字段值。

    Returns:
        `value`为`None`时返回空字典；是字典时原样返回。

    Raises:
        ValueError: `value`既不是`None`也不是字典时抛出。
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Harbor源字段必须为对象")
    return value


def _digest(value: Any) -> str:
    """计算任意JSON值的规范摘要，用于比较输入锁与执行配置。

    编码规则：键排序、紧凑分隔、保留非ASCII字符、拒绝NaN与无穷大，再取UTF-8字节的SHA-256。

    Args:
        value: 由JSON解析得到的值。

    Returns:
        64 个小写十六进制字符，不带`sha256:`前缀。

    Raises:
        ValueError: 值包含NaN或无穷大时抛出。
    """
    body = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(body.encode()).hexdigest()


def _time(value: Any, source_timezone: str | None) -> datetime | None:
    """把Harbor的ISO 8601时间解析为带时区的时间。

    流程：
    1. `value`为`None`时返回`None`；
    2. 按ISO 8601解析；带时区的时间原样返回；
    3. 不带时区时必须给出`source_timezone`，按该时区解释；夏令时切换造成本地时间重复或
       不存在（两种`fold`得到的UTC偏移不同）时拒绝猜测。

    Args:
        value: Harbor JSON中的时间字符串，或`None`。
        source_timezone: Harbor写出不带时区的时间时所用的IANA时区名，例如`UTC`；
            `None`表示没有提供。

    Returns:
        带时区的时间；`value`为`None`时返回`None`。

    Raises:
        EvalkitError: 时间不带时区且没有提供`source_timezone`时抛出，错误码
            `harbor_timezone_required`。
        ValueError: 时间格式无效，或本地时间存在夏令时歧义时抛出。
        TypeError: `value`不是字符串时抛出。
        KeyError: 时区名不存在时由`ZoneInfo`抛出（`ZoneInfoNotFoundError`）。
    """
    if value is None:
        return None
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        if source_timezone is None:
            raise EvalkitError("harbor_timezone_required", "Harbor时间缺少时区；需显式指定源时区")
        zone = ZoneInfo(source_timezone)
        first, second = result.replace(tzinfo=zone, fold=0), result.replace(tzinfo=zone, fold=1)
        if first.utcoffset() != second.utcoffset():
            raise ValueError("Harbor时间存在夏令时歧义")
        result = first
    return result


def _require_supported_job(lock: dict[str, Any], job: dict[str, Any]) -> None:
    """确认Job已经结束、版本受支持，且明确没有自动重试。

    有自动重试的Job中同一槽位会有多次尝试，只导入最后一次结果会隐藏失败的尝试，因此拒绝。

    Args:
        lock: Job的`lock.json`对象。
        job: Job的`result.json`对象。

    Raises:
        EvalkitError: Job没有`finished_at`时为`harbor_job_incomplete`；锁中的重试上限或结果中的
            实际重试次数不是整数 0（布尔值也不接受）时为`harbor_retries_unsupported`。
        ValueError: 输入锁的`schema_version`不是 3 或Harbor版本不是`HARBOR_VERSION`时抛出。
    """
    if not job.get("finished_at"):
        raise EvalkitError("harbor_job_incomplete", "Harbor运行尚未结束，不能导入")
    if lock.get("schema_version") != 3 or _object(lock.get("harbor")).get("version") != (
        HARBOR_VERSION
    ):
        raise ValueError("Harbor输入锁版本不受支持")
    budget = _object(lock.get("retry")).get("max_retries")
    retries = _object(job.get("stats")).get("n_retries")
    if type(budget) is not int or budget != 0 or type(retries) is not int or retries != 0:
        raise EvalkitError("harbor_retries_unsupported", "只接受明确零自动重试的Harbor运行")


# ---------------------------------------------------------------- 冻结锁与计划槽位


def _harbor_arm(plan: RunPlan, arm_id: str) -> ArmSpec:
    """取计划中执行方式为Harbor的组别。

    Args:
        plan: 已冻结的运行计划。
        arm_id: 要导入的组别ID。

    Returns:
        计划中的该组别。

    Raises:
        EvalkitError: 组别不在计划内或执行方式不是`harbor`时抛出，错误码`harbor_arm_invalid`。
    """
    arm = next((arm for arm in plan.arms if arm.arm_id == arm_id), None)
    if arm is None or arm.executor != "harbor":
        raise EvalkitError("harbor_arm_invalid", "组别不在计划内或执行方式不是Harbor")
    return arm


def _bind_slots(trial_locks: list[Any], plan: RunPlan, arm_id: str) -> list[int]:
    """冻结锁中的每个试次对应计划的一个槽位；同一任务的第k次出现即第k次重复。

    流程：
    1. 按输入锁顺序遍历：任务名必须是计划条目，任务摘要必须等于条目摘要；
    2. 同一任务第k次出现（从 0 数起）即重复序号k，不得达到`attempts_per_item`；
    3. 由（组别、条目、重复序号）查出计划槽位编号；
    4. 遍历结束后，每个计划条目都必须恰好出现`attempts_per_item`次。

    Args:
        trial_locks: Job输入锁中的`trials`列表，顺序即Harbor的冻结顺序。
        plan: 已冻结的运行计划。
        arm_id: 本Job对应的组别ID。

    Returns:
        与`trial_locks`逐个对应的计划槽位编号列表。

    Raises:
        ValueError: 任务不在计划内、摘要不符、重复次数超出计划，或Job没有覆盖计划的全部条目
            与重复时抛出。
        KeyError: 试次锁缺少`task.name`或`task.digest`时抛出。
    """
    items = {item.item_id: item for item in plan.dataset.items}
    slots = {key: index for index, key in enumerate(plan.slots())}
    # 每个任务名已经出现的次数，即下一次出现时的重复序号。
    attempts: dict[str, int] = defaultdict(int)
    bound = []
    for trial_lock in trial_locks:
        task = _object(_object(trial_lock).get("task"))
        name = task["name"]
        item = items.get(name)
        if item is None or item.item_digest != task["digest"]:
            raise ValueError("Harbor任务不在计划内或任务摘要与计划不一致")
        attempt = attempts[name]
        attempts[name] += 1
        if attempt >= plan.attempts_per_item:
            raise ValueError("Harbor重复次数超出计划")
        bound.append(slots[(arm_id, name, attempt)])
    if any(attempts[item_id] != plan.attempts_per_item for item_id in items):
        raise ValueError("Harbor Job未覆盖计划的全部条目和重复")
    return bound


def _collect_results(
    job_dir: Path, trial_locks: list[Any], job_id: UUID
) -> dict[int, tuple[Path, dict[str, Any]]]:
    """按试次锁摘要把结果目录分配给冻结槽位；多余、重复或身份不符的结果直接拒绝。

    流程：
    1. 按输入锁顺序为每个试次锁计算摘要，相同摘要（同一任务的多次重复）的下标排成队列；
    2. 列出Job目录的直接子项，超过 11000 个时拒绝，避免扫描无界目录；
    3. 按目录名排序遍历含`result.json`的子目录（不含的子目录跳过，对应槽位之后记为缺失）：
       子目录不能是符号链接；读取其`lock.json`，按摘要从队列取出最早的未分配下标，
       队列为空表示结果不在输入锁中或重复，拒绝；
    4. 读取`result.json`并核对与Job、目录、输入锁的绑定（`_validate_binding`）；
       Harbor试次身份`id`在Job内不得重复。
    相同输入锁的重复试次按目录名顺序稳定匹配，不把重复序号解释为随机种子或调度顺序。

    Args:
        job_dir: Job目录。
        trial_locks: Job输入锁中的`trials`列表。
        job_id: Job结果中的Job身份。

    Returns:
        输入锁下标 → (试次目录, 试次结果对象)；没有结果的下标不出现。

    Raises:
        ValueError: 目录过多、试次目录是符号链接、结果多余或重复、绑定不符时抛出。
        EvalkitError: 试次的`lock.json`或`result.json`不可读或不是JSON对象时抛出，
            错误码`file_invalid`。
        KeyError: 试次结果缺少`id`、`trial_name`或`task_name`时抛出。
    """
    # 输入锁摘要 → 尚未分配结果的输入锁下标，按输入锁顺序排列。
    available: dict[str, deque[int]] = defaultdict(deque)
    for index, trial_lock in enumerate(trial_locks):
        available[_digest(_object(trial_lock))].append(index)
    children = list(job_dir.iterdir())
    if len(children) > 11_000:
        raise ValueError("Harbor运行目录超出边界")
    collected: dict[int, tuple[Path, dict[str, Any]]] = {}
    # 已出现的Harbor试次身份，用来拒绝同一身份的重复结果。
    identities: set[str] = set()
    for child in sorted(children):
        if not child.is_dir() or not (child / "result.json").exists():
            continue
        if child.is_symlink():
            raise ValueError("Harbor试次目录不能是链接")
        trial_lock = read_json_object(child / "lock.json", _MAX_SOURCE_BYTES)
        indexes = available[_digest(trial_lock)]
        if not indexes:
            raise ValueError("Harbor结果不在冻结输入锁中或出现重复结果")
        result = read_json_object(child / "result.json", _MAX_SOURCE_BYTES)
        _validate_binding(child, result, trial_lock, job_id)
        if result["id"] in identities:
            raise ValueError("Harbor试次身份重复")
        identities.add(result["id"])
        collected[indexes.popleft()] = (child, result)
    return collected


def _validate_binding(
    child: Path, result: dict[str, Any], trial_lock: dict[str, Any], job_id: UUID
) -> None:
    """核对一个试次结果确实属于本Job、本目录与其输入锁。

    核对项：结果中的`config.job_id`等于Job身份，`trial_name`等于目录名；输入锁`agent`与
    `environment`两节的每个键，在结果`config`同名节中的值按规范摘要相等；`task_name`等于
    输入锁的任务名；`verifier_result.rewards`的每个值都是整数或浮点数（布尔值不接受）。

    Args:
        child: 试次目录。
        result: 试次的`result.json`对象。
        trial_lock: 试次目录中的`lock.json`对象。
        job_id: Job结果中的Job身份。

    Raises:
        ValueError: 任一核对项不满足时抛出。
        KeyError: 结果缺少`trial_name`或`task_name`，或输入锁缺少`task.name`时抛出。
    """
    config = _object(result.get("config"))
    if config.get("job_id") != str(job_id) or result["trial_name"] != child.name:
        raise ValueError("Harbor结果与运行目录身份不匹配")
    for section in ("agent", "environment"):
        actual = _object(config.get(section))
        if any(
            _digest(actual.get(key)) != _digest(value)
            for key, value in _object(trial_lock.get(section)).items()
        ):
            raise ValueError("Harbor结果执行配置与冻结锁不一致")
    if result["task_name"] != _object(trial_lock.get("task"))["name"]:
        raise ValueError("Harbor任务与冻结锁不匹配")
    rewards = _object(_object(result.get("verifier_result")).get("rewards"))
    if any(type(value) not in (int, float) for value in rewards.values()):
        raise ValueError("Harbor奖励不是数值")


# ---------------------------------------------------------------- 试次记录


def _status(
    exception_type: str | None, agent_name: str | None, parsed: AgentResult
) -> tuple[TrialStatus, str]:
    """基础设施异常优先；其次超时、智能体自报失败、智能体异常退出，最后才是正常完成。

    判定顺序（先满足的先返回）：
    1. 有异常且不属于智能体异常 → `infra_error`/`harbor_infrastructure_error`；
    2. 异常为`AgentTimeoutError` → `timeout`/`deadline_exceeded`；
    3. 解析器自报了`completed`以外的状态 → 该状态/自报原因（没有原因时用状态名）；
    4. 其他智能体异常（非零退出码、安全拒绝） → `system_error`/`agent_failed`；
    5. 结果里没有智能体名称 → `infra_error`/`agent_unidentified`；
    6. 其余 → `completed`/`completed`。

    Args:
        exception_type: Harbor结果中的异常类型名；`None`表示没有异常。
        agent_name: Harbor结果中的智能体名称；`None`表示结果没有记录。
        parsed: 解析器的结果；没有匹配的解析器时是全部默认值的`AgentResult()`。

    Returns:
        （试次状态, 原因码）。
    """
    if exception_type is not None and exception_type not in _AGENT_EXCEPTIONS:
        return "infra_error", "harbor_infrastructure_error"
    if exception_type == "AgentTimeoutError":
        return "timeout", "deadline_exceeded"
    reported = parsed.status
    if reported is not None and reported != "completed":
        return reported, parsed.reason or reported
    if exception_type is not None:
        return "system_error", "agent_failed"
    if agent_name is None:
        return "infra_error", "agent_unidentified"
    return "completed", "completed"


def _harbor_usage(agent: dict[str, Any]) -> Usage:
    """从Harbor结果的`agent_result`中取Token数作为试次用量。

    Args:
        agent: 试次结果中的`agent_result`对象。

    Returns:
        `n_input_tokens`与`n_output_tokens`都缺失时返回全部未知的`Usage()`；否则返回完整性为
        `partial`的用量（Harbor只记录观测到的Token数，不能证明覆盖全部调用），缺失的一项为`None`。
    """
    tokens = (agent.get("n_input_tokens"), agent.get("n_output_tokens"))
    if all(value is None for value in tokens):
        return Usage()
    return Usage(completeness="partial", input_tokens=tokens[0], output_tokens=tokens[1])


@dataclass(frozen=True)
class _JobContext:
    """一次Job导入中所有试次共用的上下文；由`_import`在核对Job后创建，只读。

    Attributes:
        plan: 已冻结的运行计划。
        arm: 本Job对应的计划组别。
        job_id: Job结果中的Job身份。
        created_at: Job输入锁的创建时间（带时区），试次开始不得早于它。
        finished_at: Job的结束时间（带时区），试次结束不得晚于它。
        parsers: 智能体名称 → 结果解析器。
        evidence_root: 证据库根目录，制品以相对它的路径登记。
        source_timezone: 不带时区的Harbor时间所用的IANA时区名；`None`表示没有提供。
    """

    plan: RunPlan
    arm: ArmSpec
    job_id: UUID
    created_at: datetime
    finished_at: datetime
    parsers: Mapping[str, HarborResultParser]
    evidence_root: Path
    source_timezone: str | None


def _environment(trial_dir: Path, evidence_root: Path) -> tuple[dict[str, str], list[ArtifactRef]]:
    """智能体实际运行的系统、架构与记录来源，以及评测主机系统；记录缺失或不合规时返回空。

    流程（第1～4步不满足时返回空，不中止导入）：
    1. `agent/environment.json`必须是普通文件且不是符号链接；
    2. 按至多 64 KiB 读取为JSON对象；
    3. `spec_version`必须等于`ENVIRONMENT_SPEC`；
    4. 取`os`、`arch`、`source`与主机三个字段中长度为 1～128 个字符的字符串；
       `os`与`arch`缺一即返回空；
    5. 把记录文件登记为制品。

    Args:
        trial_dir: 试次目录。
        evidence_root: 证据库根目录。

    Returns:
        （executor_refs的增量, 制品列表）：增量含`agent_os`、`agent_arch`，以及取得到时的
        `environment_source`与`host_os`；制品列表只有运行环境记录一项。记录缺失或不合规时
        返回（空字典, 空列表）。

    Raises:
        EvalkitError: 登记制品时记录位于证据库之外（`artifact_outside_root`）或不可读
            （`file_invalid`）时抛出。
    """
    path = trial_dir / "agent" / ENVIRONMENT_FILE
    if not path.is_file() or path.is_symlink():
        return {}, []
    try:
        document = read_json_object(path, 64 * 1024)
    except EvalkitError:
        return {}, []
    if document.get("spec_version") != ENVIRONMENT_SPEC:
        return {}, []

    def text(key: str) -> str | None:
        """取记录中的一个字段。

        Args:
            key: 运行环境记录中的字段名。

        Returns:
            字段是长度 1～128 个字符的字符串时返回它，否则返回`None`。
        """
        value = document.get(key)
        return value if isinstance(value, str) and 0 < len(value) <= 128 else None

    refs = {ref: value for key, ref in _ENVIRONMENT_REFS.items() if (value := text(key))}
    host = " ".join(value for key in _HOST_FIELDS if (value := text(key)))
    if host:
        refs["host_os"] = host
    if AGENT_OS_REF not in refs or AGENT_ARCH_REF not in refs:
        return {}, []
    return refs, [artifact_ref(ENVIRONMENT_ARTIFACT, path, evidence_root, _MAX_SOURCE_BYTES)]


def _missing(slot: int, trial_lock: Any, context: _JobContext) -> TrialRecord:
    """为没有结果目录的槽位生成缺失试次。

    Args:
        slot: 计划槽位编号。
        trial_lock: 该槽位在Job输入锁中的试次锁。
        context: 本次导入的上下文。

    Returns:
        状态`missing`、原因`missing_result`的试次，执行引用只有Job身份与输入锁摘要。
    """
    _, item_id, attempt = context.plan.slots()[slot]
    return TrialRecord(
        slot=slot,
        arm_id=context.arm.arm_id,
        item_id=item_id,
        attempt=attempt,
        status="missing",
        reason="missing_result",
        executor_refs={
            "harbor_job_id": str(context.job_id),
            "input_lock_sha256": _digest(trial_lock),
        },
    )


def _record(
    slot: int, trial_lock: Any, trial_dir: Path, result: dict[str, Any], context: _JobContext
) -> TrialRecord:
    """把一个有结果的Harbor试次转换为试次记录。

    流程：
    1. 智能体名称（如有）必须等于组别的`system`；异常类型（如有）必须是合规的类型名；
    2. 按智能体名称选择解析器并解析，没有匹配的解析器时用默认的`AgentResult()`；
    3. 由异常类型、智能体名称与解析结果判定状态与原因（`_status`）；
    4. 解析起止时间，二者都必须落在Job窗口内（不早于输入锁创建、不晚于Job结束）；
    5. 汇集执行引用：Job与试次身份、输入锁摘要、智能体名称与版本、验收环境模式、
       异常类型、Harbor报告的美元成本（只作引用，成本完整性保持未知）；
    6. 登记制品：`result.json`、存在的验收文件、运行环境记录，以及解析器给出的智能体制品；
       智能体制品必须位于试次目录内，超过 64 MiB 的不登记，名称记入`oversized_artifacts`；
    7. 生成试次记录：用量优先取解析器的，执行引用丢弃空值并转为字符串。

    Args:
        slot: 计划槽位编号。
        trial_lock: 该槽位在Job输入锁中的试次锁。
        trial_dir: 试次目录。
        result: 试次的`result.json`对象。
        context: 本次导入的上下文。

    Returns:
        该槽位的试次记录。

    Raises:
        ValueError: 智能体与组别系统不一致、异常类型格式无效、时间超出Job窗口、智能体制品
            不在试次目录内，或生成的试次记录不符合合同时抛出。
        EvalkitError: 制品不可读（`file_invalid`）或位于证据库之外（`artifact_outside_root`）
            时抛出。
        KeyError: 结果缺少`id`时抛出。
        AttributeError: 结果的`id`是数字、数组或对象时由`UUID`抛出；`import_harbor_job`
            不转换这一异常。
        OSError: 解析器给出的制品文件不存在时抛出。
    """
    _, item_id, attempt = context.plan.slots()[slot]
    # 1. 核对智能体名称与异常类型。
    info = _object(result.get("agent_info"))
    agent_name = info.get("name")
    if agent_name is not None and agent_name != context.arm.system:
        raise ValueError("Harbor智能体与组别系统不一致")
    exception_type = _object(result.get("exception_info")).get("exception_type")
    if exception_type is not None and not (
        isinstance(exception_type, str) and _EXCEPTION_TYPE.fullmatch(exception_type)
    ):
        raise ValueError("Harbor异常类型格式无效")
    # 2～3. 解析智能体专属字段并判定状态。
    parser = context.parsers.get(agent_name) if agent_name else None
    parsed = parser.parse(trial_dir, result) if parser else AgentResult()
    status, reason = _status(exception_type, agent_name, parsed)
    agent = _object(result.get("agent_result"))
    # 4. 起止时间必须落在Job窗口内。
    started = _time(result.get("started_at"), context.source_timezone)
    completed = _time(result.get("finished_at"), context.source_timezone)
    if (started and started < context.created_at) or (
        completed and completed > context.finished_at
    ):
        raise ValueError("Harbor试次时间超出Job窗口")
    # 5. 执行引用；值为None的项在生成记录时丢弃。
    executor_refs = {
        "harbor_job_id": str(context.job_id),
        TRIAL_REF: str(UUID(result["id"])),
        "input_lock_sha256": _digest(trial_lock),
        "agent_name": agent_name,
        "agent_version": info.get("version"),
        "verifier_mode": result.get("verifier_environment_mode"),
        "exception_type": exception_type,
        "reported_cost_usd": None if agent.get("cost_usd") is None else str(agent["cost_usd"]),
    }
    # 6. 登记制品：Harbor结果、验收文件、运行环境记录、智能体制品。
    artifacts = [
        artifact_ref(
            RESULT_ARTIFACT, trial_dir / "result.json", context.evidence_root, _MAX_SOURCE_BYTES
        )
    ]
    for filename, name in VERIFIER_ARTIFACTS.items():
        path = trial_dir / "verifier" / filename
        if path.is_file() and not path.is_symlink():
            artifacts.append(artifact_ref(name, path, context.evidence_root, _MAX_SOURCE_BYTES))
    environment_refs, environment_artifacts = _environment(trial_dir, context.evidence_root)
    executor_refs.update(environment_refs)
    artifacts.extend(environment_artifacts)
    # 因超过上限而没有登记的智能体制品名称。
    oversized = []
    for name, path in sorted(parsed.artifact_files.items()):
        if not path.resolve(strict=True).is_relative_to(trial_dir.resolve()):
            raise ValueError("智能体制品不在试次目录内")
        if not path.is_symlink() and path.stat().st_size > _MAX_AGENT_ARTIFACT_BYTES:
            # 超限不中止整个Job的导入：不登记该制品，在执行引用中注明，下游据此给出原因。
            oversized.append(name)
            continue
        artifacts.append(artifact_ref(name, path, context.evidence_root, _MAX_AGENT_ARTIFACT_BYTES))
    if oversized:
        executor_refs[OVERSIZED_ARTIFACTS_REF] = ",".join(oversized)
    # 7. 生成试次记录。
    return TrialRecord(
        slot=slot,
        arm_id=context.arm.arm_id,
        item_id=item_id,
        attempt=attempt,
        status=status,
        reason=reason,
        usage=parsed.usage if parsed.usage is not None else _harbor_usage(agent),
        started_at=started,
        completed_at=completed,
        artifacts=tuple(artifacts),
        executor_refs={key: str(value) for key, value in executor_refs.items() if value},
        system_refs=dict(parsed.system_refs),
    )


def _require_unique_refs(
    trials: list[TrialRecord], parsers: Mapping[str, HarborResultParser]
) -> None:
    """确认每个解析器声明的唯一引用在全部试次中没有重复值。

    Args:
        trials: 本Job导入的全部试次；没有该引用键的试次不参与比较。
        parsers: 本次导入使用的全部解析器。

    Raises:
        ValueError: 同一引用键在两个试次中取值相同时抛出。
    """
    for parser in parsers.values():
        for key in parser.unique_refs:
            values = [t.system_refs[key] for t in trials if key in t.system_refs]
            if len(values) != len(set(values)):
                raise ValueError("同一系统引用不能重复计入独立试次")


def import_harbor_job(
    job_dir: Path,
    plan: RunPlan,
    arm_id: str,
    parsers: Mapping[str, HarborResultParser],
    evidence_root: Path,
    *,
    source_timezone: str | None = None,
) -> tuple[TrialRecord, ...]:
    """把一个Harbor Job导入为该组别的全部槽位；结构或身份不符时以固定代码拒绝。

    步骤见`_import`。源证据的结构问题统一转换为一个错误码，不区分具体原因，也不回显源内容。

    Args:
        job_dir: 已结束的Harbor Job目录，必须位于`evidence_root`之内。
        plan: 已冻结的运行计划。
        arm_id: 执行方式为`harbor`的组别ID；组别的`system`必须等于Harbor结果中的智能体名称。
        parsers: 智能体名称 → 结果解析器；没有匹配解析器的试次只按Harbor通用字段导入。
        evidence_root: 证据库根目录，制品以相对它的路径登记。
        source_timezone: Harbor时间不带时区时使用的IANA时区名；`None`表示不提供，
            此时遇到不带时区的时间即拒绝。

    Returns:
        该组别全部槽位的试次记录，按槽位编号排序；没有结果的槽位为`missing`。

    Raises:
        EvalkitError: 源证据缺失、身份不一致或格式无效（包括底层的`file_invalid`、
            `KeyError`、`TypeError`、`ValueError`、`OSError`与`RecursionError`）时为
            `harbor_source_invalid`；其余错误码原样传出：`harbor_evidence_root_invalid`、
            `harbor_arm_invalid`、`harbor_job_incomplete`、`harbor_retries_unsupported`、
            `harbor_timezone_required`、`artifact_outside_root`。
        AttributeError: Job或试次结果的`id`是数字、数组或对象时原样传出，不转换为
            `harbor_source_invalid`。
    """
    try:
        return _import(job_dir, plan, arm_id, parsers, evidence_root, source_timezone)
    except EvalkitError as error:
        if error.code != "file_invalid":
            raise
        raise _source_invalid() from None
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        raise _source_invalid() from None


def _source_invalid() -> EvalkitError:
    """构造（不抛出）Harbor源证据无效的统一异常。

    Returns:
        错误码为`harbor_source_invalid`的异常，由调用方以`from None`抛出。
    """
    return EvalkitError("harbor_source_invalid", "Harbor源证据缺失、身份不一致或格式无效")


def _import(
    job_dir: Path,
    plan: RunPlan,
    arm_id: str,
    parsers: Mapping[str, HarborResultParser],
    evidence_root: Path,
    source_timezone: str | None,
) -> tuple[TrialRecord, ...]:
    """执行Harbor Job导入的全部步骤；异常由`import_harbor_job`统一转换。

    流程：
    1. Job目录的真实路径必须位于证据库根目录之内；
    2. 组别必须在计划内且执行方式为Harbor；
    3. 读取Job的`lock.json`与`result.json`，确认已结束、版本受支持且零自动重试；
    4. 输入锁的试次数必须等于Job的`n_total_trials`，并把每个试次锁绑定到计划槽位；
    5. 解析Job窗口：输入锁创建时间与Job结束时间都必须存在，且结束不早于创建；
    6. 把结果目录分配给槽位（`_collect_results`）；
    7. 有结果的槽位生成试次记录，没有结果的生成缺失记录；
    8. 核对解析器声明的唯一引用，按槽位排序返回。

    Args:
        job_dir: Harbor Job目录。
        plan: 已冻结的运行计划。
        arm_id: 要导入的组别ID。
        parsers: 智能体名称 → 结果解析器。
        evidence_root: 证据库根目录。
        source_timezone: 不带时区的Harbor时间所用的IANA时区名，`None`表示没有提供。

    Returns:
        该组别全部槽位的试次记录，按槽位编号排序。

    Raises:
        EvalkitError: Job目录不在证据库内时为`harbor_evidence_root_invalid`；其余错误码见
            各被调函数。
        ValueError: 输入锁与Job结果的试次数不一致、Job窗口无效，或各被调函数拒绝源证据时抛出。
        KeyError: 输入锁或Job结果缺少必需字段时抛出。
        AttributeError: Job结果或试次结果的`id`是数字、数组或对象时由`UUID`抛出。
        OSError: Job目录或证据库根目录不存在时抛出。
    """
    # 1～3. 位置、组别与Job级核对。
    if not job_dir.resolve(strict=True).is_relative_to(evidence_root.resolve(strict=True)):
        raise EvalkitError("harbor_evidence_root_invalid", "Harbor Job目录必须位于证据库根目录内")
    arm = _harbor_arm(plan, arm_id)
    lock = read_json_object(job_dir / "lock.json", _MAX_SOURCE_BYTES)
    job = read_json_object(job_dir / "result.json", _MAX_SOURCE_BYTES)
    _require_supported_job(lock, job)
    # 4. 冻结试次与计划槽位一一对应。
    trial_locks = lock["trials"]
    if not isinstance(trial_locks, list) or job["n_total_trials"] != len(trial_locks):
        raise ValueError("Harbor冻结槽位与运行总数不一致")
    slots = _bind_slots(trial_locks, plan, arm_id)
    # 5. Job窗口，用来核对每个试次的起止时间。
    created_at, finished_at = (
        _time(lock["created_at"], source_timezone),
        _time(job["finished_at"], source_timezone),
    )
    if created_at is None or finished_at is None or finished_at < created_at:
        raise ValueError("Harbor运行窗口无效")
    context = _JobContext(
        plan=plan,
        arm=arm,
        job_id=UUID(job["id"]),
        created_at=created_at,
        finished_at=finished_at,
        parsers=parsers,
        evidence_root=evidence_root,
        source_timezone=source_timezone,
    )
    # 6～7. 分配结果目录并逐槽位生成记录。
    collected = _collect_results(job_dir, trial_locks, context.job_id)
    trials = [
        _record(slots[index], trial_lock, *collected[index], context)
        if index in collected
        else _missing(slots[index], trial_lock, context)
        for index, trial_lock in enumerate(trial_locks)
    ]
    # 8. 同一系统运行不能计为多个独立试次。
    _require_unique_refs(trials, parsers)
    return tuple(sorted(trials, key=lambda trial: trial.slot))


# ---------------------------------------------------------------- 奖励判分器


class HarborRewardGrader:
    """读取冻结的Harbor结果并核对摘要；奖励缺失时不产出分数，由主指标判为invalid。

    实现`evalkit.grading.Grader`协议；命令行`report`以
    `--grader 判分器ID=evalkit.harbor:HarborRewardGrader`加载，只传入计划中的判分器声明，
    其余参数取默认值。实例不保存试次状态，可重复用于多个试次。

    Attributes:
        spec: 计划中声明的本判分器身份；`pass_score`是输出的布尔通过分数名。
        reward_key: 在`verifier_result.rewards`中读取的奖励键，默认`reward`。
        pass_reward: 判为通过所需的奖励值，默认`1.0`；奖励与它按浮点数精确相等才通过。
    """

    def __init__(self, spec: GraderSpec, reward_key: str = "reward", pass_reward: float = 1.0):
        """记录判分器身份与判定参数。

        Args:
            spec: 计划中声明的判分器身份；`pass_score`不能是`reward`，因为原始奖励分数已占用
                这个名称。
            reward_key: 在`verifier_result.rewards`中读取的奖励键。
            pass_reward: 判为通过所需的奖励值。

        Raises:
            ValueError: `spec.pass_score`等于`reward`时抛出。
        """
        if spec.pass_score == "reward":
            raise ValueError("通过分数名不能与原始奖励分数同名")
        self.spec = spec
        self.reward_key = reward_key
        self.pass_reward = pass_reward

    def grade(self, plan: RunPlan, trial: TrialRecord, evidence_root: Path) -> tuple[Score, ...]:
        """按冻结的Harbor结果为一个试次判分。

        流程：
        1. 在试次制品中查找`harbor_result`，没有时不判分；
        2. 读取制品并核对登记摘要，解析出`verifier_result.rewards`；
        3. 取`reward_key`对应的奖励，缺失或为`None`时不判分；
        4. 奖励必须是有限的整数或浮点数（布尔值不接受）；
        5. 输出通过分数（奖励等于`pass_reward`）与原始奖励分数`reward`。

        Args:
            plan: 运行计划，本判分器不使用。
            trial: 要判分的试次。
            evidence_root: 证据库根目录。

        Returns:
            （`spec.pass_score`的布尔分数, 名为`reward`的数值分数）；没有结果制品或没有奖励时
            返回空元组。

        Raises:
            EvalkitError: 结果制品不是JSON或结构无效、奖励不是有限数值时为`harbor_result_invalid`；
                制品被改动时为`artifact_digest_mismatch`；制品不可读时为`file_invalid`；
                路径越出证据库时为`artifact_outside_root`。
        """
        del plan
        ref: ArtifactRef | None = next(
            (a for a in trial.artifacts if a.name == RESULT_ARTIFACT), None
        )
        if ref is None:
            return ()
        try:
            result = json.loads(read_artifact(ref, evidence_root, _MAX_SOURCE_BYTES))
            rewards = _object(_object(_object(result).get("verifier_result")).get("rewards"))
        except (ValueError, RecursionError):
            raise EvalkitError("harbor_result_invalid", "Harbor结果制品无效") from None
        value = rewards.get(self.reward_key)
        if value is None:
            return ()
        if type(value) not in (int, float) or not math.isfinite(value):
            raise EvalkitError("harbor_result_invalid", "Harbor奖励不是有限数值")
        reward = float(value)
        grader_id = self.spec.grader_id
        return (
            Score(name=self.spec.pass_score, value=reward == self.pass_reward, grader_id=grader_id),
            Score(name="reward", value=reward, grader_id=grader_id),
        )
