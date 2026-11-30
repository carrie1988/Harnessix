"""确定性派生全部严格祖先，并以单组件字典保留完整逻辑路径。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from harnessix.workspace.contracts import PlatformKind, WorkspaceResourceRequest
from harnessix.workspace.paths import normalize_workspace_path, path_comparison_key

# 一个闭包最多的父目录个数：快照至多256项资源，每条路径至多128段，严格祖先不会更多。
MAX_PARENT_PATHS = 256 * 128


class PathNodeFields(Protocol):
    """路径字典节点的字段：`decode_path_nodes`只依赖这三项，合同对象与测试替身都满足。

    Attributes:
        parent: 父节点在字典中的下标；None表示某个根下的“.”。
        name: 本段名字；根节点为“.”。
        location: 根节点所属的根（workspace或外部根名）；非根节点为None，沿父节点继承。
    """

    parent: int | None
    name: str
    location: str | None


def parent_paths(
    requests: Sequence[WorkspaceResourceRequest],
    platform: PlatformKind,
) -> tuple[tuple[str, str], ...]:
    """共享祖先按平台语义去重；等价 Windows 前缀选最小原拼写。

    返回全部请求的严格祖先（含各根本身“.”），形如`(location, path)`；按根分组，每组根在前，
    其后按比较键排序，因此父目录总在子目录之前。

    Raises:
        KernelError: `workspace_path_denied`，某个请求路径不规范。
    """
    components: dict[tuple[str, str], str] = {}
    for request in requests:
        path = normalize_workspace_path(request.path, platform)
        parts = [] if path == "." else path.split("/")
        ancestors = [".", *("/".join(parts[:i]) for i in range(1, len(parts)))]
        for ancestor in ancestors:
            parent_key = (request.location, path_comparison_key(ancestor, platform))
            name = ancestor.rsplit("/", 1)[-1]
            components[parent_key] = min(
                components.get(parent_key, name),
                name,
                key=lambda value: (len(value.encode()), value),
            )
    paths: dict[tuple[str, str], str] = {}
    for location, key in sorted(components, key=_parent_path_order):
        prefix, _, _ = key.rpartition("/")
        paths[location, key] = (
            components[location, key]
            if key == "." or not prefix
            else f"{paths[location, prefix]}/{components[location, key]}"
        )
    return tuple((location, path) for (location, _), path in paths.items())


def target_set_payload(
    requests: Sequence[WorkspaceResourceRequest],
    platform: PlatformKind,
) -> list[dict[str, str]]:
    """资源请求的规范列表，按(根, 比较键, 访问方式)排序；其摘要把父目录闭包绑定到这组请求。"""
    return [
        item.model_dump(mode="json", warnings="error")
        for item in sorted(
            requests,
            key=lambda item: (item.location, path_comparison_key(item.path, platform), item.access),
        )
    ]


def path_node_payloads(
    paths: Sequence[tuple[str, str]],
    platform: PlatformKind,
) -> list[dict[str, object]]:
    """字典索引只指向已出现父项，叶路径仍由原请求持有。"""
    indices: dict[tuple[str, str], int] = {}
    nodes: list[dict[str, object]] = []
    for location, path in paths:
        node: dict[str, object]
        if path == ".":
            node = {"parent": None, "name": ".", "location": location}
        else:
            prefix, _, name = path.rpartition("/")
            parent_key = (location, path_comparison_key(prefix or ".", platform))
            node = {"parent": indices[parent_key], "name": name, "location": None}
        indices[location, path_comparison_key(path, platform)] = len(nodes)
        nodes.append(node)
    return nodes


def decode_path_nodes(
    nodes: Sequence[PathNodeFields],
    platform: PlatformKind,
) -> tuple[tuple[str, str], ...]:
    """原字典组件重建与平台规范校验；拒绝回边、逃逸和等价重复。

    Returns:
        每个节点对应的`(location, path)`，顺序与`nodes`相同。

    Raises:
        ValueError: 根节点无效、父下标不指向之前的节点、名字含“/”或是“.”“..”、重建出的路径不规范，
            或节点重复与顺序不符合`parent_paths`的顺序。
        KernelError: `workspace_path_denied`，重建出的路径不符合平台规则。
    """
    paths: list[tuple[str, str]] = []
    for index, raw in enumerate(nodes):
        # 合同模型在调用前已校验字段类型；这里只读取节点的三个正式字段。
        parent, name, location = raw.parent, raw.name, raw.location
        if parent is None:
            location, path = _decode_root_node(name, location)
        else:
            location, path = _decode_child_node(index, parent, name, location, paths)
        if normalize_workspace_path(path, platform) != path:
            raise ValueError("父路径字典路径不规范")
        paths.append((location, path))
    # 比较键既不重复、又恰好按`parent_paths`的顺序排列，才说明字典里没有等价重复的节点。
    keys = [(location, path_comparison_key(path, platform)) for location, path in paths]
    if keys != sorted(set(keys), key=_parent_path_order):
        raise ValueError("父路径字典重复或顺序无效")
    return tuple(paths)


def _decode_root_node(name: str, location: str | None) -> tuple[str, str]:
    """解码一个根节点：根节点的名字必须是`.`，且必须带有所属的根。

    Returns:
        `(location, ".")`。

    Raises:
        ValueError: 名字不是`.`，或没有所属的根。
    """
    if name != "." or location is None:
        raise ValueError("父路径字典根节点无效")
    return location, "."


def _decode_child_node(
    index: int,
    parent: int,
    name: str,
    location: str | None,
    decoded: Sequence[tuple[str, str]],
) -> tuple[str, str]:
    """解码第`index`个非根节点：所属的根沿父节点继承，路径是父路径加上本段名字。

    只有父下标小于`index`（父节点已经解码，因此不会形成回边）、节点自身不带根、名字不是`.`或
    `..`且不含`/`时才接受；这几条保证还原出的路径不会逃出所属的根。

    Raises:
        ValueError: 不满足上述任一条件。
    """
    if parent >= index or location is not None or name in {".", ".."} or "/" in name:
        raise ValueError("父路径字典索引或组件无效")
    inherited_location, prefix = decoded[parent]
    path = name if prefix == "." else f"{prefix}/{name}"
    return inherited_location, path


def _parent_path_order(item: tuple[str, str]) -> tuple[str, bool, str]:
    """父路径的规范排序键：按根分组；每组里根本身（`.`）排第一，其余按比较键升序。

    比较键按`/`分段后，父路径是子路径的前缀，升序排列时父目录总在子目录之前。
    """
    location, key = item
    return location, key != ".", key
