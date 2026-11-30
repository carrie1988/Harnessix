"""公开工具`run_tests`的输入合同。

`run_tests`是旧Process审批链的前端之一：模型只给出宿主预先登记的Profile名称，完整命令行由宿主决定。
现行产品不再登记这个工具，本合同只用于校验Session历史里已有的`run_tests`审批记录
（见`harnessix.thread.approvals.validate_process_plan`）。
"""

from __future__ import annotations

from pydantic import Field

from harnessix.processes.contracts import ProcessContract


# 模型可见的全部输入：一个Profile名称。名称格式与宿主登记Profile时的约束相同。
class RunTestsInput(ProcessContract):
    # 宿主登记的测试Profile名称：1～64 个字符，首字符是字母或数字，其余可以是字母、数字、
    # `_`、`.`、`-`。
    profile: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
