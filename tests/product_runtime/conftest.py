"""product_runtime测试共享夹具：产品配置夹具`config`在`tests/product_config/conftest.py`里定义一次，这里引入后对本目录生效。"""

from __future__ import annotations

from tests.product_config.conftest import config

__all__ = ["config"]
