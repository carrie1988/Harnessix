"""产品路径：apply_patch_batch写受保护的路径（凭据目录、凭据文件名、.env）只拒绝这次调用。

规划时观察Workspace以这类路径失败，此前未转换为可修正的拒绝，整轮以runtime_error中断
（2026-11-17 NL2RepoBench冒烟：wsgidav新建sample_bogo_server.key）。现在与Delivery层的保护路径一样
报告delivery_path_denied，整批不写入，模型据说明改用其他做法，Turn继续。

自ADR 0172起密钥与证书文件（.key、.pem、.p12、.pfx）在所有平台都可以写（见
test_patch_key_certificate_files.py）；.git、.ssh、.aws、.gnupg、.env、.env.*与id_rsa等在两个平台上都不能写。
自ADR 0211起只有.env与.env.*算环境变量文件：.envrc、.environment与.envs/下的文件经审批照常写入。
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from harnessix.delivery.patch_path_denial import denied_patch_entries, protected_path_reason
from harnessix.delivery.planner import _protected
from harnessix.delivery.trusted_action import workspace_patch_binding
from harnessix.domain.errors import KernelError
from harnessix.thread.models import TurnStatus
from harnessix.tools.contracts import ReadToolError
from harnessix.trusted_actions.preparation_rejection import workspace_patch_planning_rejection
from tests.product_actions.test_patch_missing_parents import (
    create,
    product,
    run_patch,
    tree,
)
from tests.product_actions.test_product_patch_rollback import approve, result

# 示例密钥块按段拼接，避免仓库的Secret扫描把测试数据当成真实私钥。
PEM = "PRIVATE" + " KEY"
KEY = f"-----BEGIN {PEM}-----\nAAAA\n-----END {PEM}-----\n"


@pytest.mark.parametrize(
    ("files", "named"),
    [
        (
            [create(".ssh/config", "Host x\n")],
            'files[0]: its path contains the protected name ".ssh"',
        ),
        (
            [create("src/ok.py", "x = 1\n"), create(".env", "TOKEN=x\n")],
            'files[1]: its path contains the protected name ".env"',
        ),
        (
            [create(".env.local", "TOKEN=x\n")],
            "files[0]: its path contains an environment file name (.env.*)",
        ),
        ([create("id_rsa", KEY)], 'files[0]: its path contains the protected name "id_rsa"'),
        (
            [create("home/.aws/credentials", "[default]\n")],
            'files[0]: its path contains the protected name ".aws"',
        ),
        (
            [create("certs/ok.pem", KEY), create(".gnupg/pubring.kbx", "k\n")],
            'files[1]: its path contains the protected name ".gnupg"',
        ),
        (
            # NL2RepoBench 2026-11-17 autojump：一批6个文件里只有.gitattributes不能写，此前的说明
            # 不指出是哪一项，模型把同一批连发了5次。
            [
                *(create(f"src/m{index}.py", "x = 1\n") for index in range(3)),
                create(".gitattributes", "* text=auto\n"),
                create("README.md", "# x\n"),
                create("docs/.gitmodules", "\n"),
            ],
            'files[3]: its path contains the protected name ".gitattributes", which a patch '
            'cannot write; files[5]: its path contains the protected name ".gitmodules"',
        ),
    ],
    ids=["ssh-dir", "mixed-env", "env-variant", "id-rsa", "aws-dir", "mixed-gnupg", "git-control"],
)
async def test_a_protected_path_rejects_only_this_call(tmp_path, files, named):
    async with product(tmp_path) as (root, runtime, provider, _):
        before = tree(root)
        _, turn = await run_patch(runtime, provider, root, files)

    # Turn照常结束（模型收到拒绝后回复），没有未知效果与中断。
    assert turn.status is TurnStatus.COMPLETED, turn.error
    failed = result(turn)
    assert failed.outcome == "failed" and failed.error is not None
    assert failed.error.code == "delivery_path_denied"
    # 说明点名出错的文件项与固定规则里的名称，模型只需去掉这一项。
    assert named in failed.error.message
    assert "Correct or remove the listed entries and resend the others" in failed.error.message
    # 密钥与证书文件已经可以写，说明不把它们列为受保护（ADR 0172）。
    assert ".key" not in failed.error.message and ".pem" not in failed.error.message
    assert "Nothing was written" in failed.error.message
    # 整批原子：同批的其他文件（包括可写的证书文件）也没有写入。
    assert tree(root) == before


async def test_names_that_only_start_with_env_are_written_after_approval(tmp_path):
    """ADR 0211：.envrc、.environment与.envs/下的文件不是环境变量文件，经审批照常写入。"""
    files = [
        create(".envrc", "export APP_MODE=dev\n"),
        create(".environment", "dev\n"),
        create(".envs/.local/.django", "DEBUG=1\n"),
    ]
    async with product(tmp_path) as (root, runtime, provider, _):
        thread, waiting = await run_patch(runtime, provider, root, files)
        assert waiting.status is TurnStatus.WAITING_APPROVAL, result(waiting).error
        completed = await approve(runtime, thread.thread_id, waiting)
        assert result(completed).outcome == "succeeded", result(completed).error
        written = tree(root)
    assert written[".envrc"] == b"export APP_MODE=dev\n"
    assert written[".environment"] == b"dev\n"
    assert written[".envs/.local/.django"] == b"DEBUG=1\n"


def test_only_the_built_in_patch_turns_a_protected_path_into_a_rejection():
    """转换只用于内置Patch：其他可信操作（命令、Git检查点、回滚）沿原错误处理，不报“Patch”措辞的拒绝；
    其他读取错误也不转换。"""
    call = SimpleNamespace(call_id=uuid4(), arguments={"files": [{"path": ".ssh/config"}]})
    patch = workspace_patch_binding()
    rejected = workspace_patch_planning_rejection(patch, call, ReadToolError("path_denied"))
    assert rejected is not None and rejected.error.code == "delivery_path_denied"
    assert rejected.error.message.startswith(
        'files[0]: its path contains the protected name ".ssh"'
    )
    other = patch.model_copy(update={"tool": "exec_command", "executor_id": "product.process"})
    assert workspace_patch_planning_rejection(other, call, ReadToolError("path_denied")) is None
    assert workspace_patch_planning_rejection(patch, call, ReadToolError("not_found")) is None


def test_a_denial_that_the_arguments_cannot_locate_keeps_the_general_explanation():
    """只看参数定位不到出错项时（例如路径穿过符号链接，或宿主另行配置的拒绝路径），沿用通用说明。"""
    call = SimpleNamespace(
        call_id=uuid4(), arguments={"files": [{"path": "src/a.py"}, {"path": "link/b.py"}]}
    )
    patch = workspace_patch_binding()
    for error, fragment in (
        (ReadToolError("path_denied"), ".git, .env, .ssh or id_rsa"),
        (KernelError("workspace_path_denied", "x"), "A path in files is not a workspace path"),
    ):
        rejected = workspace_patch_planning_rejection(patch, call, error)
        assert rejected is not None and fragment in rejected.error.message
        assert "files[" not in rejected.error.message
        assert "the other file entry was not applied either" in rejected.error.message


def test_path_syntax_denials_name_their_entries():
    call = SimpleNamespace(
        call_id=uuid4(),
        arguments={
            "files": [
                {"path": "src/a.py"},
                {"path": "/tmp/out.txt"},
                {"path": "../outside.py"},
                {"path": "src/ok.py"},
            ]
        },
    )
    rejected = workspace_patch_planning_rejection(
        workspace_patch_binding(), call, KernelError("workspace_path_denied", "x")
    )
    assert rejected is not None and rejected.error.code == "workspace_path_denied"
    message = rejected.error.message
    assert "files[1]: its path is not a workspace path" in message
    assert "files[2]: its path is not a workspace path" in message
    assert "files[0]" not in message and "files[3]" not in message
    # 说明不回显模型提交的路径。
    assert "/tmp/out.txt" not in message and "outside.py" not in message
    assert message.endswith("the other 3 file entries were not applied either.")


@pytest.mark.parametrize("platform", ["posix", "windows"])
def test_located_denials_agree_with_the_planning_rules(platform):
    """定位用的规则与规划的拒绝规则逐项一致：规划拒绝的路径都能点名，规划接受的路径不点名。"""
    paths = [
        "src/app.py",
        ".git/config",
        "a/.GIT/hooks/x",
        ".gitattributes",
        "docs/.gitmodules",
        ".lfsconfig",
        ".harnessix/state",
        ".codex/x",
        ".agents/x",
        ".env",
        ".ENV.production",
        ".envrc",
        "home/.ssh/config",
        ".aws/credentials",
        ".gnupg/x",
        "id_rsa",
        "keys/id_ed25519",
        "certs/server.pem",
        "GIT~1/config",
        "env/settings.py",
        "gitattributes",
    ]
    for path in paths:
        assert (protected_path_reason(path, platform) is not None) == _protected(path, platform)
    # 根目录、仅大小写不同的重复路径与规划（_normalized_files）一样被拒绝，并指向先出现的那一项。
    denied = denied_patch_entries(
        [{"path": "."}, {"path": "src/a.py"}, {"path": "src/a.py"}, {"path": "SRC/A.py"}], platform
    )
    assert denied[0] == "files[0]: its path is the workspace root, not a file"
    assert denied[1] == "files[2]: its path names the same file as files[1]"
    assert (len(denied) == 3) == (platform == "windows")
    env_denial = "its path contains an environment file name (.env.*), which a patch cannot write"
    assert denied_patch_entries([{"path": f".env.{i}"} for i in range(9)], platform) == tuple(
        f"files[{i}]: {env_denial}" for i in range(4)
    )
    for malformed in (None, "files", [None, 3, {"path": 7}, {}]):
        assert denied_patch_entries(malformed, platform) == ()
