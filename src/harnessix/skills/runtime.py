"""发现、校验并按需读取不可执行Skill内容；路径与内容摘要在每次访问时复核。

Skill是来源根目录之下的`SKILL.md`（YAML Frontmatter加Markdown正文）及其同目录的文本资源。
`SkillRegistry.discover`在显式给定的来源根之下有界地遍历，生成不含正文的目录快照；`load`与
`read_resource`按快照里的摘要重新读取并核对，内容在发现之后有任何变化都拒绝。

安全边界：全部文件访问经`SecureWorkspaceReader`，不跟随符号链接，不越出来源根；凭据类文件名
（`.env`、私钥等）既不发现也不读取；Frontmatter只做安全YAML加载，并限制大小与结构。这里只读取
文本：不执行Skill附带的任何脚本，Skill的内容也不授予工具或权限。
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import threading
from collections import defaultdict, deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.execution.contracts import canonical_digest
from harnessix.skills.contracts import (
    SkillCatalogSnapshot,
    SkillContent,
    SkillDiscoveryIssue,
    SkillLoadInput,
    SkillManifestSnapshot,
    SkillNameConflict,
    SkillResourceContent,
    SkillResourceReadInput,
    SkillSourceKind,
    SkillSourceSnapshot,
    skill_catalog_snapshot_digest,
    skill_manifest_snapshot_digest,
    skill_source_snapshot_digest,
)
from harnessix.skills.frontmatter_yaml import FrontmatterYamlError, load_frontmatter
from harnessix.skills.store import SQLiteSkillStore
from harnessix.workspace.snapshot import SecureDirectoryEntry, SecureWorkspaceReader

# 单个`SKILL.md`的字节上限：256 KiB（262144 字节），与合同字段`content_utf8_bytes`的上限相同；
# 去掉Frontmatter与首尾空白后的正文按UTF-8编码同样不得超过它。超过时按`skill_content_limit`拒绝。
MAX_SKILL_DOCUMENT_BYTES = 256 * 1024
# 单个资源文件的字节上限：64 KiB（65536 字节）；超过时按`skill_resource_limit`拒绝。
MAX_SKILL_RESOURCE_BYTES = 64 * 1024
# Frontmatter（开头`---`与结束`---`之间的行）按UTF-8编码累计的字节上限：16 KiB（16384 字节）。
MAX_FRONTMATTER_BYTES = 16 * 1024
# 结束分隔符`---`必须出现在开头`---`之后的前 256 行之内，否则按缺少结束分隔符拒绝。
MAX_FRONTMATTER_LINES = 256
# Frontmatter的结构上限，超过任一上限的Frontmatter都被拒绝。
# 顶层对象的键个数上限：64 个；超过时按`skill_frontmatter_invalid`拒绝。
_MAX_FRONTMATTER_KEY_COUNT = 64
# 整个Frontmatter的节点总数上限（对象、数组与标量各计 1 个，含顶层对象）：512 个。
_MAX_FRONTMATTER_NODE_COUNT = 512
# 节点嵌套深度上限：顶层对象为第 0 层，任何节点所在层数大于 16 时拒绝。
_MAX_FRONTMATTER_DEPTH = 16
# 对象中单个键的长度上限，单位是Unicode字符数：128 个字符。
_MAX_FRONTMATTER_KEY_CHARS = 128
# 单个数组的元素个数上限：256 项。
_MAX_FRONTMATTER_ARRAY_ITEM_COUNT = 256
# 发现时目录遍历的深度上限：来源根为第 0 层，第 6 层的目录仍会列出，但其中的子目录不再进入，
# 每个这样的子目录记一个`skill_discovery_depth`问题。列资源时以`SKILL.md`所在目录为第 0 层，
# 同样不进入第 6 层之下的子目录（不记问题）。
MAX_DISCOVERY_DEPTH = 6
# 发现一个来源时最多遍历的目录个数（含来源根）：2048 个；超过时整次发现按`skill_catalog_limit`失败。
MAX_DISCOVERY_DIRECTORIES = 2048
# 目录成员个数上限：既是单个目录一次列出的成员上限（发现与列资源都适用），也是发现一个来源时
# 累计看到的成员总数上限；超过时发现按`skill_catalog_limit`失败，列资源按
# `skill_resource_limit`失败。
MAX_DISCOVERY_ENTRIES = 8192
# Skill个数上限：一个来源里找到的`SKILL.md`个数、以及全部来源合计的有效Skill个数都不得超过
# 2048 个（与合同`SkillCatalogSnapshot.skills`的上限相同）；超过时按`skill_catalog_limit`失败。
MAX_SKILLS = 2048
# 一个Skill可列出的资源文件个数上限：64 个；第 65 个出现时按`skill_resource_limit`失败。
MAX_RESOURCES = 64
# Skill清单文件的文件名；三个平台都要求逐字相同（合同`SkillManifestSnapshot.relative_path`的要求）。
_MANIFEST_FILE_NAME = "SKILL.md"
# 凭据类的文件名与目录名（比较前先`casefold`）：路径的任何一段与其中之一相同时，该路径既不发现
# 也不读取，防止Skill目录里的密钥、凭据或Git对象被当作Skill内容或资源返回给模型。
_SENSITIVE_NAMES = frozenset(
    {
        ".env",
        ".git",
        ".ssh",
        ".aws",
        ".gnupg",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
    }
)
# 私钥与证书容器的文件后缀：路径的任何一段（`casefold`之后）以其中之一结尾时同样拒绝。
# 以`.env.`开头的路径段（如`.env.local`）也被拒绝，判断写在`SkillRegistry._sensitive_path`里。
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


@dataclass(frozen=True, slots=True)
class SkillSource:
    """一个受边界约束的Skill发现根目录。

    由受信宿主创建（产品里由`product_actions.skill_composition.product_skill_sources`给出用户目录
    与Workspace目录两个来源），交给`SkillRegistry`；创建时立即校验，创建后不可变。根目录之下的
    全部文件都不可信。

    Attributes:
        source_id: 来源标识，小写字母开头，其后是小写字母、数字、`_`、`.`、`-`，总长 1 到 64 个
            字符；同一个`SkillRegistry`内互不相同，也是限定名称`<source_id>/<name>`的前半段。
        kind: 来源种类，取`bundled`（随产品内置）、`user`（用户目录）或`workspace`
            （Workspace之内）；只作标签，不产生权限或覆盖优先级。
        root: 来源根目录的绝对路径；必须是已存在的普通目录，本身不是符号链接或Windows Junction。
    """

    source_id: str
    kind: SkillSourceKind
    root: Path

    def __post_init__(self) -> None:
        """校验来源标识、种类与根目录，不合规时立即拒绝创建。

        流程：
        1. 来源标识不匹配`[a-z][a-z0-9_.-]{0,63}`或种类不在三种取值之内时拒绝；
        2. 根目录不是绝对路径时拒绝；
        3. 不跟随链接地读取根目录的状态，读取失败（不存在、无权限）时拒绝；
        4. 根目录不是目录、是符号链接或是Junction时拒绝，防止来源根被替换为指向别处的链接。

        Raises:
            KernelError: 第 1、2、4 步不通过时错误码为`skill_source_invalid`；第 3 步读取失败时
                错误码为`skill_source_unavailable`。
        """
        if re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", self.source_id) is None or self.kind not in {
            "bundled",
            "user",
            "workspace",
        }:
            raise KernelError("skill_source_invalid", "Skill来源身份无效")
        if not self.root.is_absolute():
            raise KernelError("skill_source_invalid", "Skill来源Root必须是绝对路径")
        try:
            info = self.root.stat(follow_symlinks=False)
            is_junction = bool(getattr(self.root, "is_junction", lambda: False)())
        except OSError:
            raise KernelError("skill_source_unavailable", "Skill来源Root不可用") from None
        if not stat.S_ISDIR(info.st_mode) or self.root.is_symlink() or is_junction:
            raise KernelError("skill_source_invalid", "Skill来源Root必须是普通目录")


@dataclass(frozen=True, slots=True)
class _ParsedSkill:
    """从一份`SKILL.md`解析出的元数据与正文，只在本模块内部传递。

    Attributes:
        name: Skill的普通名称：Frontmatter的`name`，缺省时取`SKILL.md`所在目录的名称；连续空白已
            折叠成一个空格。是否符合名称格式由随后构造的`SkillManifestSnapshot`校验。
        description: Frontmatter的`description`，连续空白已折叠成一个空格。
        version: Frontmatter的`version`（整数已转成十进制文本），连续空白已折叠；未声明时为`None`。
        body: Frontmatter之后的Markdown正文，已去掉首尾空白，非空，UTF-8编码不超过
            `MAX_SKILL_DOCUMENT_BYTES`。
    """

    name: str
    description: str
    version: str | None
    body: str


class SkillRegistry:
    """显式Root、不可变目录与按摘要复核的Skill读取运行时。

    本对象不缓存文件内容：每次`load`与`read_resource`都重新打开来源根并读取。目录快照与访问
    审计写入`store`，`store`归调用方所有，由调用方关闭。

    由受信宿主创建（产品里由`product_actions.skill_composition`与`skill_diagnostics`创建），被
    `skills.actions`的执行器与模型工具使用。`discover`持有实例内的可重入锁，同一实例上的多次
    发现串行执行；`load`与`read_resource`不持锁，它们写审计时依赖`store`自己的事务。`store`是
    单线程SQLite连接，因此实例只应在创建`store`的线程上使用。
    """

    def __init__(
        self,
        *,
        catalog_id: str,
        sources: tuple[SkillSource, ...],
        store: SQLiteSkillStore,
    ) -> None:
        """绑定目录标识、来源与存储；不访问文件系统。

        Args:
            catalog_id: 目录标识，匹配`[a-z][a-z0-9_.-]{0,63}`（小写字母开头，最长 64 个字符）；
                快照与访问事件都按它归类保存。
            sources: 发现的来源，1 到 32 个，来源标识互不相同；每个来源在创建时已校验过根目录。
            store: 保存目录快照与访问事件的存储，归调用方所有，本对象不关闭它。

        Raises:
            KernelError: 来源个数为 0 或超过 32 时为`skill_source_invalid`；来源标识重复时为
                `skill_source_duplicate`；目录标识不合规时为`skill_catalog_invalid`。
        """
        if not sources or len(sources) > 32:
            raise KernelError("skill_source_invalid", "Skill来源数量必须为1到32")
        if len({source.source_id for source in sources}) != len(sources):
            raise KernelError("skill_source_duplicate", "Skill来源身份重复")
        if re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", catalog_id) is None:
            raise KernelError("skill_catalog_invalid", "Skill目录身份无效")
        self._catalog_id = catalog_id
        self._sources = {source.source_id: source for source in sources}
        self._store = store
        self._lock = threading.RLock()

    def discover(self) -> SkillCatalogSnapshot:
        """遍历全部来源，生成并保存新一代的目录快照，返回保存后的快照。

        单个SKILL.md的问题（解析失败、路径被拒绝、同一来源内限定名称重复等）只记入`issues`，
        不影响其余Skill；不同来源的同名Skill都保留，并记入`conflicts`。来源根无法打开、遍历
        失败或超过上限时整体失败，不保存任何快照。

        流程（全程持有实例锁）：
        1. 按来源标识升序逐个发现来源，收集有效清单与问题，并为每个来源生成带摘要的来源快照；
           任一来源失败时整次发现失败；
        2. 全部来源的有效Skill合计超过`MAX_SKILLS`时失败；
        3. 清单按限定名称排序，由普通名称推导同名冲突索引；
        4. 向存储取下一代代次，组装目录快照并计算`catalog_sha256`（不含代次与捕获时间）；
        5. 交给存储在一个事务内保存；代次已被其他发现占用时失败，已保存的快照不变。

        Returns:
            存储保存后的目录快照副本，代次是该目录标识已保存的最大代次加 1。

        Raises:
            KernelError: `skill_source_unavailable`（来源根无法绑定）、`skill_read_failed`
                （遍历来源时的失败）、`skill_catalog_limit`（全部来源的Skill总数超限）、
                `skill_catalog_conflict`（保存时代次已被占用）。
        """
        with self._lock:
            # 全部来源的有效清单、来源快照与发现问题，按来源标识升序累积。
            manifests: list[SkillManifestSnapshot] = []
            source_snapshots: list[SkillSourceSnapshot] = []
            issues: list[SkillDiscoveryIssue] = []
            # 第 1 步：逐个来源发现；来源快照先用占位摘要构造，再按其余字段算出真正的摘要。
            for source in sorted(self._sources.values(), key=lambda item: item.source_id):
                source_manifests, source_issues, root_sha256, source_revision = (
                    self._discover_source(source)
                )
                manifests.extend(source_manifests)
                issues.extend(source_issues)
                source_candidate = SkillSourceSnapshot.model_construct(
                    _fields_set=None,
                    source_id=source.source_id,
                    kind=source.kind,
                    root_sha256=root_sha256,
                    source_revision=source_revision,
                    skill_count=len(source_manifests),
                    source_sha256="0" * 64,
                )
                source_snapshots.append(
                    SkillSourceSnapshot(
                        **source_candidate.model_dump(exclude={"source_sha256"}),
                        source_sha256=skill_source_snapshot_digest(source_candidate),
                    )
                )
            # 第 2、3 步：总数检查、排序与同名冲突索引。
            if len(manifests) > MAX_SKILLS:
                raise KernelError("skill_catalog_limit", "Skill目录数量超过上限")
            manifests.sort(key=lambda item: item.qualified_name)
            conflicts = tuple(
                SkillNameConflict(name=name, qualified_names=tuple(sorted(items)))
                for name, items in sorted(self._name_index(manifests).items())
                if len(items) > 1
            )
            # 第 4 步：组装快照；摘要字段先填占位值，再按不含代次与捕获时间的内容计算。
            generation = self._store.next_generation(self._catalog_id)
            catalog_candidate = SkillCatalogSnapshot.model_construct(
                _fields_set=None,
                catalog_id=self._catalog_id,
                generation=generation,
                captured_at=utc_now(),
                sources=tuple(source_snapshots),
                skills=tuple(manifests),
                conflicts=conflicts,
                issues=tuple(
                    sorted(issues, key=lambda item: (item.source_id, item.path_sha256, item.code))
                ),
                catalog_sha256="0" * 64,
            )
            catalog = SkillCatalogSnapshot(
                **catalog_candidate.model_dump(exclude={"catalog_sha256"}),
                catalog_sha256=skill_catalog_snapshot_digest(catalog_candidate),
            )
            # 第 5 步：保存；存储会重新校验快照，并要求代次正好是下一代。
            return self._store.save_catalog(catalog)

    def catalog(self, *, digest: str | None = None) -> SkillCatalogSnapshot:
        """从存储读取本目录标识的快照：给出`digest`时取该摘要的，否则取最新一代。

        Args:
            digest: 目录快照的`catalog_sha256`（64 位小写十六进制）；多代快照摘要相同时取其中
                最新的一代。为`None`时取最新一代。

        Returns:
            存储中校验通过的目录快照。

        Raises:
            KernelError: 没有符合条件的快照时为`skill_catalog_not_found`；保存的正文损坏或与
                索引不符时为`skill_store_corrupt`。
        """
        return self._store.load_catalog(self._catalog_id, digest=digest)

    def resolve(
        self,
        catalog: SkillCatalogSnapshot,
        name: str,
        expected_manifest_sha256: str | None = None,
    ) -> SkillManifestSnapshot:
        """在目录里按名称找到一个Skill的清单；只查目录，不访问文件系统。

        Args:
            catalog: 要查的目录快照，必须属于本运行时的目录标识。
            name: 含`/`时按限定名称（来源标识/名称）查找，否则按普通名称。
            expected_manifest_sha256: 给出时要求找到的清单摘要与它相同；为`None`时不核对摘要。

        Returns:
            名称对应的唯一一份清单快照。

        Raises:
            KernelError: 目录标识不是本运行时的时为`skill_catalog_mismatch`；普通名称在多个来源
                里出现时为`skill_name_conflict`（必须改用限定名称）；找不到时为`skill_not_found`；
                清单摘要与`expected_manifest_sha256`不同时为`skill_contract_changed`。
        """
        if catalog.catalog_id != self._catalog_id:
            raise KernelError("skill_catalog_mismatch", "Skill目录不属于当前运行时")
        if "/" in name:
            matches = [item for item in catalog.skills if item.qualified_name == name]
        else:
            matches = [item for item in catalog.skills if item.name == name]
            if len(matches) > 1:
                raise KernelError("skill_name_conflict", "Skill普通名称存在冲突，必须使用限定名称")
        if not matches:
            raise KernelError("skill_not_found", "Skill不存在")
        selected = matches[0]
        if expected_manifest_sha256 not in {None, selected.manifest_sha256}:
            raise KernelError("skill_contract_changed", "Skill调用绑定的清单摘要不一致")
        return selected

    def load(self, request: SkillLoadInput) -> SkillContent:
        """读取一个Skill的正文与资源列表，并为这次访问记一条审计事件。

        按请求绑定的目录摘要取快照、解析出清单，再重新打开来源根读取SKILL.md：来源仍在配置里
        且根目录未被更换、重新解析出的清单与快照里的完全相同，才返回正文。解析出清单之后的失败
        同样记入审计。返回时审计事件已经提交。

        流程：
        1. 把请求按合同重新校验一遍（调用方可能传入用`model_construct`绕过校验的对象）；
        2. 按`catalog_sha256`取目录快照，按名称与期望清单摘要解析出清单；这两步失败时直接抛出，
           不记审计（此时还没有可绑定的清单）；
        3. 重新打开来源根并核对根目录身份，重新读取并解析`SKILL.md`，要求得到的清单与快照中的
           完全相同，再列出资源；
        4. 第 3 步的任何`KernelError`先记一条失败审计（错误码不带`skill_`前缀时记为
           `skill_access_failed`），再原样抛出；
        5. 成功时记一条成功审计，结果摘要按不含正文的结果计算，然后返回结果。

        Args:
            request: 加载请求，绑定目录摘要、名称（普通名称或限定名称）与期望的清单摘要。

        Returns:
            Skill正文、正文的SHA-256、有效版本与资源相对路径列表（升序，最多`MAX_RESOURCES`项）。

        Raises:
            KernelError: `skill_catalog_not_found`、`skill_not_found`、`skill_name_conflict`、
                `skill_contract_changed`、`skill_source_changed`、`skill_source_unavailable`、
                `skill_content_changed`、`skill_path_denied`、`skill_content_limit`、
                `skill_resource_limit`、`skill_read_failed`，以及解析SKILL.md的错误码。
        """
        checked = SkillLoadInput.model_validate_json(request.model_dump_json())
        catalog = self.catalog(digest=checked.catalog_sha256)
        manifest = self.resolve(catalog, checked.name, checked.expected_manifest_sha256)
        # 从这里起的失败都记入审计：重新绑定来源根、复核清单、列资源。
        try:
            source, reader = self._bound_reader(catalog, manifest)
            with reader:
                current, parsed = self._read_manifest(source, reader, manifest.relative_path)
                if current != manifest:
                    raise KernelError("skill_content_changed", "Skill正文在目录捕获后发生变化")
                resources = self._resources(reader, manifest.relative_path)
            result = SkillContent(
                catalog_sha256=catalog.catalog_sha256,
                manifest_sha256=manifest.manifest_sha256,
                qualified_name=manifest.qualified_name,
                effective_version=manifest.effective_version,
                content=parsed.body,
                content_sha256=hashlib.sha256(parsed.body.encode()).hexdigest(),
                resources=resources,
            )
        except KernelError as error:
            self._record_failure(catalog, manifest, "load", None, error.code)
            raise
        self._store.record_access(
            catalog=catalog,
            operation="load",
            manifest_sha256=manifest.manifest_sha256,
            resource_path=None,
            outcome="succeeded",
            result_sha256=canonical_digest(result.model_dump(mode="json", exclude={"content"})),
        )
        return result

    def read_resource(self, request: SkillResourceReadInput) -> SkillResourceContent:
        """读取Skill目录下的一个文本资源，并为这次访问记一条审计事件。

        在`load`的全部核对之上，路径还必须出现在该Skill当前的资源列表里；资源须是不超过
        `MAX_SKILL_RESOURCE_BYTES`、不含NUL的UTF-8文本。

        流程：
        1. 按合同重新校验请求，并在访问任何文件之前拒绝不规范或凭据类的资源路径（不记审计）；
        2. 取目录快照并解析清单（不记审计）；
        3. 重新绑定来源根、复核`SKILL.md`的清单、列出当前资源，要求请求的路径在资源列表里，
           再读取并解码资源文件；
        4. 第 3 步的任何`KernelError`先记一条带资源路径摘要的失败审计，再原样抛出；
        5. 成功时记一条成功审计（结果摘要不含资源正文），然后返回结果。

        Args:
            request: 资源读取请求，在加载请求之上带资源相对`SKILL.md`所在目录的路径（以`/`分隔）。

        Returns:
            资源的UTF-8文本、文本的SHA-256，以及绑定的目录摘要、清单摘要与限定名称。

        Raises:
            KernelError: `skill_resource_path_denied`、`skill_resource_not_found`、
                `skill_resource_limit`、`skill_resource_invalid_utf8`，以及`load`的错误码。
        """
        checked = SkillResourceReadInput.model_validate_json(request.model_dump_json())
        self._validate_resource_path(checked.path)
        catalog = self.catalog(digest=checked.catalog_sha256)
        manifest = self.resolve(catalog, checked.name, checked.expected_manifest_sha256)
        # 从这里起的失败都记入审计，审计里的资源路径只保存摘要。
        try:
            source, reader = self._bound_reader(catalog, manifest)
            with reader:
                current, _ = self._read_manifest(source, reader, manifest.relative_path)
                if current != manifest:
                    raise KernelError("skill_content_changed", "Skill正文在目录捕获后发生变化")
                resources = self._resources(reader, manifest.relative_path)
                if checked.path not in resources:
                    raise KernelError("skill_resource_not_found", "Skill资源不存在或不可读取")
                # 资源路径相对`SKILL.md`所在目录；`SKILL.md`在来源根时目录部分为空串。
                manifest_dir = manifest.relative_path.rpartition("/")[0]
                full_path = f"{manifest_dir}/{checked.path}" if manifest_dir else checked.path
                body = self._read_utf8(reader, full_path, MAX_SKILL_RESOURCE_BYTES)
            result = SkillResourceContent(
                catalog_sha256=catalog.catalog_sha256,
                manifest_sha256=manifest.manifest_sha256,
                qualified_name=manifest.qualified_name,
                path=checked.path,
                content=body,
                content_sha256=hashlib.sha256(body.encode()).hexdigest(),
            )
        except KernelError as error:
            self._record_failure(catalog, manifest, "read_resource", checked.path, error.code)
            raise
        self._store.record_access(
            catalog=catalog,
            operation="read_resource",
            manifest_sha256=manifest.manifest_sha256,
            resource_path=checked.path,
            outcome="succeeded",
            result_sha256=canonical_digest(result.model_dump(mode="json", exclude={"content"})),
        )
        return result

    def _discover_source(
        self, source: SkillSource
    ) -> tuple[list[SkillManifestSnapshot], list[SkillDiscoveryIssue], str, str]:
        """发现一个来源，返回（有效清单，问题，根摘要，来源修订摘要）。

        同一来源内限定名称重复的清单全部剔除，各记一个问题。

        流程：
        1. 打开来源根，计算根摘要（规范化绝对路径加根目录对象身份）；
        2. 列出全部`SKILL.md`路径，并收集遍历时被拒绝的路径问题；
        3. 逐个读取并解析`SKILL.md`；单个文件失败只记一个问题（错误码来自失败原因），继续下一个；
        4. 同一来源内限定名称出现不止一次时，这些清单全部剔除，每份各记一个
           `skill_duplicate_qualified_name`问题，防止目录遍历顺序决定哪一份生效；
        5. 由根摘要、有效清单摘要与问题列表计算来源修订摘要。

        Args:
            source: 要发现的来源。

        Returns:
            四元组：按限定名称升序的有效清单；本来源的全部发现问题（未排序）；根摘要；来源修订摘要。

        Raises:
            KernelError: 打开来源根或遍历失败时抛出，错误码由`_reader_error`换成Skill错误码，
                读取上限类错误换成`skill_catalog_limit`。
        """
        issues: list[SkillDiscoveryIssue] = []
        manifests: list[SkillManifestSnapshot] = []
        try:
            with SecureWorkspaceReader(source.root) as reader:
                root_sha256 = canonical_digest(
                    {"path": self._path_key(reader.path), "identity": reader.root_identity}
                )
                paths, scan_issues = self._manifest_paths(source, reader)
                issues.extend(scan_issues)
                for path in paths:
                    try:
                        manifest, _ = self._read_manifest(source, reader, path)
                        manifests.append(manifest)
                    except KernelError as error:
                        issues.append(self._issue(source.source_id, path, error.code))
        except KernelError as error:
            raise self._reader_error(error, limit_code="skill_catalog_limit") from None
        # 第 4 步：按限定名称分组，只保留恰好出现一次的清单。
        groups: dict[str, list[SkillManifestSnapshot]] = defaultdict(list)
        for manifest in manifests:
            groups[manifest.qualified_name].append(manifest)
        valid: list[SkillManifestSnapshot] = []
        for items in groups.values():
            if len(items) == 1:
                valid.append(items[0])
                continue
            issues.extend(
                self._issue(source.source_id, item.relative_path, "skill_duplicate_qualified_name")
                for item in items
            )
        valid.sort(key=lambda item: item.qualified_name)
        # 第 5 步：来源修订摘要；问题按（路径摘要，错误码）排序，使摘要与遍历顺序无关。
        source_revision = canonical_digest(
            {
                "root": root_sha256,
                "skills": [item.manifest_sha256 for item in valid],
                "issues": [
                    (item.path_sha256, item.code)
                    for item in sorted(issues, key=lambda item: (item.path_sha256, item.code))
                ],
            }
        )
        return valid, issues, root_sha256, source_revision

    def _manifest_paths(
        self, source: SkillSource, reader: SecureWorkspaceReader
    ) -> tuple[list[str], list[SkillDiscoveryIssue]]:
        """广度优先遍历来源根，返回全部SKILL.md的相对路径（已排序）与遍历中记下的问题。

        凭据类路径、符号链接与特殊文件不进入，只记问题；达到深度上限的目录不再下探。目录数、
        条目数或Skill数超过上限时失败。文件名在三个平台上都须恰为`SKILL.md`；只有大小写不同的
        文件（如`skill.md`）不采用，记一个`skill_manifest_name_case`问题。

        Args:
            source: 正在发现的来源，只用它的来源标识记问题。
            reader: 已打开的来源根安全读取器，由调用方关闭。

        Returns:
            二元组：全部`SKILL.md`相对来源根的路径（POSIX按原样升序，Windows按`casefold`后升序）；
            遍历中被拒绝的路径与被截断的目录各自对应的问题。

        Raises:
            KernelError: 遍历的目录超过`MAX_DISCOVERY_DIRECTORIES`、累计成员超过
                `MAX_DISCOVERY_ENTRIES`、`SKILL.md`超过`MAX_SKILLS`时为`skill_catalog_limit`；
                列目录失败时为`_reader_error`换出的错误码。
        """
        # 广度优先队列，每项是（目录相对来源根的路径，目录深度）；来源根记作`.`，深度为 0。
        queue: deque[tuple[str, int]] = deque([(".", 0)])
        paths: list[str] = []
        issues: list[SkillDiscoveryIssue] = []
        # 已出队的目录个数与累计看到的目录成员个数，分别与两个上限比较。
        directories = 0
        entries_seen = 0
        while queue:
            directory, depth = queue.popleft()
            directories += 1
            if directories > MAX_DISCOVERY_DIRECTORIES:
                raise KernelError("skill_catalog_limit", "Skill发现目录数量超过上限")
            try:
                entries = reader.list_directory(directory, max_entries=MAX_DISCOVERY_ENTRIES)
            except KernelError as error:
                raise self._reader_error(error, limit_code="skill_catalog_limit") from None
            for entry in entries:
                entries_seen += 1
                if entries_seen > MAX_DISCOVERY_ENTRIES:
                    raise KernelError("skill_catalog_limit", "Skill发现条目数量超过上限")
                path = _join_child_path(directory, entry.name)
                denied_code = self._find_denied_entry_code(path, entry)
                if denied_code is not None:
                    issues.append(self._issue(source.source_id, path, denied_code))
                    continue
                if entry.kind == "directory":
                    if depth >= MAX_DISCOVERY_DEPTH:
                        issues.append(self._issue(source.source_id, path, "skill_discovery_depth"))
                    else:
                        queue.append((path, depth + 1))
                    continue
                if entry.name == _MANIFEST_FILE_NAME:
                    paths.append(path)
                    if len(paths) > MAX_SKILLS:
                        raise KernelError("skill_catalog_limit", "Skill发现数量超过上限")
        return sorted(
            paths, key=lambda item: item if reader.platform == "posix" else item.casefold()
        ), issues

    def _bound_reader(
        self, catalog: SkillCatalogSnapshot, manifest: SkillManifestSnapshot
    ) -> tuple[SkillSource, SecureWorkspaceReader]:
        """为读取一个Skill重新打开它的来源根，返回来源与已打开的reader（由调用方关闭）。

        来源必须仍在配置里、种类未变，且根目录的路径与对象身份等于发现时记下的；否则按
        `skill_source_changed`失败。这项核对防止来源根在发现之后被替换为另一个目录（例如被删除后
        同名重建或换成挂载点），使读取落到与目录快照不同的对象上。

        Args:
            catalog: 清单所属的目录快照，提供发现时记下的根摘要。
            manifest: 要读取的Skill清单。

        Returns:
            二元组：配置中的来源；已打开且核对过根身份的安全读取器，调用方负责关闭（用`with`）。

        Raises:
            KernelError: 来源已不在配置里、快照里没有该来源或来源种类改变、根摘要不一致时为
                `skill_source_changed`；打开根目录失败时为`_reader_error`换出的错误码，读取上限类
                错误换成`skill_source_unavailable`。
        """
        source = self._sources.get(manifest.source_id)
        snapshot = next(
            (item for item in catalog.sources if item.source_id == manifest.source_id), None
        )
        if source is None or snapshot is None or source.kind != manifest.source_kind:
            raise KernelError("skill_source_changed", "Skill来源绑定已经变化")
        try:
            reader = SecureWorkspaceReader(source.root)
        except KernelError as error:
            raise self._reader_error(error, limit_code="skill_source_unavailable") from None
        root_sha256 = canonical_digest(
            {"path": self._path_key(reader.path), "identity": reader.root_identity}
        )
        if root_sha256 != snapshot.root_sha256:
            reader.close()
            raise KernelError("skill_source_changed", "Skill来源Root已经变化")
        return source, reader

    def _read_manifest(
        self,
        source: SkillSource,
        reader: SecureWorkspaceReader,
        relative_path: str,
    ) -> tuple[SkillManifestSnapshot, _ParsedSkill]:
        """读取并解析一份SKILL.md，返回它的清单快照与解析结果。

        清单绑定文件原字节的SHA-256；元数据不满足清单合同时按`skill_manifest_invalid`失败。

        流程：
        1. 读取文件原字节，最多`MAX_SKILL_DOCUMENT_BYTES`；
        2. 解析Frontmatter与正文；
        3. 计算元数据摘要（名称、描述、版本的规范JSON摘要）与原字节的SHA-256；没有声明版本时，
           有效版本取`sha256:`加内容摘要的前 16 位十六进制；
        4. 构造清单并计算`manifest_sha256`，再按合同完整校验。

        Args:
            source: 文件所属的来源，提供来源标识与种类。
            reader: 已打开的来源根安全读取器。
            relative_path: `SKILL.md`相对来源根的路径，以`/`分隔。

        Returns:
            二元组：清单快照；解析结果（含正文）。

        Raises:
            KernelError: 读取失败时为`_reader_error`换出的错误码，超过大小上限时为
                `skill_content_limit`；解析失败时为`_parse_skill`的错误码；名称、描述、版本或路径
                不满足清单合同时为`skill_manifest_invalid`。
        """
        try:
            raw = reader.read_file(relative_path, max_bytes=MAX_SKILL_DOCUMENT_BYTES)
        except KernelError as error:
            raise self._reader_error(error, limit_code="skill_content_limit") from None
        parsed = self._parse_skill(raw, relative_path)
        metadata_sha256 = canonical_digest(
            {"name": parsed.name, "description": parsed.description, "version": parsed.version}
        )
        content_sha256 = hashlib.sha256(raw).hexdigest()
        candidate = SkillManifestSnapshot.model_construct(
            _fields_set=None,
            source_id=source.source_id,
            source_kind=source.kind,
            name=parsed.name,
            qualified_name=f"{source.source_id}/{parsed.name}",
            description=parsed.description,
            declared_version=parsed.version,
            effective_version=parsed.version or f"sha256:{content_sha256[:16]}",
            relative_path=relative_path,
            content_utf8_bytes=len(raw),
            content_sha256=content_sha256,
            metadata_sha256=metadata_sha256,
            manifest_sha256="0" * 64,
        )
        try:
            manifest = SkillManifestSnapshot(
                **candidate.model_dump(exclude={"manifest_sha256"}),
                manifest_sha256=skill_manifest_snapshot_digest(candidate),
            )
        except ValidationError:
            raise KernelError("skill_manifest_invalid", "Skill清单元数据无效") from None
        return manifest, parsed

    @staticmethod
    def _parse_skill(raw: bytes, relative_path: str) -> _ParsedSkill:
        """把SKILL.md拆成Frontmatter与正文，取出名称、描述与版本。

        Frontmatter没有`name`时用文件所在目录的名称。名称、描述与版本里的连续空白折叠成一个空格；
        正文去掉首尾空白，不得为空。

        流程：
        1. 原字节按UTF-8解码，不得含NUL；
        2. 找到Frontmatter的结束分隔符，过程中检查Frontmatter的行数与字节数；
        3. 以安全YAML加载Frontmatter并检查结构上限；
        4. 取出名称、描述与版本；
        5. 结束分隔符之后的内容去掉首尾空白作为正文，正文为空或按UTF-8编码超过
           `MAX_SKILL_DOCUMENT_BYTES`时拒绝。

        Args:
            raw: `SKILL.md`的原字节。
            relative_path: `SKILL.md`相对来源根的路径；Frontmatter没有`name`时取其上一级目录名。
                `SKILL.md`直接位于来源根时这个目录名是空串，随后的清单校验会拒绝空名称。

        Returns:
            解析出的名称、描述、版本与正文。

        Raises:
            KernelError: `skill_invalid_utf8`、`skill_frontmatter_missing`、
                `skill_frontmatter_invalid`、`skill_frontmatter_limit`、`skill_manifest_invalid`、
                `skill_content_empty`、`skill_content_limit`。
        """
        lines = _decode_skill_document(raw).splitlines(keepends=True)
        closing = _find_frontmatter_closing_line(lines)
        loaded = _load_frontmatter_mapping(lines[1:closing])
        # Frontmatter没有`name`时，用`SKILL.md`所在目录的名称作为Skill名称。
        fallback_name = relative_path.rpartition("/")[0].rpartition("/")[2]
        name, description, version = _extract_manifest_metadata(loaded, fallback_name)
        body = "".join(lines[closing + 1 :]).strip()
        if not body:
            raise KernelError("skill_content_empty", "Skill正文不能为空")
        if len(body.encode()) > MAX_SKILL_DOCUMENT_BYTES:
            raise KernelError("skill_content_limit", "Skill正文超过上限")
        return _ParsedSkill(name=name, description=description, version=version, body=body)

    @staticmethod
    def _validate_yaml_shape(
        value: object, *, depth: int = 0, nodes: list[int] | None = None
    ) -> None:
        """递归限制Frontmatter的结构。

        节点不超过512个、深度不超过16层；键是不超过128个字符的字符串；数组不超过256项；叶子
        只能是标量。这些上限防止恶意Frontmatter用深层嵌套或大量节点耗尽解析与校验的资源。

        Args:
            value: 当前要检查的节点；顶层调用传入加载出的整个Frontmatter对象。
            depth: 当前节点的层数，顶层为 0；只由递归调用传入。
            nodes: 共享的节点计数器（单元素列表）；顶层调用传`None`，由本函数新建。

        Raises:
            KernelError: 节点总数超过`_MAX_FRONTMATTER_NODE_COUNT`或层数超过
                `_MAX_FRONTMATTER_DEPTH`时为`skill_frontmatter_limit`；单个节点不合规时为
                `_validate_frontmatter_node`的错误码。
        """
        # 节点计数器在整个递归中共享：顶层调用新建计数器，递归调用沿用同一个计数器。
        counter = nodes if nodes is not None else [0]
        counter[0] += 1
        if counter[0] > _MAX_FRONTMATTER_NODE_COUNT or depth > _MAX_FRONTMATTER_DEPTH:
            raise KernelError("skill_frontmatter_limit", "Skill Frontmatter结构超过上限")
        for child in _validate_frontmatter_node(value):
            SkillRegistry._validate_yaml_shape(child, depth=depth + 1, nodes=counter)

    def _resources(self, reader: SecureWorkspaceReader, manifest_path: str) -> tuple[str, ...]:
        """列出一个Skill可读取的资源：SKILL.md所在目录之下的普通文件，路径相对该目录，已排序。

        不包括：SKILL.md本身、凭据类路径、符号链接与特殊文件，以及自带SKILL.md的子目录（那是
        另一个Skill）。超过深度上限的子目录不再下探；资源数超过上限时按`skill_resource_limit`
        失败。

        Args:
            reader: 已打开的来源根安全读取器。
            manifest_path: `SKILL.md`相对来源根的路径。

        Returns:
            资源相对`SKILL.md`所在目录的路径（以`/`分隔），升序；没有资源时为空元组。

        Raises:
            KernelError: 资源超过`MAX_RESOURCES`个或单个目录成员超过`MAX_DISCOVERY_ENTRIES`个时
                为`skill_resource_limit`；某个文件名不能构成规范相对路径（例如含反斜杠）时为
                `skill_resource_path_denied`，整个列表失败；列目录的其他失败为`_reader_error`
                换出的错误码。
        """
        manifest_dir = manifest_path.rpartition("/")[0] or "."
        # 队列项依次是：目录相对来源根的路径、目录相对`SKILL.md`所在目录的路径（起点为空串）、
        # 目录的深度。
        queue: deque[tuple[str, str, int]] = deque([(manifest_dir, "", 0)])
        resources: list[str] = []
        while queue:
            directory, relative, depth = queue.popleft()
            try:
                entries = reader.list_directory(directory, max_entries=MAX_DISCOVERY_ENTRIES)
            except KernelError as error:
                raise self._reader_error(error, limit_code="skill_resource_limit") from None
            # 自带`SKILL.md`的子目录是另一个Skill，整棵子树都不属于正在列资源的这个Skill。
            if relative and _has_manifest_file(entries):
                continue
            for entry in entries:
                child_relative = _join_resource_child_path(relative, entry.name)
                if self._is_excluded_resource(entry.name, child_relative):
                    continue
                if entry.kind == "directory" and depth < MAX_DISCOVERY_DEPTH:
                    full_path = _join_child_path(directory, entry.name)
                    queue.append((full_path, child_relative, depth + 1))
                elif entry.kind == "file":
                    self._validate_resource_path(child_relative)
                    resources.append(child_relative)
                    if len(resources) > MAX_RESOURCES:
                        raise KernelError("skill_resource_limit", "Skill资源数量超过上限")
        return tuple(sorted(resources))

    @staticmethod
    def _read_utf8(reader: SecureWorkspaceReader, path: str, maximum: int) -> str:
        """读取一个资源文件并解码成UTF-8文本；不是UTF-8或含NUL时拒绝。

        Args:
            reader: 已打开的来源根安全读取器。
            path: 资源文件相对来源根的路径。
            maximum: 允许读取的最大字节数；调用方传`MAX_SKILL_RESOURCE_BYTES`。

        Returns:
            解码后的文本。

        Raises:
            KernelError: 文件超过`maximum`字节时为`skill_resource_limit`；不是有效UTF-8或含NUL
                时为`skill_resource_invalid_utf8`；其他读取失败为`_reader_error`换出的错误码。
        """
        try:
            raw = reader.read_file(path, max_bytes=maximum)
        except KernelError as error:
            raise SkillRegistry._reader_error(error, limit_code="skill_resource_limit") from None
        try:
            body = raw.decode("utf-8")
        except UnicodeError:
            raise KernelError("skill_resource_invalid_utf8", "Skill资源必须是UTF-8文本") from None
        if "\x00" in body:
            raise KernelError("skill_resource_invalid_utf8", "Skill资源不能包含NUL")
        return body

    @classmethod
    def _validate_resource_path(cls, path: str) -> None:
        """资源路径必须是规范相对路径且不含凭据类名称，否则按`skill_resource_path_denied`失败。

        规范相对路径指：非空，不以`/`开头，不含反斜杠，按`/`切分后没有空段、`.`或`..`。这项检查
        在读取文件之前拒绝越出Skill目录的路径与凭据文件。

        Args:
            path: 资源相对`SKILL.md`所在目录的路径。

        Raises:
            KernelError: 不满足上述条件或命中凭据类名称时为`skill_resource_path_denied`。
        """
        parts = path.split("/")
        if (
            not path
            or path.startswith("/")
            or "\\" in path
            or any(part in {"", ".", ".."} for part in parts)
            or cls._sensitive_path(path)
        ):
            raise KernelError("skill_resource_path_denied", "Skill资源路径不受允许")

    @staticmethod
    def _sensitive_path(path: str) -> bool:
        """路径的任何一段是否命中凭据类名称、`.env.`前缀或私钥类后缀（不分大小写）。

        Args:
            path: 以`/`分隔的相对路径。

        Returns:
            任何一段`casefold`后在`_SENSITIVE_NAMES`中、以`.env.`开头或以`_SENSITIVE_SUFFIXES`
            之一结尾时返回True，否则返回False。
        """
        return any(
            part.casefold() in _SENSITIVE_NAMES
            or part.casefold().startswith(".env.")
            or part.casefold().endswith(_SENSITIVE_SUFFIXES)
            for part in path.split("/")
        )

    @staticmethod
    def _find_denied_entry_code(path: str, entry: SecureDirectoryEntry) -> str | None:
        """找出发现阶段拒绝的目录成员对应的问题码。

        凭据类路径返回`skill_sensitive_path_denied`，符号链接与特殊文件返回`skill_path_denied`，
        文件名与`SKILL.md`只有大小写不同的普通文件返回`skill_manifest_name_case`，其余成员返回None。

        Args:
            path: 成员相对来源根的路径。
            entry: 安全读取器列出的目录成员，提供成员种类。

        Returns:
            应记录的问题码；成员是普通文件或目录、路径不敏感、文件名也不是大小写写错的`SKILL.md`
            时返回`None`，表示可以继续处理。
        """
        if SkillRegistry._sensitive_path(path):
            return "skill_sensitive_path_denied"
        if entry.kind in {"symlink", "special"}:
            return "skill_path_denied"
        return _find_manifest_name_issue_code(entry)

    @staticmethod
    def _is_excluded_resource(name: str, relative_path: str) -> bool:
        """判断目录成员是否不计入资源：名为`SKILL.md`（不分大小写）或是凭据类路径时返回True。

        Args:
            name: 成员的文件名或目录名。
            relative_path: 成员相对`SKILL.md`所在目录的路径。

        Returns:
            应排除时返回True；否则返回False，由调用方按成员种类继续处理。
        """
        return name.casefold() == "skill.md" or SkillRegistry._sensitive_path(relative_path)

    @staticmethod
    def _path_key(path: Path) -> str:
        """把来源根路径换成用于根摘要的比较键。

        Args:
            path: 安全读取器解析出的来源根路径。

        Returns:
            绝对路径文本；在非POSIX系统（Windows）上再`casefold`，因为那里的路径不分大小写。
        """
        value = os.path.abspath(path)
        return value if os.name == "posix" else value.casefold()

    @staticmethod
    def _name_index(skills: list[SkillManifestSnapshot]) -> dict[str, list[str]]:
        """按普通名称为清单建立索引，用于推导跨来源的同名冲突。

        Args:
            skills: 全部有效清单。

        Returns:
            普通名称到限定名称列表的映射；列表按`skills`中的出现顺序排列，长度大于 1 的项即冲突。
        """
        result: dict[str, list[str]] = defaultdict(list)
        for skill in skills:
            result[skill.name].append(skill.qualified_name)
        return result

    @staticmethod
    def _issue(source_id: str, path: str, code: str) -> SkillDiscoveryIssue:
        """构造一个发现问题：只记路径的摘要；错误码没有`skill_`前缀时补上。

        路径只以摘要保存，避免把来源目录里的文件名（可能含用户信息）写进持久化的目录快照。

        Args:
            source_id: 问题所在来源的标识。
            path: 问题路径，相对来源根。
            code: 问题码；不以`skill_`开头时加上该前缀，以满足合同`SkillDiscoveryIssue.code`的格式。

        Returns:
            新建的发现问题。
        """
        normalized = code if code.startswith("skill_") else f"skill_{code}"
        return SkillDiscoveryIssue(
            source_id=source_id,
            code=normalized,
            path_sha256=canonical_digest(path),
        )

    def _record_failure(
        self,
        catalog: SkillCatalogSnapshot,
        manifest: SkillManifestSnapshot,
        operation: str,
        resource_path: str | None,
        error_code: str,
    ) -> None:
        """记一条失败的访问事件；不带`skill_`前缀的错误码统一记为`skill_access_failed`。

        Args:
            catalog: 访问绑定的目录快照。
            manifest: 访问绑定的清单。
            operation: 访问种类，取`load`或`read_resource`。
            resource_path: `read_resource`时是资源相对路径（审计只存摘要）；`load`时为`None`。
            error_code: 导致失败的`KernelError`错误码。

        Raises:
            KernelError: 写审计失败时由存储抛出（如`skill_store_corrupt`），此时调用方原本的错误
                不再向上传出。
        """
        safe_code = error_code if error_code.startswith("skill_") else "skill_access_failed"
        self._store.record_access(
            catalog=catalog,
            operation=operation,  # type: ignore[arg-type]
            manifest_sha256=manifest.manifest_sha256,
            resource_path=resource_path,
            outcome="failed",
            error_code=safe_code,
        )

    @staticmethod
    def _reader_error(error: KernelError, *, limit_code: str) -> KernelError:
        """把安全读取层的`workspace_*`错误码换成Skill的稳定错误码。

        超过读取上限时用调用方给的`limit_code`；不在映射表里的错误码一律换成`skill_read_failed`。

        Args:
            error: 安全读取层抛出的错误。
            limit_code: `workspace_snapshot_limit`要换成的Skill错误码，由调用方按场景给出
                （发现时`skill_catalog_limit`，读正文时`skill_content_limit`，读资源时
                `skill_resource_limit`，重新绑定来源根时`skill_source_unavailable`）。

        Returns:
            换码后的新错误（调用方用`raise ... from None`抛出）：`workspace_changed`与
            `workspace_observation_failed`换成`skill_source_changed`；`workspace_path_denied`与
            `workspace_wrong_file_type`换成`skill_path_denied`；`workspace_parent_missing`与
            `workspace_binding_invalid`换成`skill_source_unavailable`；其余换成`skill_read_failed`。
        """
        if error.code in {"workspace_changed", "workspace_observation_failed"}:
            return KernelError("skill_source_changed", "Skill来源在读取期间发生变化")
        if error.code == "workspace_snapshot_limit":
            return KernelError(limit_code, "Skill读取超过上限")
        if error.code in {"workspace_path_denied", "workspace_wrong_file_type"}:
            return KernelError("skill_path_denied", "Skill路径不受允许")
        if error.code in {"workspace_parent_missing", "workspace_binding_invalid"}:
            return KernelError("skill_source_unavailable", "Skill来源不可用")
        return KernelError("skill_read_failed", "Skill安全读取失败")


def _join_child_path(directory: str, name: str) -> str:
    """拼出目录成员相对来源根的路径；`directory`为`.`时表示来源根本身，结果就是`name`。

    Args:
        directory: 成员所在目录相对来源根的路径，来源根本身记作`.`。
        name: 成员名。

    Returns:
        以`/`分隔的相对路径。
    """
    return name if directory == "." else f"{directory}/{name}"


def _join_resource_child_path(relative: str, name: str) -> str:
    """拼出资源目录成员相对`SKILL.md`所在目录的路径；`relative`为空串时结果就是`name`。

    Args:
        relative: 成员所在目录相对`SKILL.md`所在目录的路径；`SKILL.md`所在目录本身为空串。
        name: 成员名。

    Returns:
        以`/`分隔的相对路径。
    """
    return name if not relative else f"{relative}/{name}"


def _find_manifest_name_issue_code(entry: SecureDirectoryEntry) -> str | None:
    """找出文件名与`SKILL.md`只有大小写不同的普通文件对应的问题码。

    清单合同要求文件名逐字是`SKILL.md`（`SkillManifestSnapshot.relative_path`）。macOS与Windows的
    文件系统默认不区分大小写，用户容易把文件名写成`skill.md`；这样的文件不采用，但要记下问题，
    `harnessix skills list`才能告诉用户改名，而不是让Skill无声地消失。

    Args:
        entry: 安全读取器列出的目录成员。

    Returns:
        成员是普通文件、文件名不是`SKILL.md`但`casefold`后等于`skill.md`时返回
        `skill_manifest_name_case`；其余返回`None`。
    """
    is_miscased = entry.name != _MANIFEST_FILE_NAME and entry.name.casefold() == "skill.md"
    return "skill_manifest_name_case" if entry.kind == "file" and is_miscased else None


def _has_manifest_file(entries: Sequence[SecureDirectoryEntry]) -> bool:
    """判断目录成员里是否有名为`SKILL.md`（不分大小写）的普通文件。

    Args:
        entries: 一个目录的全部成员。

    Returns:
        有这样的普通文件时返回True（该目录是另一个Skill），否则返回False。
    """
    return any(entry.name.casefold() == "skill.md" and entry.kind == "file" for entry in entries)


def _decode_skill_document(raw: bytes) -> str:
    """把`SKILL.md`的原字节解码为文本：原字节必须是有效UTF-8，解码后的文本不得含NUL字符。

    文件开头的UTF-8 BOM（字节`EF BB BF`）不属于正文，解码后去掉：PowerShell 5.1的
    `Set-Content -Encoding UTF8`与Windows记事本都会写入BOM，保留它会让第一行不等于`---`。
    清单里的内容摘要与字节数仍按含BOM的原字节计算。

    Args:
        raw: `SKILL.md`的原字节。

    Returns:
        解码后的完整文本，不含开头的BOM。

    Raises:
        KernelError: 不是有效UTF-8时为`skill_invalid_utf8`；含NUL时为`skill_manifest_invalid`。
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise KernelError("skill_invalid_utf8", "Skill文档必须是有效UTF-8") from None
    if "\x00" in text:
        raise KernelError("skill_manifest_invalid", "Skill文档不能包含NUL")
    return text.removeprefix("\ufeff")


def _find_frontmatter_closing_line(lines: list[str]) -> int:
    """找出Frontmatter结束分隔符`---`所在行在`lines`里的下标。

    第一行必须是`---`；结束分隔符必须出现在其后`MAX_FRONTMATTER_LINES`行之内。分隔符之前的
    行逐行累计UTF-8字节数，累计值超过`MAX_FRONTMATTER_BYTES`时立即失败。

    Args:
        lines: `SKILL.md`按行切分的文本，每行保留行尾换行符。

    Returns:
        结束分隔符的行下标（大于等于 1）；Frontmatter是下标 1 到该下标之前的行。

    Raises:
        KernelError: 第一行不是`---`时为`skill_frontmatter_missing`；字节数超限时为
            `skill_frontmatter_limit`；前`MAX_FRONTMATTER_LINES`行内没有结束分隔符时为
            `skill_frontmatter_invalid`。
    """
    if not lines or lines[0].strip() != "---":
        raise KernelError("skill_frontmatter_missing", "Skill文档缺少YAML Frontmatter")
    # 开头分隔符之后已累计的Frontmatter字节数（UTF-8编码，含换行符）。
    frontmatter_bytes = 0
    for index, line in enumerate(lines[1 : MAX_FRONTMATTER_LINES + 1], start=1):
        if line.strip() == "---":
            return index
        frontmatter_bytes += len(line.encode())
        if frontmatter_bytes > MAX_FRONTMATTER_BYTES:
            raise KernelError("skill_frontmatter_limit", "Skill Frontmatter超过上限")
    raise KernelError("skill_frontmatter_invalid", "Skill Frontmatter缺少结束分隔符")


def _load_frontmatter_mapping(frontmatter_lines: list[str]) -> dict[Any, Any]:
    """以安全YAML加载Frontmatter：结果必须是对象，顶层键不超过`_MAX_FRONTMATTER_KEY_COUNT`个，
    结构不超过`_validate_yaml_shape`的上限。

    Args:
        frontmatter_lines: 两个`---`之间的行，保留行尾换行符。

    Returns:
        加载出的顶层对象。

    Raises:
        KernelError: 不是安全YAML、结果不是对象、顶层键超过 64 个或节点不合规时为
            `skill_frontmatter_invalid`；结构超过上限时为`skill_frontmatter_limit`。
    """
    try:
        loaded: Any = load_frontmatter("".join(frontmatter_lines))
    except FrontmatterYamlError:
        raise KernelError("skill_frontmatter_invalid", "Skill Frontmatter不是安全YAML") from None
    if not isinstance(loaded, dict) or len(loaded) > _MAX_FRONTMATTER_KEY_COUNT:
        raise KernelError("skill_frontmatter_invalid", "Skill Frontmatter必须是有界对象")
    SkillRegistry._validate_yaml_shape(loaded)
    return loaded


def _extract_manifest_metadata(
    loaded: dict[Any, Any], fallback_name: str
) -> tuple[str, str, str | None]:
    """从Frontmatter取出名称、描述与版本，三者中的连续空白都折叠成一个空格。

    没有`name`时名称取`fallback_name`；名称与描述必须是字符串；`version`可以缺省，给出时必须是
    字符串或整数（整数转成十进制文本）。

    Args:
        loaded: 加载出的Frontmatter顶层对象。
        fallback_name: 没有`name`键时使用的名称，即`SKILL.md`所在目录的名称。

    Returns:
        三元组（名称，描述，版本）；没有声明版本时版本为`None`。

    Raises:
        KernelError: 名称或描述不是字符串（缺少`description`也算）、或版本既不是字符串也不是
            整数时为`skill_manifest_invalid`。
    """
    raw_name = loaded.get("name", fallback_name)
    raw_description = loaded.get("description")
    raw_version = loaded.get("version")
    if not isinstance(raw_name, str) or not isinstance(raw_description, str):
        raise KernelError("skill_manifest_invalid", "Skill名称和描述必须是文本")
    if raw_version is not None and not isinstance(raw_version, str | int):
        raise KernelError("skill_manifest_invalid", "Skill版本必须是文本或整数")
    name = " ".join(raw_name.split())
    description = " ".join(raw_description.split())
    version = None if raw_version is None else " ".join(str(raw_version).split())
    return name, description, version


def _validate_frontmatter_node(value: object) -> Iterable[object]:
    """校验Frontmatter的一个节点本身，返回还需要递归校验的子节点。

    对象的键必须是不超过 128 个字符的字符串，返回对象的全部值；数组不超过 256 项，返回数组的
    全部元素；其余节点只能是字符串、整数、浮点数、布尔值或空值，返回空元组。

    Args:
        value: 要校验的节点。

    Returns:
        需要继续递归校验的子节点：对象的值、数组的元素，标量时为空元组。

    Raises:
        KernelError: 键不是字符串或超过 128 个字符、或节点是其他类型（如日期）时为
            `skill_frontmatter_invalid`；数组超过 256 项时为`skill_frontmatter_limit`。
    """
    if isinstance(value, dict):
        if any(not isinstance(key, str) or len(key) > _MAX_FRONTMATTER_KEY_CHARS for key in value):
            raise KernelError("skill_frontmatter_invalid", "Skill Frontmatter键无效")
        return value.values()
    if isinstance(value, list):
        if len(value) > _MAX_FRONTMATTER_ARRAY_ITEM_COUNT:
            raise KernelError("skill_frontmatter_limit", "Skill Frontmatter数组超过上限")
        return value
    if not isinstance(value, str | int | float | bool | None):
        raise KernelError("skill_frontmatter_invalid", "Skill Frontmatter值类型无效")
    return ()
