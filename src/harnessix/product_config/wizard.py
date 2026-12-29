"""产品配置：把非敏感草案构造成v2配置并以CAS原子提交。"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Never, cast
from urllib.parse import urlsplit
from uuid import uuid4

from harnessix.domain.errors import KernelError
from harnessix.domain.file_lock import acquire_exclusive_file_lock
from harnessix.domain.models import utc_now
from harnessix.models.config import LOOPBACK_HOSTS, provider_kind_traits
from harnessix.product_config.codec import (
    canonical_product_config_bytes,
    load_product_config,
    read_product_config_bytes,
)
from harnessix.product_config.contracts import (
    CONTEXT_OVERHEAD_TOKENS,
    THINKING_MIN_OUTPUT_TOKENS,
    EnvironmentSecretSourceConfig,
    ModelProfile,
    ProductConfigV2,
    ProviderDefinition,
    SecretReference,
    ThinkingProtocol,
    product_config_digest,
)
from harnessix.product_config.product_contracts import (
    ConfigurationDraft,
    ConfigurationWriteReceipt,
    configuration_write_receipt_digest,
)
from harnessix.product_config.reasoning_models import reasons_by_default
from harnessix.product_config.vendors import endpoint_host


@dataclass(frozen=True, slots=True)
class ConfigurationWriteRequest:
    """一次明确的新建或替换请求；替换必须携带旧文件摘要。

    由产品界面的配置命令（`product_ui.configure_cli`）构造，交给`write_product_config`
    执行；请求本身不含API Key的值。

    Attributes:
        path: 目标配置文件路径；相对路径按当前工作目录绝对化，文件名不能为空、`.`或`..`。
        draft: 非敏感的配置草案，由`build_product_config`换算成v2配置。
        expected_source_sha256: 替换时调用方认为的旧文件字节SHA-256（64 个小写十六进制
            字符）；新建时必须为None。
        replace: 为True表示替换已有文件（必须带`expected_source_sha256`）；为False表示
            新建，目标已存在时失败、不覆盖。
    """

    path: Path
    draft: ConfigurationDraft
    expected_source_sha256: str | None = None
    replace: bool = False


@dataclass(frozen=True, slots=True)
class _PreparedWrite:
    """一次写入在取锁之前准备好的内容：校验过的配置、它的规范字节与两个摘要，以及各路径。

    由`_prepare_write`构造，只在一次`write_product_config`调用内使用。

    Attributes:
        config: 由草案换算并按v2合同严格复核过的配置。
        body: `config`的规范字节，即将原样写入文件的内容。
        source_sha256: 规范字节（即将写入的文件内容）的SHA-256。
        config_sha256: 配置内容的规范摘要。
        parent: 解析过链接的父目录；`target`与`temporary`都在它下面。
        target: 最终的配置文件路径（`parent`加请求里的文件名）。
        temporary: 同目录下的临时文件`.<文件名>.<随机十六进制>.tmp`，先写它再落位到`target`。
    """

    config: ProductConfigV2
    body: bytes
    source_sha256: str
    config_sha256: str
    parent: Path
    target: Path
    temporary: Path


@dataclass(slots=True)
class _CommitState:
    """提交过程中的可变状态，失败时据此决定报哪种错误。

    由`write_product_config`在取得写入锁后创建，`_validate_target`与`_commit_configuration`
    在锁内改写它。

    Attributes:
        committed: 新文件是否已经落位到目标路径；为True之后的失败都算“结果未知”。
        previous_source_sha256: 替换时读到的旧文件摘要，写入收据。
    """

    committed: bool = False
    previous_source_sha256: str | None = None


# 思考Profile的传输上限沿用SWE-bench v40实测值：推理与回答共用32768输出，约一个SSE帧/Token、
# 约60字节/Token；单步生成32768 Token约需十余分钟，请求与流间隔超时随之放宽。
# 各键直接覆盖`ModelProfile`的同名字段：`max_output_tokens`单位是Provider报告的Token，
# `max_chunks`是SSE帧个数，`max_response_bytes`是响应体字节数（12 MiB），
# `timeout_seconds`是单次请求总时限（900 秒），`io_timeout_seconds`是流中两次数据之间的
# 空闲读取时限（180 秒）。
_THINKING_LIMITS: dict[str, object] = {
    "max_output_tokens": 32_768,
    "max_chunks": 80_000,
    "max_response_bytes": 12 * 1024 * 1024,
    "timeout_seconds": 900.0,
    "io_timeout_seconds": 180.0,
}

# `ModelProfile.max_output_tokens`的默认值（Provider报告的Token数）；向导没有另给输出上限时
# 拿它与窗口允许的上限比较。
_DEFAULT_MAX_OUTPUT_TOKENS = 4096
# 自托管端点（本机回环或声明的内网）写入配置的`workspace_read_timeout_seconds`，单位秒：
# 同机自托管通常与推理、构建共用CPU，读工具放宽到 20 秒，避免大仓库搜索在负载下超时。
_SELF_HOSTED_READ_TIMEOUT_SECONDS = 20
# 自托管端点（本机回环或声明的内网）Profile的请求时限：单次请求总时限 1800 秒，流中空闲
# 读取时限 300 秒，覆盖`_THINKING_LIMITS`里的同名项。
# 同机自托管端点：本地加速卡prefill慢且多会话共享副本，首字节在prefill完成后才到达，
# 默认的 30 秒空闲读取（含等待首字节）与 120 秒单次请求时限会把排队中的正常请求判为
# 传输失败。
_SELF_HOSTED_LIMITS: dict[str, object] = {
    "timeout_seconds": 1800.0,
    "io_timeout_seconds": 300.0,
}


# 官方文档核对（智谱2026-11-10，其余2026-11-09）的按量调用上下文长度；未列出的不预设。
# 每项是（端点主机名，模型名前缀，上下文窗口Token数）；模型名以任一前缀开头即命中。
_KNOWN_CONTEXT_WINDOWS: tuple[tuple[str, tuple[str, ...], int], ...] = (
    ("api.deepseek.com", ("deepseek-v4", "deepseek-flash"), 1_000_000),
    ("dashscope.aliyuncs.com", ("deepseek-v4", "qwen3.8-max", "qwen3.8-flash"), 1_000_000),
    ("open.bigmodel.cn", ("glm-5.3",), 1_000_000),
)
# 智谱文档：tool_choice“默认且仅支持auto”。工具选择取`auto`时，配置命令为这些主机的
# Provider设`omit_tool_choice`，即不发送`tool_choice`（见`auto_tool_choice_only`）。
_AUTO_TOOL_CHOICE_ONLY_HOSTS = frozenset({"open.bigmodel.cn"})
# 智谱文档：请求只认`max_tokens`。草案没给输出Token参数时，这些主机的Provider用`max_tokens`。
_MAX_TOKENS_HOSTS = frozenset({"open.bigmodel.cn"})


def known_context_window(base_url: str, model: str) -> int | None:
    """查出已核对端点与模型族的上下文窗口，供配置命令在用户没给窗口时预填。

    Args:
        base_url: 模型服务端点地址；只比较其主机名。
        model: 模型名；以`_KNOWN_CONTEXT_WINDOWS`里任一前缀开头即命中。

    Returns:
        命中时返回窗口大小（Token数）；其余返回None，沿用产品固定压缩上限。
    """

    host = endpoint_host(base_url)
    for known_host, prefixes, window in _KNOWN_CONTEXT_WINDOWS:
        if host == known_host and model.startswith(prefixes):
            return window
    return None


def _allowed_output_tokens(window: int) -> int:
    """求给定窗口下`ModelProfile`合同允许的最大输出上限。

    合同要求 窗口 > 2 ×（输出上限 + `CONTEXT_OVERHEAD_TOKENS`），满足它的最大整数输出上限是
    （窗口 − 1）// 2 − `CONTEXT_OVERHEAD_TOKENS`。

    Args:
        window: 模型上下文窗口（Token数），合同保证不小于 8192。

    Returns:
        允许的最大`max_output_tokens`（Token数）。
    """
    return (window - 1) // 2 - CONTEXT_OVERHEAD_TOKENS


def _default_output_cap(window: int) -> int:
    """默认输出上限不超过窗口的四分之一：输出预留越大，留给历史的空间越小。

    窗口允许的最大值约是窗口的45%。32K窗口用它时，扣除工具定义与指令后历史只剩约4万字节，
    任务读几个文件就要压缩；真实运行里单次输出最多用到约4千Token。

    Args:
        window: 模型上下文窗口（Token数）。

    Returns:
        合同允许的最大输出上限与 窗口 // 4 两者中较小的一个（Token数）。
    """
    return min(_allowed_output_tokens(window), window // 4)


def _window_fits_thinking(window: int | None) -> bool:
    """判断在给定窗口下默认开启思考能否生成可启动的配置。

    Args:
        window: 草案声明的上下文窗口（Token数）；None表示没有声明。

    Returns:
        没有声明窗口，或窗口的默认输出上限（`_default_output_cap`）不小于
        `THINKING_MIN_OUTPUT_TOKENS`时为True；否则为False。
    """
    return window is None or _default_output_cap(window) >= THINKING_MIN_OUTPUT_TOKENS


def _output_limits(
    window: int | None, *, thinking: bool, thinking_requested: bool = False
) -> dict[str, object]:
    """声明了窗口时按窗口收紧默认输出上限，避免生成无法启动或把窗口大半留给输出的配置。

    用户显式要求思考（thinking_requested）时放到窗口允许的最大值：推理计入输出上限。

    流程：
    1. 思考时从`_THINKING_LIMITS`起步，否则从空字典起步（沿用`ModelProfile`默认值）；
    2. 没有声明窗口时直接返回；
    3. 求窗口下的输出上限：显式要求思考时取合同允许的最大值，否则取默认输出上限；
    4. 当前输出上限（未设置时按`_DEFAULT_MAX_OUTPUT_TOKENS`）超过它时，把
       `max_output_tokens`收紧到它。

    Args:
        window: 草案声明的上下文窗口（Token数）；None表示没有声明。
        thinking: 生成的Profile是否会思考（含服务端默认思考的模型）。
        thinking_requested: 用户是否显式要求思考（草案`thinking`不是None也不是`off`）。

    Returns:
        要合并进`ModelProfile`的字段字典；可能为空（不思考且没有窗口或无需收紧时）。
    """

    limits: dict[str, object] = dict(_THINKING_LIMITS) if thinking else {}
    if window is None:
        return limits
    # 窗口下允许写入的输出上限（Token数）。
    cap = _allowed_output_tokens(window) if thinking_requested else _default_output_cap(window)
    current = cast(int, limits.get("max_output_tokens", _DEFAULT_MAX_OUTPUT_TOKENS))
    if current > cap:
        limits["max_output_tokens"] = cap
    return limits


def thinking_preset(
    base_url: str, model: str, *, self_hosted: bool = False
) -> tuple[ThinkingProtocol, bool] | None:
    """查出已求证端点与模型族的思考预设，配置命令据此决定默认的思考协议与是否发送工具选择。

    按顺序匹配：本机回环或自托管端点用`vllm_chat_template`；百炼`deepseek-v4`用
    `dashscope_enable_thinking`并且不发送`tool_choice`；百炼`qwen3.8-max`、`qwen3.8-flash`
    用`dashscope_enable_thinking`；DeepSeek官方`deepseek-v4`、`deepseek-flash`用
    `deepseek_thinking_type`。

    Args:
        base_url: 模型服务端点地址；只比较其主机名。
        model: 模型名，按前缀匹配。
        self_hosted: 用户是否声明这是自己部署的内网端点。

    Returns:
        （思考协议，是否不发送`tool_choice`）；其余端点返回None，不预设。
    """

    host = endpoint_host(base_url)
    if host in LOOPBACK_HOSTS or self_hosted:
        # 自托管vLLM：思考开关经chat_template_kwargs交给模型对话模板。
        return "vllm_chat_template", False
    if host == "dashscope.aliyuncs.com" and model.startswith("deepseek-v4"):
        # 百炼DeepSeek的required/指定函数tool_choice经约束解码语法编译，间歇超时并返回400。
        return "dashscope_enable_thinking", True
    if host == "dashscope.aliyuncs.com" and model.startswith(("qwen3.8-max", "qwen3.8-flash")):
        # 百炼文档（2026-11-11核对）：这两个型号是混合思考、默认开启，可用enable_thinking关闭；
        # 同系列另有只能思考的型号，因此只列已核对的型号前缀。不预设时每个请求都按服务端默认思考，
        # 摘要这类输出额度小的无工具请求会被推理占满而没有正文。
        return "dashscope_enable_thinking", False
    if host == "api.deepseek.com" and model.startswith(("deepseek-v4", "deepseek-flash")):
        return "deepseek_thinking_type", False
    return None


def effort_tiers_verified(base_url: str, model: str) -> bool:
    """这个端点与模型是否核实过思考强度档位（以及思考Token上限）。

    百炼qwen3.8-max、qwen3.8-flash（2026-11-12实测）：不设档位时按服务端默认的最强档思考，
    同一个简单任务思考17,378 Token、耗时5分钟；设为low或medium后降到一两百Token。
    同协议的百炼DeepSeek没有核实，不在此列。

    Args:
        base_url: 模型服务端点地址；只比较其主机名。
        model: 模型名，按前缀匹配。

    Returns:
        主机是`dashscope.aliyuncs.com`且模型名以`qwen3.8-max`或`qwen3.8-flash`开头时为True，
        其余为False。
    """
    host = endpoint_host(base_url)
    return host == "dashscope.aliyuncs.com" and model.startswith(("qwen3.8-max", "qwen3.8-flash"))


def _thinking_bounds(draft: ConfigurationDraft, *, thinking: bool) -> dict[str, object]:
    """决定Profile的思考强度或思考Token上限：核实过档位的模型默认中档；给了上限就只用上限。

    Args:
        draft: 已校验的配置草案。
        thinking: 生成的Profile是否思考（`_thinking_decision`的第一项）。

    Returns:
        要合并进`ModelProfile`的字段字典，只含下面一个键：
        不思考时为`{"thinking_budget_tokens": None}`；思考且草案给了思考Token上限时为
        `{"thinking_budget_tokens": 草案的值}`；否则为`{"thinking_effort": 值}`，值取草案的
        思考强度，草案没给时核实过档位的模型取`medium`，其余为None。
    """
    if not thinking or draft.thinking_budget_tokens is not None:
        return {"thinking_budget_tokens": draft.thinking_budget_tokens if thinking else None}
    verified = effort_tiers_verified(draft.base_url, draft.model)
    return {"thinking_effort": draft.thinking_effort or ("medium" if verified else None)}


def auto_tool_choice_only(base_url: str) -> bool:
    """判断端点是否只接受`tool_choice=auto`；是时不发送`tool_choice`，强制选择改由可执行集收窄约束。

    Args:
        base_url: 模型服务端点地址；只比较其主机名。

    Returns:
        主机名在`_AUTO_TOOL_CHOICE_ONLY_HOSTS`里时为True，否则为False。
    """

    return urlsplit(base_url).hostname in _AUTO_TOOL_CHOICE_ONLY_HOSTS


def build_product_config(draft: ConfigurationDraft) -> ProductConfigV2:
    """使用现有安全默认值生成单Provider、单Profile配置；声明思考协议时默认只在工具步骤思考。

    纯函数，不读写文件。除草案里的字段外，其余取值由端点决定：自托管端点（本机回环或声明的
    内网）按0元计价并放宽超时与读工具时限；思考Profile与默认思考的云端模型套用思考型传输上限；
    声明了上下文窗口时按窗口收紧输出上限，窗口放不下思考且用户没有显式要求思考时关闭思考。

    流程：
    1. 把草案序列化为JSON后按合同严格重新校验（未经校验构造的草案实例也在这里失败）；
    2. 决定是否思考、思考是否被自动关闭（`_thinking_decision`）；
    3. 依次构造凭据来源、Provider与Profile，任一步不合法即抛出校验错误；
    4. 组装成只有一个Provider、一个Profile的v2配置，活动Profile就是这个Profile。

    Args:
        draft: 配置向导或配置命令给出的非敏感草案，不含API Key的值。

    Returns:
        通过v2合同校验的配置，尚未写入任何文件。

    Raises:
        pydantic.ValidationError: 草案不满足合同，或换算出的配置通不过v2校验。
    """

    checked = ConfigurationDraft.model_validate_json(draft.model_dump_json(), strict=True)
    secret = SecretReference(name=checked.secret_name, version=checked.secret_version)
    thinking, thinking_auto_off = _thinking_decision(checked)
    # 自托管端点（本机回环或已声明的内网）：畸形工具参数只拒绝该次调用，并按0元计价。
    self_hosted = checked.self_hosted or urlsplit(checked.base_url).hostname in LOOPBACK_HOSTS
    # 依次构造凭据来源、Provider与Profile：草案同时有多处不合法时，先报告排在前面的那一处。
    secret_source = EnvironmentSecretSourceConfig(
        secret=secret,
        environment_variable=checked.environment_variable,
    )
    provider = _provider_definition(checked, secret, self_hosted=self_hosted)
    profile = _model_profile(
        checked, thinking=thinking, thinking_auto_off=thinking_auto_off, self_hosted=self_hosted
    )
    return ProductConfigV2(
        active_profile=checked.profile_id,
        # 同机自托管通常与推理、构建共用CPU：读工具放宽到20秒，避免大仓库搜索在负载下超时。
        workspace_read_timeout_seconds=_SELF_HOSTED_READ_TIMEOUT_SECONDS if self_hosted else None,
        service_failure_retries=checked.service_failure_retries,
        secret_sources=(secret_source,),
        providers=(provider,),
        profiles=(profile,),
    )


def _thinking_decision(checked: ConfigurationDraft) -> tuple[bool, bool]:
    """决定生成的Profile是否思考。

    Provider声明了思考协议、且草案没有把思考设为`off`时才思考。声明的上下文窗口放不下思考所需的
    输出上限、且草案没有显式要求思考（`thinking`为`None`）时，自动关闭思考，而不是生成无法启动的
    配置。

    Args:
        checked: 已严格校验的配置草案。

    Returns:
        二元组：最终是否思考；思考是否被自动关闭（为真时Profile写入`thinking="off"`）。
    """
    thinking = checked.thinking_protocol is not None and checked.thinking != "off"
    thinking_auto_off = (
        thinking
        and checked.thinking is None
        and not _window_fits_thinking(checked.context_window_tokens)
    )
    return thinking and not thinking_auto_off, thinking_auto_off


def _provider_definition(
    checked: ConfigurationDraft, secret: SecretReference, *, self_hosted: bool
) -> ProviderDefinition:
    """按草案生成唯一的Provider；输出Token参数、工具参数修复与计价按端点决定。

    草案没有给输出Token参数时：声明了思考协议，或端点在`_MAX_TOKENS_HOSTS`里，用`max_tokens`；
    否则不设置。自托管端点修复畸形工具参数、固定提示前缀并按0元计价。

    Args:
        checked: 已严格校验的配置草案。
        secret: 由草案凭据名称与版本构成的凭据引用。
        self_hosted: 端点是否按自托管处理（草案声明了内网自托管，或主机是本机回环地址）；
            Provider的`self_hosted`字段仍只取草案的声明。

    Returns:
        通过合同校验的Provider定义。

    Raises:
        pydantic.ValidationError: 换算出的Provider不满足`ProviderDefinition`的校验。
    """
    protocol = checked.thinking_protocol
    output_token_parameter = checked.output_token_parameter or (
        "max_tokens"
        if protocol is not None or urlsplit(checked.base_url).hostname in _MAX_TOKENS_HOSTS
        else None
    )
    return ProviderDefinition(
        provider_id=checked.provider_id,
        kind=checked.provider_kind,
        base_url=checked.base_url,
        credential=secret,
        output_token_parameter=output_token_parameter,
        thinking_protocol=protocol,
        omit_tool_choice=checked.omit_tool_choice,
        # 云端与自托管的模型都会偶尔把数组、对象参数写成JSON字符串；还原只在Schema声明
        # 该位置为容器、且字符串能严格解析成同类容器时发生，对写对了的调用没有影响。
        normalize_tool_arguments=True,
        repair_tool_arguments=self_hosted,
        stable_prompt_prefix=self_hosted,
        # 紧凑工具结果是Chat Completions协议的专属选项，只对这种协议的端点开启。
        compact_tool_results=provider_kind_traits(checked.provider_kind).chat_completions,
        pricing="free" if self_hosted else "unknown",
        self_hosted=checked.self_hosted,
        proxy_url=checked.proxy_url,
    )


def _model_profile(
    checked: ConfigurationDraft, *, thinking: bool, thinking_auto_off: bool, self_hosted: bool
) -> ModelProfile:
    """按草案生成唯一的Profile：思考设置、重试次数、输出与传输上限，自托管端点再放宽超时。

    字段按字典里的先后合并，后面的覆盖前面的：思考型传输上限（思考或服务端默认思考的模型）
    之后才是自托管时限，因此自托管端点的`timeout_seconds`与`io_timeout_seconds`以
    `_SELF_HOSTED_LIMITS`为准。

    Args:
        checked: 已严格校验的配置草案。
        thinking: 最终是否思考（`_thinking_decision`的第一项）。
        thinking_auto_off: 思考是否因窗口放不下而被自动关闭；为真时写入`thinking="off"`，
            否则照抄草案的`thinking`。
        self_hosted: 端点是否按自托管处理；为真时套用`_SELF_HOSTED_LIMITS`。

    Returns:
        通过合同校验的模型Profile。

    Raises:
        pydantic.ValidationError: 换算出的Profile不满足`ModelProfile`的校验（例如窗口放不下
            输出上限）。
    """
    return ModelProfile.model_validate(
        {
            "profile_id": checked.profile_id,
            "provider_id": checked.provider_id,
            "model": checked.model,
            "thinking": "off" if thinking_auto_off else checked.thinking,
            **_thinking_bounds(checked, thinking=thinking),
            "context_window_tokens": checked.context_window_tokens,
            # 云端限流和网络抖动很常见：首次请求之外最多自动重试5次（ADR 0144）。
            "max_attempts": 6,
            "retry_delay_seconds": 1.0,
            **_output_limits(
                checked.context_window_tokens,
                thinking=thinking or reasons_by_default(checked.base_url, checked.model),
                thinking_requested=checked.thinking not in (None, "off"),
            ),
            **(_SELF_HOSTED_LIMITS if self_hosted else {}),
        }
    )


def _is_link_or_junction(path: Path) -> bool:
    """判断路径本身是否是符号链接或Windows Junction（只看最后一级，不跟随）。

    Args:
        path: 要检查的路径；不存在时两项判断都为假。

    Returns:
        是符号链接或Junction时为True；`Path`没有`is_junction`方法的Python版本上
        只判断符号链接。
    """
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _prepare_private_parent(path: Path) -> Path:
    """创建（如不存在）并核对配置文件的父目录，返回解析过链接的目录路径。

    目录本身不能是链接；POSIX上须归当前用户所有且权限恰为0700。不满足时报
    `product_config_permissions`，不去修改已有目录的权限。

    Args:
        path: 配置文件的绝对路径；只检查和创建它的父目录。

    Returns:
        严格解析（跟随上层链接）后的父目录绝对路径。

    Raises:
        KernelError: `product_config_permissions`，父目录是链接、不是目录、所有者或权限
            不符，或无法创建。
    """
    parent = path.parent
    try:
        if parent.exists() or _is_link_or_junction(parent):
            info = parent.lstat()
        else:
            parent.mkdir(parents=True, mode=0o700)
            info = parent.lstat()
        if _is_link_or_junction(parent) or not stat.S_ISDIR(info.st_mode):
            raise OSError
        if os.name == "posix" and (
            info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise OSError
        return parent.resolve(strict=True)
    except OSError, RuntimeError:
        raise KernelError(
            "product_config_permissions",
            "产品配置目录权限或身份不安全",
        ) from None


def _open_lock(path: Path) -> int:
    """打开（必要时创建）写入锁文件并非阻塞地加排他锁；返回的描述符由调用方关闭，关闭即放锁。

    锁文件创建时写入一个字节并落盘，加锁的就是这个字节。加锁前核对它是当前用户独占的普通
    文件，且打开的正是路径上的那个文件，防止锁被换成链接或别人的文件。锁文件留在原处复用。

    Args:
        path: 锁文件路径，即配置文件同目录下的`.<文件名>.configure.lock`。

    Returns:
        已加排他锁的文件描述符；调用方负责关闭，关闭即释放锁。

    Raises:
        KernelError: `product_config_lock_timeout`（可重试），另一个进程正持有锁；
            `product_config_lock`，锁文件不安全或无法打开。
    """
    flags = os.O_RDWR
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    descriptor: int | None = None
    try:
        descriptor = _create_or_open_lock_file(path, flags)
        opened = os.fstat(descriptor)
        linked = path.lstat()
        if not _is_same_private_lock_file(opened, linked):
            raise OSError
        os.lseek(descriptor, 0, os.SEEK_SET)
        acquire_exclusive_file_lock(descriptor)
        return descriptor
    except BlockingIOError:
        if descriptor is not None:
            os.close(descriptor)
        raise KernelError(
            "product_config_lock_timeout",
            "产品配置写入锁被占用",
            retryable=True,
        ) from None
    except OSError:
        if descriptor is not None:
            os.close(descriptor)
        raise KernelError("product_config_lock", "产品配置写入锁不安全") from None


def _create_or_open_lock_file(path: Path, flags: int) -> int:
    """独占新建锁文件并写入一个字节后落盘；锁文件已存在时直接打开它。

    新建时权限为`0600`（POSIX上再用`fchmod`设一次，不受umask影响）。新建之后的设置权限、写入或
    落盘失败时，先关闭描述符再抛出原`OSError`。

    Args:
        path: 锁文件路径。
        flags: 打开标志（读写，并在平台支持时带`O_CLOEXEC`、`O_NOFOLLOW`、`O_BINARY`）；
            新建时本函数再加上`O_CREAT | O_EXCL`。

    Returns:
        锁文件的描述符，由调用方关闭。

    Raises:
        OSError: 新建或打开失败，或新建后设置权限、写入、落盘失败。
    """
    try:
        descriptor = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return os.open(path, flags)
    try:
        if os.name == "posix":
            os.fchmod(descriptor, 0o600)
        os.write(descriptor, b"\0")
        os.fsync(descriptor)
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def _is_same_private_lock_file(opened: os.stat_result, linked: os.stat_result) -> bool:
    """判断已打开的锁文件与路径上的目录项是不是同一个私有的、非空的普通文件。

    成立的条件：`opened`（`fstat`结果）与`linked`（`lstat`结果）都是普通文件，设备号与inode相同，
    硬链接数为 1，文件至少 1 字节（加锁的就是第一个字节）；POSIX上文件还须属于当前用户且权限恰为
    `0600`。打开之后路径被换成链接或别的文件时，设备号或inode不再相同，判断不成立。

    Args:
        opened: 已打开描述符的`fstat`结果。
        linked: 锁文件路径的`lstat`结果（不跟随链接）。

    Returns:
        上述条件全部成立时为True，否则为False。
    """
    is_regular_pair = stat.S_ISREG(opened.st_mode) and stat.S_ISREG(linked.st_mode)
    is_same_file = opened.st_dev == linked.st_dev and opened.st_ino == linked.st_ino
    if not (is_regular_pair and is_same_file and opened.st_nlink == 1 and opened.st_size >= 1):
        return False
    if os.name != "posix":
        return True
    return opened.st_uid == os.getuid() and stat.S_IMODE(opened.st_mode) == 0o600


def _write_private_file(path: Path, body: bytes) -> None:
    """以0600独占创建文件并写入、落盘；文件已存在或路径是符号链接时失败，不覆盖任何东西。

    循环写入直到全部字节写完；单次写入返回 0 或负数时视为失败。无论成功与否都关闭描述符；
    失败时已创建的文件留在原处，由调用方清理。

    Args:
        path: 要新建的文件路径。
        body: 要写入的完整内容。

    Raises:
        FileExistsError: 文件已存在。
        OSError: 创建、设置权限、写入或落盘失败（含路径是符号链接时`O_NOFOLLOW`的拒绝）。
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(descriptor, 0o600)
        remaining = memoryview(body)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError
            remaining = remaining[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sync_directory(path: Path) -> None:
    """把目录项的变化（新建、改名）落盘；只在POSIX上做，其他平台直接返回。

    Args:
        path: 要落盘的目录。

    Raises:
        OSError: 打开目录或`fsync`失败。
    """
    if os.name != "posix":
        return
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _validate_expected_digest(value: str | None) -> None:
    """校验调用方给出的期望源摘要格式：必须是 64 个小写十六进制字符。

    Args:
        value: 期望的旧文件SHA-256；None表示没有给出，不校验。

    Raises:
        KernelError: `product_config_write_invalid`，长度不是 64 或含小写十六进制以外的字符。
    """
    if value is None:
        return
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise KernelError("product_config_write_invalid", "产品配置期望摘要无效")


def current_config_digest(target: Path) -> str | None:
    """计算现有配置文件原始字节的SHA-256，替换时作为期望值。

    Args:
        target: 配置文件路径。

    Returns:
        64 个小写十六进制字符的摘要；文件不存在、不安全或读取失败（`OSError`或
        `KernelError`）时返回None。
    """

    try:
        return hashlib.sha256(read_product_config_bytes(target)).hexdigest()
    except OSError, KernelError:
        return None


def _replace_hint(target: Path) -> str:
    """生成附在错误消息后的替换提示：用户照此替换，摘要仍挡住期间被别人改写的配置。

    Args:
        target: 已存在的配置文件路径。

    Returns:
        形如“；要替换它，加 --replace --expected-source-sha256 <摘要>”的文本；
        读不到当前摘要时返回空字符串。
    """
    digest = current_config_digest(target)
    if digest is None:
        return ""
    return f"；要替换它，加 --replace --expected-source-sha256 {digest}"


def _validate_write_request(request: ConfigurationWriteRequest) -> None:
    """核对请求自洽：替换必须带旧文件摘要，新建不能带；摘要格式与文件名有效。

    Args:
        request: 待执行的写入请求。

    Raises:
        KernelError: `product_config_write_invalid`，摘要格式不对、新建却带了摘要，或文件名
            为空、`.`、`..`；`product_config_expected_digest_required`，替换没有带摘要
            （消息里附上当前文件摘要的替换提示）。
    """
    _validate_expected_digest(request.expected_source_sha256)
    if request.replace and request.expected_source_sha256 is None:
        raise KernelError(
            "product_config_expected_digest_required",
            "替换产品配置必须提供源摘要" + _replace_hint(request.path),
        )
    if not request.replace and request.expected_source_sha256 is not None:
        raise KernelError("product_config_write_invalid", "新建产品配置不能提供源摘要")
    if not request.path.name or request.path.name in {".", ".."}:
        raise KernelError("product_config_write_invalid", "产品配置写入路径无效")


def _prepare_write(request: ConfigurationWriteRequest) -> _PreparedWrite:
    """取锁之前完成一切不需要互斥的工作：校验请求、生成并复核配置、准备父目录与路径。

    流程：
    1. 校验请求自洽；
    2. 由草案生成配置，并按v2合同从JSON严格复核一次；
    3. 求规范字节与两个摘要；
    4. 创建或核对私有父目录，确定目标路径与随机命名的临时文件路径。

    Args:
        request: 待执行的写入请求。

    Returns:
        准备好的写入内容与路径。

    Raises:
        KernelError: `product_config_write_invalid`、`product_config_expected_digest_required`
            （第1步）；`product_config_permissions`（第4步）。
        pydantic.ValidationError: 草案换算出的配置不满足合同（第2步）。
    """
    _validate_write_request(request)
    config = ProductConfigV2.model_validate_json(
        build_product_config(request.draft).model_dump_json(),
        strict=True,
    )
    body = canonical_product_config_bytes(config)
    parent = _prepare_private_parent(request.path.absolute())
    target = parent / request.path.name
    return _PreparedWrite(
        config=config,
        body=body,
        source_sha256=hashlib.sha256(body).hexdigest(),
        config_sha256=product_config_digest(config),
        parent=parent,
        target=target,
        temporary=parent / f".{target.name}.{uuid4().hex}.tmp",
    )


def _validate_target(
    request: ConfigurationWriteRequest,
    prepared: _PreparedWrite,
    state: _CommitState,
) -> None:
    """锁内核对目标现状与请求相符：新建时目标不存在；替换时目标存在且摘要等于期望值。

    替换时把读到的旧文件摘要记入`state.previous_source_sha256`，供收据使用。

    Args:
        request: 写入请求。
        prepared: 准备好的写入内容与路径。
        state: 本次提交的可变状态。

    Raises:
        KernelError: `product_config_exists`，新建时目标已存在（含悬空链接），消息附替换
            提示；`product_config_conflict`，替换时目标不存在或摘要与期望不符；读取旧文件
            时`read_product_config_bytes`抛出的错误原样传出。
    """
    exists = prepared.target.exists() or _is_link_or_junction(prepared.target)
    if not request.replace and exists:
        raise KernelError(
            "product_config_exists", "产品配置已存在" + _replace_hint(prepared.target)
        )
    if request.replace and not exists:
        raise KernelError("product_config_conflict", "待替换产品配置不存在")
    if request.replace:
        state.previous_source_sha256 = hashlib.sha256(
            read_product_config_bytes(prepared.target)
        ).hexdigest()
        if state.previous_source_sha256 != request.expected_source_sha256:
            raise KernelError("product_config_conflict", "产品配置源摘要已变化")


def _commit_configuration(
    request: ConfigurationWriteRequest,
    prepared: _PreparedWrite,
    state: _CommitState,
    trigger: Callable[[str], None],
) -> None:
    """锁内把新配置落位到目标路径，并在落位后把`state.committed`置为True。

    先写临时文件并落盘。替换：再核对一次旧文件摘要，然后原子替换。新建：用硬链接把临时文件
    链到目标名（目标已存在时失败而不是覆盖），再删除临时文件。最后把目录项落盘。

    流程：
    1. 核对目标现状（`_validate_target`）；
    2. 写临时文件并落盘，触发故障注入点`configuration.after_temporary_fsync`；
    3. 落位：替换时复核旧文件摘要后`os.replace`；新建时`os.link`再删除临时文件；
       落位完成即把`state.committed`置为True；
    4. 目录项落盘，触发故障注入点`configuration.after_replace_fsync`。
    第1到第3步落位之前失败时原文件不变；第3步之后失败时由调用方报“结果未知”。

    Args:
        request: 写入请求。
        prepared: 准备好的写入内容与路径。
        state: 本次提交的可变状态，本函数改写其中两项。
        trigger: 故障注入回调，按注入点名称调用；不注入故障时是空操作。

    Raises:
        KernelError: `_validate_target`抛出的错误；`product_config_conflict`，第3步复核时
            发现旧文件在写入期间被改动。
        FileExistsError: 新建时目标在第3步已被别人创建（`os.link`失败）。
        OSError: 写入、落位或落盘失败。
    """
    _validate_target(request, prepared, state)
    _write_private_file(prepared.temporary, prepared.body)
    trigger("configuration.after_temporary_fsync")
    if request.replace:
        current = hashlib.sha256(read_product_config_bytes(prepared.target)).hexdigest()
        if current != request.expected_source_sha256:
            raise KernelError("product_config_conflict", "产品配置在写入期间发生变化")
        os.replace(prepared.temporary, prepared.target)
    else:
        os.link(prepared.temporary, prepared.target)
        prepared.temporary.unlink()
    state.committed = True
    _sync_directory(prepared.parent)
    trigger("configuration.after_replace_fsync")


def _verify_commit(prepared: _PreparedWrite) -> None:
    """重新读入目标文件，确认它就是刚写的那份配置。

    Args:
        prepared: 准备好的写入内容与摘要。

    Raises:
        KernelError: `product_config_commit_unknown`，读回的不是v2快照，或源摘要、配置摘要、
            配置内容与刚写的不同；读取或解析失败时`load_product_config`的错误原样传出
            （调用方会把落位之后的任何`KernelError`改报为`product_config_commit_unknown`）。
    """
    reopened = load_product_config(prepared.target)
    if (
        reopened.source_sha256 != prepared.source_sha256
        or reopened.config_sha256 != prepared.config_sha256
        or reopened.config != prepared.config
    ):
        raise KernelError("product_config_commit_unknown", "产品配置提交结果无法确认")


def _raise_write_failure(committed: bool, *, target_exists: bool = False) -> Never:
    """把写入过程中的非领域异常归成三种错误：已落位则结果未知，目标已存在，或写入未完成。

    Args:
        committed: 新文件是否已经落位到目标路径。
        target_exists: 失败是否因为新建时目标已存在（`FileExistsError`）。

    Raises:
        KernelError: `committed`为True时`product_config_commit_unknown`；否则
            `target_exists`为True时`product_config_exists`；其余为`product_config_write_failed`。
            三者都不带原异常链（`from None`）。
    """
    if committed:
        raise KernelError("product_config_commit_unknown", "产品配置提交结果无法确认") from None
    if target_exists:
        raise KernelError("product_config_exists", "产品配置已存在") from None
    raise KernelError("product_config_write_failed", "产品配置写入未完成") from None


def _receipt(
    *,
    operation: Literal["created", "replaced"],
    previous_source_sha256: str | None,
    source_sha256: str,
    config_sha256: str,
) -> ConfigurationWriteReceipt:
    """按写入事实生成带摘要的收据；发生时间取当前时间。

    先用全零占位摘要构造候选收据，再按候选内容计算`receipt_sha256`并经合同校验生成正式收据。

    Args:
        operation: `created`表示新建，`replaced`表示替换。
        previous_source_sha256: 替换前旧文件字节的SHA-256；新建时为None。
        source_sha256: 新文件字节的SHA-256。
        config_sha256: 新配置内容的规范摘要。

    Returns:
        通过合同校验、带收据摘要的写入收据。
    """
    candidate = ConfigurationWriteReceipt.model_construct(
        operation=operation,
        previous_source_sha256=previous_source_sha256,
        source_sha256=source_sha256,
        config_sha256=config_sha256,
        occurred_at=utc_now(),
        receipt_sha256="0" * 64,
    )
    return ConfigurationWriteReceipt(
        **candidate.model_dump(exclude={"receipt_sha256"}),
        receipt_sha256=configuration_write_receipt_digest(candidate),
    )


def write_product_config(
    request: ConfigurationWriteRequest,
    *,
    fault: Callable[[str], None] | None = None,
) -> ConfigurationWriteReceipt:
    """在私有目录中创建配置，或按源字节摘要CAS替换现有配置。

    写入在同目录的`.<文件名>.configure.lock`锁内进行：先写临时文件并落盘；新建时目标已存在即
    失败、不覆盖，替换时再次核对旧文件摘要后原子替换；最后重新读入文件，确认内容就是刚写的
    那份。父目录不存在时创建（权限0700）。

    Args:
        request: 目标路径、草案，以及是新建还是替换；替换须带旧文件字节的SHA-256。
        fault: 故障注入点，测试用：在`configuration.after_temporary_fsync`与
            `configuration.after_replace_fsync`两处以该名称调用。

    Returns:
        不含凭据的写入收据：操作种类、新旧文件摘要与配置内容摘要。

    Raises:
        KernelError: `product_config_write_invalid`，路径或摘要参数不合规；
            `product_config_expected_digest_required`，替换没有带旧文件摘要；
            `product_config_permissions`，父目录权限或身份不安全；
            `product_config_lock_timeout`（可重试）或`product_config_lock`，取不到写入锁；
            `product_config_exists`，新建时文件已存在；
            `product_config_conflict`，替换时文件不存在、与期望摘要不符或写入期间被改动；
            `product_config_write_failed`，落位之前写入失败，原文件未变；
            `product_config_commit_unknown`，文件已落位但随后的落盘或复核失败，
            调用方需重新读取文件确认结果。
        pydantic.ValidationError: 草案换算出的配置不满足合同。
    """

    # 取锁之前完成校验与准备（父目录不存在时会新建它）；这一段失败时不写配置文件。
    prepared = _prepare_write(request)
    lock_descriptor = _open_lock(prepared.parent / f".{prepared.target.name}.configure.lock")
    trigger = fault or (lambda _: None)
    state = _CommitState()
    # 锁内落位并复核；异常按是否已落位归类，见`_raise_write_failure`。
    try:
        _commit_configuration(request, prepared, state, trigger)
        _verify_commit(prepared)
        return _receipt(
            operation="replaced" if request.replace else "created",
            previous_source_sha256=state.previous_source_sha256,
            source_sha256=prepared.source_sha256,
            config_sha256=prepared.config_sha256,
        )
    except KernelError:
        if state.committed:
            _raise_write_failure(True)
        raise
    except FileExistsError:
        _raise_write_failure(state.committed, target_exists=True)
    except OSError:
        _raise_write_failure(state.committed)
    except Exception:
        _raise_write_failure(state.committed)
    finally:
        # 无论成败都删除残留的临时文件（已落位时它已不存在），再关闭描述符释放写入锁。
        try:
            prepared.temporary.unlink()
        except OSError:
            pass
        try:
            os.close(lock_descriptor)
        except OSError:
            pass
