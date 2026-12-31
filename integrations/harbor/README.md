# Harnessix 的 Harbor 适配

在 Harbor 0.25.0 的任务容器中安装产品，经公开协议完成一轮对话，并导出补丁与事件。依赖装在 Harbor 自己的环境中，不进入产品的 `uv.lock`。

操作步骤、隔离方式与限制见[评测接入说明](../../docs/operations/evaluation-integrations.md)。

```bash
uv run --frozen pytest tests/integrations
integrations/harbor/.venv/bin/python -m pytest tests/integrations/test_harbor_adapter.py
```

第二条命令使用真实的 Harbor，要先在它的环境中安装本项目与 pytest；没有安装 Harbor 时，第一条命令会跳过这部分测试。
