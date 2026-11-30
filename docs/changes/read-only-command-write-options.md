---
doc_type: change-design
status: current
version: 1
code_revision: a90a0006fd11f5d0e5f46b3ea55fb4e300940c86
owners:
  - core
modules:
  - product_config
  - product_ui
related_adrs:
  - docs/adr/0128-host-command-approval-rules.md
related_tests:
  - tests/product_config/test_command_rules.py
  - tests/product_ui/test_approval_rules.py
supersedes: []
---

# 内置只读命令带上会写文件的选项时询问

## 1. 文档摘要

沙箱外命令的免询问规则（ADR 0128）把`tree`当作只输出名称的命令、放行任意选项，对`file`只检查选项形状。
`tree -o <文件>`、`tree -R`和`file -C`因此不经询问就在沙箱外写文件。本次让这几个选项交给用户批准，其余
内置只读命令不变。决策记在[ADR 0128第2版](../adr/0128-host-command-approval-rules.md)。

## 2. 需求背景

重构会话的文档补全子代理读代码时发现，发版会话在0.10.0b62的代码上复核并实测：

| 命令行 | 0.10.0b62的判定 | 实际效果 |
|---|---|---|
| `tree -o src/main.py` | 只读，免询问 | 用目录列表覆盖`src/main.py`（tree 2.1.1） |
| `tree -ao out.txt` | 只读，免询问 | 写出`out.txt`：tree接受合写的短选项 |
| `tree -R -L 1` | 只读，免询问 | 在每层子目录写出`00Tree.html`，不需要`-o` |
| `file -C -m magic` | 只读，免询问 | 写出`magic.mgc`（file 5.41） |
| `file --comp -m magic` | 只读，免询问 | 同上：getopt_long接受长选项缩写 |

影响范围：0.10.0b14起，macOS与Linux上在沙箱外运行的命令（沙箱不可用，或模型使用`host_command`）。路径仍须
通过读工具的敏感名称规则，`.env`、密钥、`.git`等不会被写；写入内容是目录列表或编译后的魔数文件，不由
模型任意指定。Windows不受影响：PowerShell的只读集合里没有`tree`和`file`。

## 3. 设计目标与非目标

- 目标：内置只读命令免询问时确实不写文件；新的写法先有测试。
- 非目标：
  - 不把“list类放行任意选项”改成逐命令的选项白名单。白名单会让`ls -la`、`du -sh`这类常用写法都要逐个
    列出，漏列就多问一次；本次逐个核对过其余命令，没有写文件的选项，按禁用表处理即可；
  - 不改Git只读子命令：`--output`、`--ext-diff`、`--no-index`已禁用，Git的diff选项不接受缩写（实测
    `git diff --outp=x`以129退出）；
  - 不改PowerShell规则、保存的命令前缀和服务端审批策略。

## 4. 总体架构

改动只在`product_config/command_rules.py`。终端界面的`CommandRules.reason`与完成证据的
`is_read_only_command`都经`read_only_paths`判定，二者随之一致：带这些选项的命令要询问，完成证据也不再把它
当作只读命令。

## 5. 接口设计与数据结构

- `_POSIX_WRITE_SHORT_OPTIONS`：`tree`的`o`、`R`，`file`的`C`。
- `_POSIX_WRITE_LONG_OPTIONS`：`file`的`--compile`。
- `_writes_files(name, word)`：单短横线的选项逐个字母查表；双短横线的选项取`=`之前的部分，是某个禁用长选项
  的前缀即算写文件（只有`--`时不算）。
- `read_only_paths`在POSIX下遇到`_writes_files`为真的选项返回None。没有新增或变化的公共合同、Schema、事件、
  错误码与配置项。

## 6. 流程与数据流

判定流程不变：切词 → 查只读集合 → 逐个检查选项与路径。新增的一步在选项检查里，命中时整条命令不免询问，
走原有的审批窗口。

## 7. 失败、恢复、取消与超时

不涉及：判定是纯文本计算，命中时的结果是“询问用户”，没有新的失败路径。

## 8. 持久化与数据流程

不涉及。已保存的命令前缀规则不受影响：用户自己保存过`tree *`时，`tree -o x`仍按规则自动批准，这是用户的
显式选择（ADR 0128“成本与风险”第3条）。

## 9. 安全与信任边界

收紧免询问的范围：此前模型能不经批准在沙箱外写工作区内的非敏感文件，现在这些写法回到逐条批准。判定宁可
多问：`tree -Po x`这类合写里出现`o`也询问，即使`o`其实属于别的选项的值。

## 10. 可观测与错误分类

不涉及新事件。命中时审批记录里没有“只读命令，无需询问”的原因，与其他需要批准的命令相同。

## 11. 部署、兼容与回退

- 不需要迁移，规则文件格式不变。
- 回退：删除两张禁用表与`read_only_paths`里的一处判断。

## 12. 限制与风险

- 禁用表靠逐个核对命令的帮助说明得出（GNU coreutils、tree 2.1.1、file 5.41、macOS自带命令）。其他实现或以后的
  版本新增写文件的选项时，要再加测试和表项；新增内置只读命令时也要同样核对。
- 合写的短选项按字母判断会多问：例如`tree -P foo`本身不受影响，但`-Po`这类合写会询问。

## 13. 验证

- `tests/product_config/test_command_rules.py`：上表5条命令行以及`tree -R -H . -o out.html`、`tree -aRL 1`、
  `file --compile -m magic`都返回None；`tree -L 2 -a src`、`tree -H . -J`、`file src/app.py`、
  `file -b --mime-type logo.png`照常免询问。
- `tests/product_ui/test_approval_rules.py`：终端界面的`CommandRules`对`tree -L 2 src`仍给出只读原因，
  对`tree -o src/app.py`返回None（弹出审批）。
- 修改前这9个新增断言都失败，修改后通过。

## 14. 源码与测试映射

| 内容 | 源码 | 测试 |
|---|---|---|
| 会写文件的选项不免询问 | `src/harnessix/product_config/command_rules.py` | `tests/product_config/test_command_rules.py` |
| 终端界面的审批判定 | `src/harnessix/product_ui/approval_rules.py`（未改） | `tests/product_ui/test_approval_rules.py` |
