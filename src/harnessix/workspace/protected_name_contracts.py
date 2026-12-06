"""模型与沙箱命令不能读或不能写的工作区路径名称：各通道共用的一份定义（ADR 0206）。

只定义名称、后缀与一个判定函数，不访问文件系统，也不依赖其他模块，所以是词汇模块（ADR 0199）：
补丁合同（`delivery.contracts`）这样的词汇模块也可以导入它。名称都是`casefold`之后的形式，
调用方先对路径段做`casefold`再比较，所以`.GIT`、`ID_RSA`同样命中。

各通道按自己的职责组合这些名称（本模块只集中定义，不改变任何通道的判定）：

- 读取工具：`READ_DENIED_NAMES`、`.env.*`与密钥证书后缀（`tools.workspace.WorkspaceReadPolicy`）；
  补丁的写目标沿用读取的名称，但放开后缀（`PatchTargetPolicy`，ADR 0172）。
- 补丁规划与给模型的拒绝说明：`PATCH_DENIED_NAMES`与任何以`PATCH_DENIED_NAME_PREFIX`开头的段
  （`delivery.patch_path_denial`）。
- 补丁合同：`PATCH_CONTRACT_PROTECTED_NAMES`与同一前缀（`delivery.contracts`）；
  已保存的计划按它校验，取值不能变。
- 原生沙箱：拒读`SANDBOX_DENIED_WORKSPACE_PATHS`，其中`SANDBOX_READ_ONLY_VISIBLE_WORKSPACE_PATHS`
  只读可见（ADR 0205），并遮盖环境变量文件（`is_env_file_name`）；两组路径进入沙箱策略摘要。
- Skill来源：`SKILL_SENSITIVE_NAMES`、`.env.*`与密钥证书后缀（`skills.runtime`）。
"""

from __future__ import annotations

# 本程序在工作区里的状态目录名。
AGENT_STATE_DIRECTORY_NAME = ".harnessix"
# 版本库与Agent自身的状态目录：读取与补丁都拒绝。
REPOSITORY_AND_AGENT_STATE_NAMES = frozenset({".git", AGENT_STATE_DIRECTORY_NAME, ".codex"})
# 凭据目录与私钥文件名：读取、补丁与Skill都拒绝。
CREDENTIAL_NAMES = frozenset(
    {".ssh", ".aws", ".gnupg", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}
)
# 只拒绝写、允许读的仓库配置：Agent规则目录，以及Git的属性、子模块与LFS配置。
WRITE_PROTECTED_REPOSITORY_NAMES = frozenset(
    {".agents", ".gitattributes", ".gitmodules", ".lfsconfig"}
)
# 环境变量文件名。
ENV_FILE_NAME = ".env"
# 环境变量文件变体的前缀（如`.env.local`）；读取、沙箱与Skill按它拒绝，`.envrc`不在内。
ENV_FILE_VARIANT_PREFIX = ".env."
# 补丁拒绝任何以它开头的路径段，范围比读取宽：`.envrc`、`.environment`也不能写。
PATCH_DENIED_NAME_PREFIX = ENV_FILE_NAME
# 私钥与证书容器的后缀：读取与Skill拒绝；补丁可以写，但不显示内容（ADR 0172）。
KEY_AND_CERTIFICATE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")

# 读取工具拒绝的精确名称；它的排序结果参与工作区`scope`摘要与读取工具的版本。
READ_DENIED_NAMES = REPOSITORY_AND_AGENT_STATE_NAMES | CREDENTIAL_NAMES | {ENV_FILE_NAME}
# 补丁合同（计划的最后一道检查）拒绝的精确名称。
PATCH_CONTRACT_PROTECTED_NAMES = REPOSITORY_AND_AGENT_STATE_NAMES | WRITE_PROTECTED_REPOSITORY_NAMES
# 补丁规划拒绝的精确名称：合同的名称加上读取工具的全部名称。
PATCH_DENIED_NAMES = PATCH_CONTRACT_PROTECTED_NAMES | READ_DENIED_NAMES
# Skill来源拒绝的精确名称：凭据、`.git`与`.env`；不含`.harnessix`、`.codex`（现行范围，ADR 0206）。
SKILL_SENSITIVE_NAMES = CREDENTIAL_NAMES | {".git", ENV_FILE_NAME}

# 原生沙箱在工作区里拒读的目录（相对工作区根，读写都拒绝）：本程序的状态目录，与读取工具一致。
# `.git`要留给命令读写，不在内；`.env`、`.env.*`文件由沙箱策略字段`deny_workspace_env_files`
# 单独遮盖（可被`allow_workspace_env_files`放行）。
SANDBOX_DENIED_WORKSPACE_PATHS = (AGENT_STATE_DIRECTORY_NAME,)
# 沙箱拒读目录之内仍然只读可见的目录（ADR 0205）：仓库Skill目录`.harnessix/skills`。
# 仓库Skill通常提交进Git并自带脚本；整个`.harnessix`都读不到时，沙箱内的Git把这些文件显示为
# 已删除，脚本也只能改到沙箱外运行。Skill正文本来就能经`skill.load`读到，所以放开为只读可见；
# 写入仍被拒绝，其中的`.env`、`.env.*`照常遮盖。
SANDBOX_READ_ONLY_VISIBLE_WORKSPACE_PATHS = (f"{AGENT_STATE_DIRECTORY_NAME}/skills",)


def is_env_file_name(name: str) -> bool:
    """判断一个文件名是否是环境变量文件，判定与读取工具相同。

    原生沙箱用它决定隐藏工作区里的哪些文件；`.env`虚拟环境目录不受影响，调用方另行确认对象是
    普通文件。

    Args:
        name: 单个路径段（文件名），不含目录部分，大小写任意。

    Returns:
        `casefold`后等于`.env`或以`.env.`开头时为真（例如`.ENV`、`.env.local`），否则为假
        （例如`.envrc`、`env`）。
    """
    folded = name.casefold()
    return folded == ENV_FILE_NAME or folded.startswith(ENV_FILE_VARIANT_PREFIX)
