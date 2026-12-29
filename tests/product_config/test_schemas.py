"""提交在仓库中的示例配置可以使用。其余合同与代码是否一致由 `scripts/generate_specs.py` 检查。"""

from pathlib import Path

from harnessix.product_config.codec import decode_product_config_bytes
from harnessix.product_config.contracts import ProductConfigV2


def test_committed_v2_example_is_a_valid_strict_product_config() -> None:
    root = Path(__file__).parents[2]
    document = decode_product_config_bytes(
        (root / "docs/examples/product-config-v2.json").read_bytes()
    )
    assert isinstance(document, ProductConfigV2)
    assert [profile.profile_id for profile in document.profile_chain()] == [
        "primary",
        "backup",
    ]
