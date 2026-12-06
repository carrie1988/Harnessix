"""服务端默认思考的云端模型名单。

百炼qwen3.8系列默认推送思考内容（2026-11-10实测flash与max），产品写文件工具的参数要整段生成完才
一次发出；代码较长时流中静默常超过30秒空闲读取，被当成连接中断。配置向导因此为名单里的模型写入
思考型传输限额（空闲读取180秒、单请求900秒、输出32768，见`wizard._THINKING_LIMITS`）。
运行时按配置字面使用这些值，不再替旧向导写下的值放宽；旧配置需要重新运行`harnessix code configure`。
"""

from __future__ import annotations

from harnessix.product_config.vendors import endpoint_host


def reasons_by_default(base_url: str, model: str) -> bool:
    """判断模型是否是已求证在服务端默认思考的云端模型。

    名单里的模型即使配置没有声明思考协议（请求里不带思考参数）也会思考，所以配置向导
    （`wizard.build_product_config`）为它们写入思考型传输限额（`wizard._THINKING_LIMITS`）。
    运行时不调用本函数，配置里写下的等待时间与输出上限按字面生效。

    Args:
        base_url: 端点的接口地址。
        model: 模型名。

    Returns:
        端点是百炼共享域名（含北京专属域名）且模型以`qwen3.8`开头，或端点是`open.bigmodel.cn`
        且模型以`glm-5.3`开头时为真。
    """

    host = endpoint_host(base_url)
    # 智谱GLM-5.3系列强制思考、不能关闭（智谱文档，2026-11-10）。
    return (host == "dashscope.aliyuncs.com" and model.startswith("qwen3.8")) or (
        host == "open.bigmodel.cn" and model.startswith("glm-5.3")
    )
