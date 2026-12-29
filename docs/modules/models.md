---
doc_type: module-design
status: current
version: 46
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - models
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/models/test_proxy.py
  - tests/models/test_silence.py
  - tests/host/test_models.py
  - tests/coding/test_chat.py
supersedes: []
---

# 模型连接（models）模块设计

## 模块摘要

[`src/harnessix/models`](../../src/harnessix/models/) 保存与模型服务连接有关、又不依赖具体 SDK 的规则：端点与超时的配置、
代理的选择、流式回复静默过久的处理。请求与回复的转换由 LangChain 的官方适配器完成，见 [`coding`](coding.md) 中的
`compatible_chat` 与 `claude_chat`；由配置创建模型的入口是 [`host.models.chat_model`](../../src/harnessix/host/models.py)。

- 不负责：发送请求、保存用量、计算费用。

## 需求背景

用户会连接公有云、兼容 OpenAI 的第三方服务与自行部署的模型。它们的端点、代理与静默行为差异大，SDK 的默认处理会出现
等待过久、误走代理、明文发送密钥等问题。

## 设计目标

1. 明文 HTTP 只允许本机，或用户明确声明的内网自托管服务。
2. 连接已经失效时及时重试，不一直等待；写大文件时的长时间静默不误判。
3. 启动时只加载用到的 SDK。

## 架构

```mermaid
flowchart LR
    C[产品配置] --> M[host.models.chat_model]
    M --> P[proxy：是否使用代理]
    M --> S[silence：静默时限]
    M --> O[CompatibleChat]
    M --> A[ClaudeChat]
    O & A --> L[LiveChat<br/>预览、重试、修复参数]
```

## 一次模型调用的流程

1. 按端点决定直连还是使用代理；自托管服务不经过代理。
2. 发送请求，`AttentiveTransport` 按字节计算静默时间，服务发送的心跳也算有响应。
3. 收到工具调用的开头之后不再限制静默，只受整次请求的时限约束。
4. 服务故障时重试，次数与间隔由配置决定；重试前告诉界面。
5. 主模型在输出内容之前彻底失败时，改用备用模型。

## 接口与数据结构

| 名称 | 说明 |
|---|---|
| `config.validate_endpoint_url` | 校验并规范端点 |
| `config.is_private_network_host` | 是否是内网主机 |
| `config.provider_kind_traits` | 一种接口的固定特征 |
| `proxy.model_request_proxy` | 本次请求使用的代理；None 表示直连 |
| `silence.AttentiveTransport` | 静默过久时按读取超时处理 |

## 失败与超时

| 情况 | 处理 |
|---|---|
| 静默超过上限 | 按读取超时处理，可以重试 |
| 只配置了 SOCKS 代理 | 提示不支持，不会误以为已经走代理 |
| 错误码与说明 | 只对外提供固定的说明，不含服务返回的原文 |

## 安全

- 密钥只放在请求头中，不写入日志与错误说明。
- 自托管服务的密钥至少 16 个字符，否则预检不通过。

## 测试

- [`tests/models/test_proxy.py`](../../tests/models/test_proxy.py)、[`tests/models/test_silence.py`](../../tests/models/test_silence.py)：代理与静默。
- [`tests/host/test_models.py`](../../tests/host/test_models.py)：配置到请求参数的转换。
- [`tests/coding/test_chat.py`](../../tests/coding/test_chat.py)：重试、预览、截断与参数修复。

## 源码阅读顺序

1. [`config.py`](../../src/harnessix/models/config.py)
2. [`proxy.py`](../../src/harnessix/models/proxy.py)、[`silence.py`](../../src/harnessix/models/silence.py)
3. [`host/models.py`](../../src/harnessix/host/models.py)

## 限制

- 只记录令牌用量；费用由界面按内置牌价估算，`harnessix exec --max-cost` 把费用折算成令牌上限。
- 请求字节数与片段数的上限配置仍可填写，但不再生效；长度由上下文压缩控制。
