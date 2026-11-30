"""全部测试共享的收集规则与临时目录约定。"""

from __future__ import annotations

import functools
import importlib
import json
import logging
import os
import re
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

from harnessix.session import parsed_projection_cache

_UUID_TEXT = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


_MAX_ID_CHARS = 200

# 冻结的历史源码按移动前的模块名导入。部分测试直接执行Git历史里的旧文件，或tests下fixtures目录里
# 逐字节冻结的原件，与当前实现做差分；它们写着harnessix.agent.errors等旧名。这里只在测试进程内把旧名
# 指向现在的模块，产品代码不提供这些别名；当前源码不得再用旧名，由
# tests/governance/test_vocabulary_layer.py检查。
LEGACY_VOCABULARY_MODULES = {
    f"harnessix.agent.{name}": f"harnessix.domain.{name}"
    for name in ("errors", "cancellation", "ids", "usage", "billing", "publication", "host_stall")
}
# product_config里收进子包的模块：旧名是`<子包>_<成员>`，新名是`<子包>.<成员>`。
# 旧名与新子包同名的五个入口模块（如session_key）无法别名，不在表内。
_PRODUCT_CONFIG_SUBPACKAGES = {
    "preflight": {
        "actions": "actions",
        "configuration": "configuration",
        "environment": "environment",
        "support": "support",
    },
    "session_key": {
        "codec": "codec",
        "dpapi": "dpapi",
        "posix": "posix",
        "store": "loader",
        "windows": "windows",
        "windows_files": "windows_files",
        "windows_security": "windows_security",
    },
    "state_backup": {
        "cli": "cli",
        "contracts": "contracts",
        "files": "files",
        "records": "records",
        "validation": "validation",
        "windows": "windows",
    },
    "state_owner": {"posix": "posix", "windows": "windows"},
    "state_restore": {
        "contracts": "contracts",
        "flow": "flow",
        "journal": "journal",
        "prepare": "prepare",
    },
}
LEGACY_PRODUCT_CONFIG_MODULES = {
    f"harnessix.product_config.{package}_{old}": f"harnessix.product_config.{package}.{member}"
    for package, members in _PRODUCT_CONFIG_SUBPACKAGES.items()
    for old, member in members.items()
}
# Thread的状态模型与归约规则由内核包移入`harnessix.thread`（ADR 0198）；两个模块同时改了名。
LEGACY_THREAD_MODULES = {
    "harnessix.agent.models": "harnessix.thread.models",
    "harnessix.agent.event_compatibility": "harnessix.thread.event_compatibility",
    "harnessix.agent.reducer": "harnessix.thread.reducer",
    "harnessix.agent.reducer_support": "harnessix.thread.reducer_support",
    "harnessix.agent.item_reducer": "harnessix.thread.item_reducer",
    "harnessix.agent.turn_reducer": "harnessix.thread.turn_reducer",
    "harnessix.agent.compaction_reducer": "harnessix.thread.compaction_reducer",
    "harnessix.agent.trusted_action_reducer": "harnessix.thread.trusted_action_reducer",
    "harnessix.agent.attempt_accounting": "harnessix.thread.attempt_accounting",
    "harnessix.agent.batch_patching": "harnessix.thread.patch_batch_effects",
    "harnessix.agent.approvals": "harnessix.thread.approvals",
    "harnessix.agent.lifecycle": "harnessix.thread.lifecycle",
    "harnessix.agent.execution": "harnessix.thread.execution_scope",
    "harnessix.agent.tool_rejections": "harnessix.thread.tool_rejections",
    "harnessix.agent.trusted_action_contracts": "harnessix.thread.trusted_action_contracts",
}
LEGACY_MODULE_NAMES = {
    **LEGACY_VOCABULARY_MODULES,
    **LEGACY_PRODUCT_CONFIG_MODULES,
    **LEGACY_THREAD_MODULES,
}


def _alias_legacy_module_names() -> None:
    """把旧模块名登记为新位置模块的别名，供执行旧版本程序文本的测试导入。

    只能在另一个平台导入的模块不建立别名：这类模块在导入时就会失败，失败方式有两种——
    缺少平台专用的依赖时抛`ImportError`；模块级代码读取本平台没有的常量时抛`AttributeError`
    （例如POSIX实现在Windows上读取`os.O_DIRECTORY`）。两种都跳过，其他异常照常抛出。
    """
    for legacy, current in LEGACY_MODULE_NAMES.items():
        try:
            module = importlib.import_module(current)
        except (ImportError, AttributeError):
            continue
        sys.modules.setdefault(legacy, module)


def pytest_configure(config: pytest.Config) -> None:
    _alias_legacy_module_names()
    config.addinivalue_line(
        "markers",
        "nightly: 每次推送的CI跳过、由nightly工作流每天运行的用例（单项耗时数分钟的容量用例）",
    )
    config.addinivalue_line(
        "markers",
        "projection_prefill_mismatch: 故意写下解析后与写入方Thread不同的投影、"
        "预期预填核对报不一致的用例",
    )


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="I/N",
        help="只运行第I片（共N片）；按测试文件稳定划分，CI用它把全量测试拆成并行任务",
    )


_SHARD_WEIGHTS = Path(__file__).with_name("shard_weights.json")


@functools.cache
def _heavy_file_shards(total: int) -> dict[str, int]:
    """耗时已知的文件按“从重到轻、放进当前最轻的一片”分配，各片总耗时接近。"""

    weights: dict[str, float] = json.loads(_SHARD_WEIGHTS.read_text(encoding="utf-8"))["files"]
    load = [0.0] * total
    assigned: dict[str, int] = {}
    for name, seconds in sorted(weights.items(), key=lambda item: (-item[1], item[0])):
        lightest = load.index(min(load))
        load[lightest] += seconds
        assigned[name] = lightest + 1
    return assigned


def shard_of(test_file: str, total: int) -> int:
    """测试文件所属的分片（从1起）。只依赖文件路径与仓库内的耗时表，各进程、各平台结果相同。

    耗时表（shard_weights.json，由scripts/shard_weights.py从CI日志生成）只列慢文件；
    其余文件很轻，按路径的CRC32均匀分散。表里没有的新文件不需要登记。
    """

    name = test_file.replace("\\", "/")
    heavy = _heavy_file_shards(total).get(name)
    return heavy if heavy is not None else zlib.crc32(name.encode("utf-8")) % total + 1


def _requested_shard(config: pytest.Config) -> tuple[int, int] | None:
    value = config.getoption("--shard")
    if value is None:
        return None
    match = re.fullmatch(r"([1-9]\d*)/([1-9]\d*)", value)
    if match is None or int(match[1]) > int(match[2]):
        raise pytest.UsageError("--shard 的写法是 I/N，且 1 <= I <= N，例如 2/3")
    return int(match[1]), int(match[2])


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """按文件分片：同一文件的用例留在同一片，模块级夹具与文件内顺序不受影响。"""

    shard = _requested_shard(config)
    if shard is None:
        return
    index, total = shard
    kept: list[pytest.Item] = []
    dropped: list[pytest.Item] = []
    for item in items:
        mine = shard_of(item.nodeid.split("::", 1)[0], total) == index
        (kept if mine else dropped).append(item)
    config.hook.pytest_deselected(items=dropped)
    items[:] = kept


def pytest_make_parametrize_id(config: pytest.Config, val: object, argname: str) -> str | None:
    """UUID文本与超长文本参数用固定ID；参数值不变。

    - 部分用例在参数里现生成uuid4；pytest-xdist要求每个worker进程收集到完全相同的用例ID，
      否则整轮拒绝运行。
    - pytest把用例ID写入环境变量PYTEST_CURRENT_TEST，Windows的环境变量上限是32767字符；
      边界用例的参数常有几万到几百万字符，直接当ID会让用例在setup阶段报错。
    """

    if isinstance(val, str) and _UUID_TEXT.fullmatch(val):
        return "uuid"
    if isinstance(val, str | bytes) and len(val) > _MAX_ID_CHARS:
        return f"{argname}-{len(val)}-{'bytes' if isinstance(val, bytes) else 'chars'}"
    return None


@pytest.fixture(scope="session", autouse=True)
def _private_windows_tmp(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Windows上把测试临时目录收紧为仅当前用户与SYSTEM可访问，并向下继承。

    POSIX上pytest的临时目录本来就是0700；Windows上它继承父目录的权限（含Administrators等），
    而产品只接受“当前用户+SYSTEM”的状态目录，且从不改写已有目录的权限，
    用例里普通mkdir出来的状态目录会被全部拒绝。
    """

    if os.name == "nt":
        _restrict_to_user_and_system(tmp_path_factory.getbasetemp())


def _restrict_to_user_and_system(directory: Path) -> None:
    listing = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=True
    )
    user_sid = listing.stdout.strip().rsplit(",", 1)[-1].strip('"')
    subprocess.run(
        [
            "icacls",
            str(directory),
            "/inheritance:r",
            "/grant:r",
            f"*{user_sid}:(OI)(CI)F",
            "*S-1-5-18:(OI)(CI)F",
        ],
        capture_output=True,
        check=True,
    )


class _PrefillMismatches(logging.Handler):
    """收集写入方预填的抽样核对报出的不一致（解析缓存的诊断日志）。"""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.fixture(autouse=True)
def _every_projection_prefill_is_checked(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> object:
    """全部测试里每次写入方预填都先解析提交的原字节并逐层比较（ADR 0168 D1）。

    产品默认每16次核对一次；测试集里每次都核对，整个测试集写下的每份投影都要满足“解析写入的原字节
    与写入方的Thread逐层相同”，不同即判这个用例失败。
    """

    monkeypatch.setattr(parsed_projection_cache, "PREFILL_CHECK_EVERY", 1)
    recorder = _PrefillMismatches()
    logger = logging.getLogger(parsed_projection_cache.__name__)
    logger.addHandler(recorder)
    try:
        yield
    finally:
        logger.removeHandler(recorder)
    if recorder.messages and request.node.get_closest_marker("projection_prefill_mismatch") is None:
        pytest.fail("写入方预填与提交原字节的解析结果不一致: " + "; ".join(recorder.messages))
