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

# 单个SKILL.md的字节上限；解析出的正文同样不得超过它。
MAX_SKILL_DOCUMENT_BYTES = 256 * 1024
# 单个资源文件的字节上限。
MAX_SKILL_RESOURCE_BYTES = 64 * 1024
# Frontmatter的字节数与行数上限。
MAX_FRONTMATTER_BYTES = 16 * 1024
MAX_FRONTMATTER_LINES = 256
# Frontmatter的结构上限：顶层键的个数、全部节点的个数、嵌套深度（层数）、单个键的字符数、
# 单个数组的项数。超过任一上限的Frontmatter被拒绝。
_MAX_FRONTMATTER_KEY_COUNT = 64
_MAX_FRONTMATTER_NODE_COUNT = 512
_MAX_FRONTMATTER_DEPTH = 16
_MAX_FRONTMATTER_KEY_CHARS = 128
_MAX_FRONTMATTER_ARRAY_ITEM_COUNT = 256
# 发现时每个来源的遍历上限：目录深度、目录数、条目数。
MAX_DISCOVERY_DEPTH = 6
MAX_DISCOVERY_DIRECTORIES = 2048
MAX_DISCOVERY_ENTRIES = 8192
# 一个来源以及整份目录可容纳的Skill数上限。
MAX_SKILLS = 2048
# 一个Skill可列出的资源文件数上限。
MAX_RESOURCES = 64
# 凭据类的文件名、目录名与后缀：路径的任何一段命中（不分大小写）都既不发现也不读取。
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
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


@dataclass(frozen=True, slots=True)
class SkillSource:
    """一个受边界约束的Skill发现根目录。"""

    source_id: str
    kind: SkillSourceKind
    root: Path

    def __post_init__(self) -> None:
        """来源标识与种类须合规；根必须是已存在的绝对路径目录，本身不是符号链接或Junction。"""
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
    """从一份SKILL.md解析出的元数据与正文。"""

    name: str
    description: str
    version: str | None
    body: str


class SkillRegistry:
    """显式Root、不可变目录与按摘要复核的Skill读取运行时。

    本对象不缓存文件内容：每次`load`与`read_resource`都重新打开来源根并读取。目录快照与访问
    审计写入`store`，`store`归调用方所有，由调用方关闭。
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
            catalog_id: 目录标识，小写字母开头，最长64个字符。
            sources: 发现的来源，1到32个，来源标识互不相同。
            store: 保存目录快照与访问事件的存储。

        Raises:
            KernelError: `skill_source_invalid`、`skill_source_duplicate`、`skill_catalog_invalid`。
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

        Raises:
            KernelError: `skill_source_unavailable`（来源根无法绑定）、`skill_read_failed`
                （遍历来源时的失败）、`skill_catalog_limit`（全部来源的Skill总数超限）、
                `skill_catalog_conflict`（保存时代次已被占用）。
        """
        with self._lock:
            manifests: list[SkillManifestSnapshot] = []
            source_snapshots: list[SkillSourceSnapshot] = []
            issues: list[SkillDiscoveryIssue] = []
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
            if len(manifests) > MAX_SKILLS:
                raise KernelError("skill_catalog_limit", "Skill目录数量超过上限")
            manifests.sort(key=lambda item: item.qualified_name)
            conflicts = tuple(
                SkillNameConflict(name=name, qualified_names=tuple(sorted(items)))
                for name, items in sorted(self._name_index(manifests).items())
                if len(items) > 1
            )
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
            return self._store.save_catalog(catalog)

    def catalog(self, *, digest: str | None = None) -> SkillCatalogSnapshot:
        """从存储读取本目录标识的快照：给出`digest`时取该摘要的，否则取最新一代。

        Raises:
            KernelError: `skill_catalog_not_found`、`skill_store_corrupt`。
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
            expected_manifest_sha256: 给出时要求找到的清单摘要与它相同。

        Raises:
            KernelError: `skill_catalog_mismatch`、`skill_name_conflict`（普通名称在多个来源里
                出现）、`skill_not_found`、`skill_contract_changed`。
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

        Raises:
            KernelError: `skill_catalog_not_found`、`skill_not_found`、`skill_name_conflict`、
                `skill_contract_changed`、`skill_source_changed`、`skill_source_unavailable`、
                `skill_content_changed`、`skill_path_denied`、`skill_content_limit`、
                `skill_resource_limit`、`skill_read_failed`，以及解析SKILL.md的错误码。
        """
        checked = SkillLoadInput.model_validate_json(request.model_dump_json())
        catalog = self.catalog(digest=checked.catalog_sha256)
        manifest = self.resolve(catalog, checked.name, checked.expected_manifest_sha256)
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

        Raises:
            KernelError: `skill_resource_path_denied`、`skill_resource_not_found`、
                `skill_resource_limit`、`skill_resource_invalid_utf8`，以及`load`的错误码。
        """
        checked = SkillResourceReadInput.model_validate_json(request.model_dump_json())
        self._validate_resource_path(checked.path)
        catalog = self.catalog(digest=checked.catalog_sha256)
        manifest = self.resolve(catalog, checked.name, checked.expected_manifest_sha256)
        try:
            source, reader = self._bound_reader(catalog, manifest)
            with reader:
                current, _ = self._read_manifest(source, reader, manifest.relative_path)
                if current != manifest:
                    raise KernelError("skill_content_changed", "Skill正文在目录捕获后发生变化")
                resources = self._resources(reader, manifest.relative_path)
                if checked.path not in resources:
                    raise KernelError("skill_resource_not_found", "Skill资源不存在或不可读取")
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
        条目数或Skill数超过上限时失败。文件名在POSIX上须恰为`SKILL.md`，在Windows上不分大小写。
        """
        queue: deque[tuple[str, int]] = deque([(".", 0)])
        paths: list[str] = []
        issues: list[SkillDiscoveryIssue] = []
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
                if _is_manifest_name(entry.name, reader.platform):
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
        `skill_source_changed`失败。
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
        只能是标量。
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
        """读取一个资源文件并解码成UTF-8文本；不是UTF-8或含NUL时拒绝。"""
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
        """资源路径必须是规范相对路径且不含凭据类名称，否则按`skill_resource_path_denied`失败。"""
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
        """路径的任何一段是否命中凭据类名称、`.env.`前缀或私钥类后缀（不分大小写）。"""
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
        其余成员返回None。
        """
        if SkillRegistry._sensitive_path(path):
            return "skill_sensitive_path_denied"
        if entry.kind in {"symlink", "special"}:
            return "skill_path_denied"
        return None

    @staticmethod
    def _is_excluded_resource(name: str, relative_path: str) -> bool:
        """判断目录成员是否不计入资源：名为`SKILL.md`（不分大小写）或是凭据类路径时返回True。"""
        return name.casefold() == "skill.md" or SkillRegistry._sensitive_path(relative_path)

    @staticmethod
    def _path_key(path: Path) -> str:
        value = os.path.abspath(path)
        return value if os.name == "posix" else value.casefold()

    @staticmethod
    def _name_index(skills: list[SkillManifestSnapshot]) -> dict[str, list[str]]:
        result: dict[str, list[str]] = defaultdict(list)
        for skill in skills:
            result[skill.name].append(skill.qualified_name)
        return result

    @staticmethod
    def _issue(source_id: str, path: str, code: str) -> SkillDiscoveryIssue:
        """构造一个发现问题：只记路径的摘要；错误码没有`skill_`前缀时补上。"""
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
        """记一条失败的访问事件；不带`skill_`前缀的错误码统一记为`skill_access_failed`。"""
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
    """拼出目录成员相对来源根的路径；`directory`为`.`时表示来源根本身，结果就是`name`。"""
    return name if directory == "." else f"{directory}/{name}"


def _join_resource_child_path(relative: str, name: str) -> str:
    """拼出资源目录成员相对`SKILL.md`所在目录的路径；`relative`为空串时结果就是`name`。"""
    return name if not relative else f"{relative}/{name}"


def _is_manifest_name(name: str, platform: str) -> bool:
    """判断文件名是否是`SKILL.md`：POSIX上必须逐字相同，Windows上不分大小写。"""
    return name == "SKILL.md" if platform == "posix" else name.casefold() == "skill.md"


def _has_manifest_file(entries: Sequence[SecureDirectoryEntry]) -> bool:
    """判断目录成员里是否有名为`SKILL.md`（不分大小写）的普通文件。"""
    return any(entry.name.casefold() == "skill.md" and entry.kind == "file" for entry in entries)


def _decode_skill_document(raw: bytes) -> str:
    """把`SKILL.md`的原字节解码为文本：原字节必须是有效UTF-8，解码后的文本不得含NUL字符。

    Raises:
        KernelError: `skill_invalid_utf8`、`skill_manifest_invalid`。
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise KernelError("skill_invalid_utf8", "Skill文档必须是有效UTF-8") from None
    if "\x00" in text:
        raise KernelError("skill_manifest_invalid", "Skill文档不能包含NUL")
    return text


def _find_frontmatter_closing_line(lines: list[str]) -> int:
    """找出Frontmatter结束分隔符`---`所在行在`lines`里的下标。

    第一行必须是`---`；结束分隔符必须出现在其后`MAX_FRONTMATTER_LINES`行之内。分隔符之前的
    行逐行累计UTF-8字节数，累计值超过`MAX_FRONTMATTER_BYTES`时立即失败。

    Raises:
        KernelError: `skill_frontmatter_missing`、`skill_frontmatter_limit`、
            `skill_frontmatter_invalid`（没有结束分隔符）。
    """
    if not lines or lines[0].strip() != "---":
        raise KernelError("skill_frontmatter_missing", "Skill文档缺少YAML Frontmatter")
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

    Raises:
        KernelError: `skill_frontmatter_invalid`、`skill_frontmatter_limit`。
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

    Raises:
        KernelError: `skill_manifest_invalid`。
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

    Raises:
        KernelError: `skill_frontmatter_invalid`、`skill_frontmatter_limit`。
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
