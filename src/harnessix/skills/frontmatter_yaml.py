"""SKILL.md Frontmatter的安全YAML解析：3.14及以下用PyYAML，3.15起用ruamel.yaml（Beta Issue #10）。

PyYAML 6.0.3只有CPython 3.8～3.14的预编译包，Python 3.15上安装要现场编译，
Windows上没有MSVC就装不上；ruamel.yaml只发布纯Python包。两者都只做安全加载
（不构造任意Python对象）、按YAML 1.1解析、拒绝重复键；3.14及以下的行为与此前完全相同。
3.15上的已知差异（y/n、无小数点的指数、合并键覆盖、!!omap、重复锚点、%YAML 1.2指令）
都在名称、描述、版本以外的边角写法上，见ADR 0161。
"""

from __future__ import annotations

import sys
import warnings
from typing import Final

# 当前解释器是否用PyYAML解析；为假时用ruamel.yaml。
USE_PYYAML: Final = sys.version_info < (3, 15)

if sys.version_info < (3, 15):
    import yaml
    from yaml.constructor import ConstructorError
    from yaml.nodes import MappingNode
    from yaml.resolver import BaseResolver

    class _UniqueKeySafeLoader(yaml.SafeLoader):
        """拒绝重复键与不可散列键的SafeLoader。

        只在Python 3.14及以下定义；映射构造器在模块加载时替换为`_construct_unique_mapping`。
        重复键若按PyYAML默认行为让后者覆盖前者，Skill作者看到的元数据可能与解析结果不同。
        """

    def _construct_unique_mapping(
        loader: yaml.SafeLoader, node: MappingNode, deep: bool = False
    ) -> dict[object, object]:
        """构造映射时拒绝重复的键与不可散列的键，而不是让后出现的键覆盖前一个。

        Args:
            loader: 正在加载的SafeLoader。
            node: 映射节点；合并键（`<<`）先由`flatten_mapping`展开。
            deep: 是否立即递归构造子对象，由PyYAML传入。

        Returns:
            构造出的字典。

        Raises:
            ConstructorError: 出现不可散列的键或重复键时抛出，由`load_with_pyyaml`转换为
                `FrontmatterYamlError`。
        """
        loader.flatten_mapping(node)
        result: dict[object, object] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            try:
                duplicate = key in result
            except TypeError:
                raise ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unhashable key",
                    key_node.start_mark,
                ) from None
            if duplicate:
                raise ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found duplicate key",
                    key_node.start_mark,
                )
            result[key] = loader.construct_object(value_node, deep=deep)
        return result

    _UniqueKeySafeLoader.add_constructor(
        BaseResolver.DEFAULT_MAPPING_TAG,
        _construct_unique_mapping,
    )


class FrontmatterYamlError(ValueError):
    """Frontmatter不是安全YAML时由`load_frontmatter`抛出。

    触发条件：YAML语法错误、重复键、不可散列的键、非安全标签（会构造任意Python对象的标签），
    以及解析引擎报告的其他`YAMLError`。异常不携带原始错误文本，调用方把它换成
    `skill_frontmatter_invalid`。
    """


def load_frontmatter(text: str) -> object:
    """按当前Python版本选用的引擎解析一段Frontmatter。

    Args:
        text: 两个`---`分隔符之间的Frontmatter文本。

    Returns:
        解析出的Python对象（字典、列表、标量或`None`）；结构是否合规由调用方检查。

    Raises:
        FrontmatterYamlError: 文本不是安全YAML时抛出。
    """

    return load_with_pyyaml(text) if USE_PYYAML else load_with_ruamel(text)


def load_with_pyyaml(text: str) -> object:
    """3.14及以下：PyYAML的SafeLoader加重复键检查，与此前相同。

    Args:
        text: Frontmatter文本。

    Returns:
        解析出的Python对象。

    Raises:
        FrontmatterYamlError: PyYAML报告任何`YAMLError`时抛出。
    """

    try:
        return yaml.load(text, Loader=_UniqueKeySafeLoader)
    except yaml.YAMLError:
        raise FrontmatterYamlError from None


def load_with_ruamel(text: str) -> object:
    """3.15起：ruamel.yaml的纯Python安全加载，按YAML 1.1解析，重复键报错。

    调用时会在进程范围内忽略`YAMLWarning`类警告（`warnings.filterwarnings`），这项设置在调用后
    仍然有效。

    Args:
        text: Frontmatter文本。

    Returns:
        解析出的Python对象。

    Raises:
        FrontmatterYamlError: ruamel.yaml报告任何`YAMLError`时抛出。
    """

    from ruamel.yaml import YAML
    from ruamel.yaml.error import YAMLError, YAMLWarning

    # 1.1里无小数点的指数、重复锚点等只发警告；终端界面里的警告会打乱画面。
    warnings.filterwarnings("ignore", category=YAMLWarning)
    loader = YAML(typ="safe", pure=True)
    loader.version = (1, 1)
    loader.allow_duplicate_keys = False
    try:
        return loader.load(text)
    except YAMLError:
        raise FrontmatterYamlError from None
