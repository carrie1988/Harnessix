---
doc_type: module-design
status: current
version: 12
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - domain
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/unit/test_file_lock.py
  - tests/governance/test_module_layers.py
supersedes: []
---

# 基础类型（domain）模块设计

## 模块摘要

[`src/harnessix/domain`](../../src/harnessix/domain/) 位于依赖的最底层，不导入本项目的其他模块，只包含多个包都要使用的
类型：错误、合同的基类、摘要、文件锁，以及执行配置中环境变量与路径的规则。

## 需求背景

错误码、摘要与路径规则如果各自实现，写法会逐渐不同：同一种失败得到不同的分类，同一份内容算出不同的摘要。

## 设计目标

1. 没有依赖，任何包都可以使用，不会形成循环。
2. 只放两个以上的包共用的内容；只有一处使用的放在使用它的包里。

## 架构

```mermaid
flowchart BT
    domain
    protocol --> domain
    product_config --> domain
    product_state --> domain
    host --> domain
    app_server --> domain
    product_runtime --> domain
```

## 接口与数据结构

| 名称 | 说明 |
|---|---|
| `errors.KernelError` | 可以展示给用户的错误：稳定的错误码、说明、重试是否可能成功 |
| `errors.FailureCategory` | 失败的分类，回答“谁该处理” |
| `models.ContractModel` | 数据合同的基类 |
| `models.utc_now` | 带时区的当前时间 |
| `digests.digest` | 规范 JSON 的 SHA-256 |
| `file_lock.acquire_exclusive_file_lock` | 进程之间的独占锁，进程退出时自动释放 |
| `profile_environment` | 执行配置中环境变量与路径的规则 |

## 流程

执行失败时，产生错误的模块抛出 `KernelError`；协议服务把错误码与说明写入响应；界面按错误码选择说明与建议。其他异常统一转换成固定的错误码，原文不对外。

## 失败处理

文件锁已被占用时抛出 `BlockingIOError`，不等待。

## 安全

错误说明不包含第三方异常的原文、路径与凭据。

## 测试

- [`tests/unit/test_file_lock.py`](../../tests/unit/test_file_lock.py)：两个进程争用，以及进程退出后释放。
- [`tests/governance/test_module_layers.py`](../../tests/governance/test_module_layers.py)：本包不导入其他模块。

## 源码阅读顺序

1. [`src/harnessix/domain/errors.py`](../../src/harnessix/domain/errors.py)
2. [`src/harnessix/domain/models.py`](../../src/harnessix/domain/models.py)、[`src/harnessix/domain/digests.py`](../../src/harnessix/domain/digests.py)
3. [`src/harnessix/domain/file_lock.py`](../../src/harnessix/domain/file_lock.py)、[`src/harnessix/domain/profile_environment.py`](../../src/harnessix/domain/profile_environment.py)

## 限制

界面没有登记的错误码只显示原始说明，新增错误码时需要同时在界面的说明表中登记。
