"""模型入口的Skill工具：模型只给名称，失败是普通工具结果，不中断Turn；在直接层执行（ADR 0210）。"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from pydantic import JsonValue

from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import CompositeDirectToolSource, ToolGateway
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ToolDescriptor
from harnessix.models.contracts import (
    ProviderEvent,
    ResponseCompleted,
    ResponseStarted,
    ToolCallCompleted,
)
from harnessix.models.scripted import ScriptedProvider
from harnessix.product_actions.skill_composition import (
    ProductSkills,
    open_product_skills,
    product_skill_sources,
    skill_context_fragments,
)
from harnessix.product_actions.skill_diagnostics import _REASONS, list_product_skills
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.skills import (
    SKILL_LOAD_TOOL,
    SKILL_RESOURCE_TOOL,
    SkillCatalogSnapshot,
    SkillContent,
    SkillLoadInput,
    SkillRegistry,
    SkillSource,
    SQLiteSkillStore,
)
from harnessix.skills.prompt import MAX_LISTED_SKILLS, MAX_LISTING_BYTES, render_skill_listing
from harnessix.skills.runtime import (
    MAX_DISCOVERY_DEPTH,
    MAX_FRONTMATTER_BYTES,
    MAX_FRONTMATTER_LINES,
    MAX_SKILL_DOCUMENT_BYTES,
)
from harnessix.thread.approvals import tool_fingerprint
from harnessix.thread.execution_scope import ToolExecutionScope
from harnessix.thread.models import ToolCallContent, ToolResultContent, TurnStatus
from harnessix.tools.argument_feedback import invalid_argument_message
from tests.agent.helpers import answer


def write_skill(root: Path, directory: str, *, name: str, body: str, description: str = "") -> Path:
    path = root / directory / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        f"---\nname: {name}\ndescription: {description or 'Use for ' + name}\n---\n{body}\n",
        encoding="utf-8",
    )
    return path


@dataclass
class Harness:
    """经真实`AgentRuntime`执行Skill调用：工具网关的直接层只有两项Skill工具。"""

    workspace: Path
    state: Path
    skills: ProductSkills

    def descriptor(self, tool: str) -> ToolDescriptor:
        return next(item for item in self.skills.tools.definitions() if item.name == tool)

    async def run_step(self, *calls: tuple[str, dict[str, JsonValue]]) -> list[ToolResultContent]:
        """让模型在一个步骤里发出`calls`，返回内核记录的结果（按调用顺序）。"""
        step: list[ProviderEvent] = [ResponseStarted(response_id="skill-response")]
        step += [
            ToolCallCompleted(call_id=f"call-{index}", tool=tool, arguments=arguments)
            for index, (tool, arguments) in enumerate(calls)
        ]
        step.append(ResponseCompleted(finish_reason="tool_calls"))
        provider = ScriptedProvider([step, answer("done")])
        store = SQLiteSessionStore(self.state / f"session-{uuid4()}.db")
        async with AgentRuntime(store, provider, ToolGateway(direct=self.skills.tools)) as runtime:
            thread = await runtime.create_thread(str(self.workspace))
            turn = await runtime.run_turn(thread.thread_id, "go", request_id="skill")
        assert turn.status is TurnStatus.COMPLETED, turn.error
        return [
            entry.content for entry in turn.items if isinstance(entry.content, ToolResultContent)
        ]

    async def run(self, tool: str, **arguments: JsonValue) -> ToolResultContent:
        (result,) = await self.run_step((tool, arguments))
        return result


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


def harness(tmp_path: Path, workspace: Path, *roots: tuple[str, Path]) -> Iterator[Harness]:
    sources = tuple(SkillSource(kind, kind, root) for kind, root in roots)  # type: ignore[arg-type]
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    with open_product_skills(sources) as skills:
        assert skills is not None
        yield Harness(workspace, state, skills)


def output_of(result: ToolResultContent) -> dict[str, object]:
    assert result.outcome == "succeeded", result
    assert isinstance(result.output, dict)
    return cast(dict[str, object], result.output)


def error_of(result: ToolResultContent) -> str:
    assert result.outcome == "failed", result
    assert result.error is not None
    return result.error.code


@pytest.mark.asyncio
async def test_model_loads_body_by_name_without_supplying_digests(
    tmp_path: Path, workspace: Path
) -> None:
    root = tmp_path / "skills"
    skill = write_skill(root, "review", name="review", body="BODY_MARKER_8c1f")
    (skill.parent / "checklist.md").write_text("CHECK_MARKER", encoding="utf-8")
    for item in harness(tmp_path, workspace, ("user", root)):
        properties = item.descriptor(SKILL_LOAD_TOOL).input_schema["properties"]
        assert isinstance(properties, dict) and set(properties) == {"name"}
        assert item.descriptor(SKILL_LOAD_TOOL).requires_approval is False

        loaded = output_of(await item.run(SKILL_LOAD_TOOL, name="review"))
        assert loaded["content"] == "BODY_MARKER_8c1f"
        assert loaded["resources"] == ["checklist.md"]

        resource = output_of(
            await item.run(SKILL_RESOURCE_TOOL, name="review", path="checklist.md")
        )
        assert resource["content"] == "CHECK_MARKER"


@pytest.mark.asyncio
async def test_bad_requests_are_tool_failures_the_model_can_recover_from(
    tmp_path: Path, workspace: Path
) -> None:
    root = tmp_path / "skills"
    write_skill(root, "review", name="review", body="body")
    for item in harness(tmp_path, workspace, ("user", root)):
        assert error_of(await item.run(SKILL_LOAD_TOOL, name="missing")) == "skill_not_found"
        assert (
            error_of(await item.run(SKILL_RESOURCE_TOOL, name="review", path="../../etc/passwd"))
            == "skill_resource_path_denied"
        )
        assert (
            error_of(await item.run(SKILL_RESOURCE_TOOL, name="review", path="absent.md"))
            == "skill_resource_not_found"
        )


@pytest.mark.asyncio
async def test_skill_failures_tell_the_model_what_went_wrong_and_what_to_do_next(
    tmp_path: Path, workspace: Path
) -> None:
    """模型看到的失败说明写明原因和下一步。

    0.10.0b64及以前这些失败都是同一句“Trusted Action未成功；详细事实请查询审计记录”，模型被问到
    失败原因时会把这句话原样写进给用户的回答。
    """
    user, project = tmp_path / "user", tmp_path / "project"
    write_skill(user, "review", name="review", body="body")
    notes = write_skill(user, "notes", name="notes", body="body")
    write_skill(project, "review", name="review", body="body")
    for item in harness(tmp_path, workspace, ("user", user), ("workspace", project)):
        missing = await item.run(SKILL_LOAD_TOOL, name="missing")
        conflict = await item.run(SKILL_LOAD_TOOL, name="review")
        denied = await item.run(SKILL_RESOURCE_TOOL, name="notes", path="../../etc/passwd")
        absent = await item.run(SKILL_RESOURCE_TOOL, name="notes", path="absent.md")
        notes.write_text("---\nname: notes\ndescription: x\n---\nEDITED\n", encoding="utf-8")
        changed = await item.run(SKILL_LOAD_TOOL, name="notes")

        expected = {
            "skill_not_found": (missing, "exactly as it appears in the installed skills list"),
            "skill_name_conflict": (conflict, "ask the user to choose and wait for the answer"),
            "skill_resource_path_denied": (denied, "resources list returned by skill.load"),
            "skill_resource_not_found": (absent, "resources list returned by skill.load"),
            "skill_content_changed": (changed, "After a restart, skill.load returns the new"),
        }
        for code, (result, phrase) in expected.items():
            assert error_of(result) == code
            assert result.error is not None
            message = result.error.message
            assert phrase in message, (code, message)
            assert message.isascii() and "Trusted Action" not in message
            # 说明留在对话历史里，重启后仍会被读到，不能无条件禁止再次调用。
            assert "not retry" not in message.lower(), (code, message)


@pytest.mark.asyncio
async def test_same_name_in_two_roots_requires_the_qualified_name(
    tmp_path: Path, workspace: Path
) -> None:
    user, project = tmp_path / "user", tmp_path / "project"
    write_skill(user, "review", name="review", body="USER_BODY")
    write_skill(project, "review", name="review", body="PROJECT_BODY")
    for item in harness(tmp_path, workspace, ("user", user), ("workspace", project)):
        assert error_of(await item.run(SKILL_LOAD_TOOL, name="review")) == "skill_name_conflict"
        loaded = output_of(await item.run(SKILL_LOAD_TOOL, name="workspace/review"))
        assert loaded["content"] == "PROJECT_BODY"

        listing = render_skill_listing(item.skills.catalog)
        assert listing is not None
        assert "- user/review:" in listing and "- workspace/review:" in listing


@pytest.mark.asyncio
async def test_skill_edited_after_discovery_is_refused(tmp_path: Path, workspace: Path) -> None:
    root = tmp_path / "skills"
    path = write_skill(root, "review", name="review", body="ORIGINAL")
    for item in harness(tmp_path, workspace, ("user", root)):
        path.write_text("---\nname: review\ndescription: x\n---\nTAMPERED\n", encoding="utf-8")
        result = await item.run(SKILL_LOAD_TOOL, name="review")
        assert error_of(result) == "skill_content_changed"
        assert "TAMPERED" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_skill_calls_run_in_the_direct_tier_without_action_records(
    tmp_path: Path, workspace: Path
) -> None:
    """Skill调用不建计划、不写Action审计（ADR 0210）：结果不带Action标识与Trusted Action证据。"""
    root = tmp_path / "skills"
    write_skill(root, "review", name="review", body="body")
    for item in harness(tmp_path, workspace, ("user", root)):
        for result in await item.run_step(
            (SKILL_LOAD_TOOL, {"name": "review"}), (SKILL_LOAD_TOOL, {"name": "missing"})
        ):
            assert result.action_id is None
            assert result.trusted_action is None
        assert not (item.state / "plans.db").exists() and not (item.state / "audit.db").exists()


@pytest.mark.asyncio
async def test_argument_errors_read_like_trusted_action_planning_rejections(
    tmp_path: Path, workspace: Path
) -> None:
    """参数错误与挪层之前的受管层规划拒绝逐字相同：同一错误码与同一说明（ADR 0210）。"""
    root = tmp_path / "skills"
    write_skill(root, "review", name="review", body="body")
    for item in harness(tmp_path, workspace, ("user", root)):
        extra = await item.run(SKILL_LOAD_TOOL, name="review", extra=1)
        secret = await item.run(SKILL_LOAD_TOOL, name="review", api_key="abc")

        assert extra.outcome == "failed" and extra.error is not None
        assert extra.error.code == "tool_invalid_arguments"
        assert extra.error.message == invalid_argument_message(
            item.descriptor(SKILL_LOAD_TOOL).input_schema,
            {"name": "review", "extra": 1},
            trusted_action=True,
            validation_errors=(
                {
                    "type": "extra_forbidden",
                    "loc": ("extra",),
                    "msg": "Extra inputs are not permitted",
                },
            ),
        )
        assert extra.error.message.startswith(
            "Action arguments do not match the trusted tool contract."
        )
        assert secret.error is not None
        assert (secret.outcome, secret.error.code, secret.error.message) == (
            "failed",
            "raw_secret_rejected",
            "Action参数包含疑似明文凭据字段",
        )


@pytest.mark.asyncio
async def test_unexpected_read_failures_use_the_public_code_table(
    tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读取中的意外异常与未登记的错误码按Skill来源族的公开码表收敛，不公开内部说明。

    说明是Skill自己的通用说明（ADR 0210第2版）；0.10.0b65及以前是受管层那句“Trusted Action未成功；
    详细事实请查询审计记录”，而Skill读取不写审计记录。
    """
    root = tmp_path / "skills"
    write_skill(root, "boom", name="boom", body="body")
    write_skill(root, "odd", name="odd", body="body")
    original = SkillRegistry.load

    def failing(self: SkillRegistry, request: SkillLoadInput) -> SkillContent:
        if request.name == "boom":
            raise RuntimeError("disk detail")
        if request.name == "odd":
            raise KernelError("skill_internal_detail", "internal detail")
        return original(self, request)

    monkeypatch.setattr(SkillRegistry, "load", failing)
    for item in harness(tmp_path, workspace, ("user", root)):
        boom = await item.run(SKILL_LOAD_TOOL, name="boom")
        odd = await item.run(SKILL_LOAD_TOOL, name="odd")

        assert error_of(boom) == "executor_error"
        assert error_of(odd) == "action_failed"
        for result in (boom, odd):
            assert result.error is not None
            assert result.error.message.startswith("The skill could not be read")
            assert "Continue without it" in result.error.message
            assert "Trusted Action" not in result.error.message
            assert "detail" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_skill_tools_check_the_execution_scope(tmp_path: Path, workspace: Path) -> None:
    """执行范围不是这次调用时拒绝，在读取之前失败。"""
    root = tmp_path / "skills"
    write_skill(root, "review", name="review", body="body")
    for item in harness(tmp_path, workspace, ("user", root)):
        descriptor = item.descriptor(SKILL_LOAD_TOOL)
        call = ToolCallContent(
            call_id=uuid4(),
            provider_call_id="provider-call",
            tool=SKILL_LOAD_TOOL,
            tool_version=descriptor.version,
            effect_class=descriptor.effect_class,
            arguments={"name": "review"},
            requires_approval=False,
            tool_fingerprint=tool_fingerprint(descriptor),
        )
        scope = ToolExecutionScope(
            thread_id=uuid4(),
            turn_id=uuid4(),
            call_id=uuid4(),
            workspace=str(workspace),
            request_fingerprint="0" * 64,
        )
        with pytest.raises(KernelError) as mismatch:
            await item.skills.tools.execute_scoped(call, scope, CancelToken())
        assert mismatch.value.code == "tool_scope_mismatch"


@pytest.mark.asyncio
async def test_agent_runtime_runs_skill_calls_of_one_step_as_parallel_reads(
    tmp_path: Path, workspace: Path
) -> None:
    """同一步骤的多个Skill调用作为只读调用并行执行，结果按模型给出的顺序记录。"""
    root = tmp_path / "skills"
    write_skill(root, "review", name="review", body="RUNTIME_BODY_A")
    write_skill(root, "style", name="style", body="RUNTIME_BODY_B")
    for item in harness(tmp_path, workspace, ("user", root)):
        results = await item.run_step(
            (SKILL_LOAD_TOOL, {"name": "review"}), (SKILL_LOAD_TOOL, {"name": "style"})
        )
        assert [output_of(result)["content"] for result in results] == [
            "RUNTIME_BODY_A",
            "RUNTIME_BODY_B",
        ]


@pytest.mark.asyncio
async def test_skill_tools_share_the_direct_tier_with_other_read_tools(
    tmp_path: Path, workspace: Path
) -> None:
    """Skill工具与宿主的其他只读工具合成一个直接层来源，按工具名分派。"""
    root = tmp_path / "skills"
    write_skill(root, "review", name="review", body="COMPOSITE_BODY")
    for item in harness(tmp_path, workspace, ("user", root)):
        with pytest.raises(KernelError) as duplicate:
            CompositeDirectToolSource(item.skills.tools, item.skills.tools)
        assert duplicate.value.code == "duplicate_tool"

        composite = CompositeDirectToolSource(item.skills.tools)
        assert [tool.name for tool in composite.definitions()] == [
            SKILL_LOAD_TOOL,
            SKILL_RESOURCE_TOOL,
        ]
        provider = ScriptedProvider(
            [
                [
                    ResponseStarted(response_id="composite"),
                    ToolCallCompleted(
                        call_id="call-a", tool=SKILL_LOAD_TOOL, arguments={"name": "review"}
                    ),
                    ResponseCompleted(finish_reason="tool_calls"),
                ],
                answer("done"),
            ]
        )
        store = SQLiteSessionStore(tmp_path / "composite.db")
        async with AgentRuntime(store, provider, ToolGateway(direct=composite)) as runtime:
            thread = await runtime.create_thread(str(workspace))
            turn = await runtime.run_turn(thread.thread_id, "go", request_id="composite")
        (result,) = (
            entry.content for entry in turn.items if isinstance(entry.content, ToolResultContent)
        )
        assert output_of(result)["content"] == "COMPOSITE_BODY"


def catalog_for(tmp_path: Path, root: Path) -> SkillCatalogSnapshot:
    with SQLiteSkillStore(tmp_path / "listing/skills.db") as store:
        return SkillRegistry(
            catalog_id="default", sources=(SkillSource("user", "user", root),), store=store
        ).discover()


def test_listing_carries_metadata_only(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "review", name="review", body="BODY_NOT_LISTED", description="Review code")
    listing = render_skill_listing(catalog_for(tmp_path, root))
    assert listing is not None
    assert "- review: Review code" in listing
    assert "BODY_NOT_LISTED" not in listing


def test_listing_without_same_names_carries_no_note_about_prefixes(tmp_path: Path) -> None:
    """没有同名Skill时清单只有导言和条目，与加入同名说明之前逐字相同。"""
    root = tmp_path / "skills"
    write_skill(root, "review", name="review", body="body", description="Review code")
    listing = render_skill_listing(catalog_for(tmp_path, root))
    assert listing is not None
    assert listing.splitlines()[1:] == ["- review: Review code"]
    assert "priority order" not in listing


def test_listing_says_the_prefix_of_same_named_skills_is_not_a_priority(tmp_path: Path) -> None:
    """有同名Skill时，导言之后说明前缀只表示存放位置；用户没有指定时不能自己挑，要先问用户。

    2026-12-06 实测：用户要求按仓库里的Skill，模型以“user优先于project”为由采用了个人目录里的。
    只写“先问用户”时DeepSeek三次里两次没有问，所以说明写明不能自己挑、要等回答，每个同名条目
    末尾也写出同名的另一个（用户决定，2026-12-07）。
    """
    user, project = tmp_path / "user", tmp_path / "project"
    write_skill(user, "review", name="review", body="body", description="Mine")
    write_skill(project, "review", name="review", body="body", description="Team")
    sources = (SkillSource("user", "user", user), SkillSource("workspace", "workspace", project))
    with SQLiteSkillStore(tmp_path / "listing/skills.db") as store:
        catalog = SkillRegistry(catalog_id="default", sources=sources, store=store).discover()

    listing = render_skill_listing(catalog)

    assert listing is not None
    note, *entries = listing.splitlines()[1:]
    assert "only says where a skill is stored" in note
    assert "not a priority order" in note
    assert "If the user's request says which one to use, load that one" in note
    assert "do not pick one yourself and do not load either" in note
    assert "ask the user which one to use" in note and "wait for the answer" in note
    assert entries == [
        "- user/review: Mine [same name as workspace/review:"
        " ask the user which one to use unless they said]",
        "- workspace/review: Team [same name as user/review:"
        " ask the user which one to use unless they said]",
    ]


def test_listing_is_bounded_and_reports_what_it_omits(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    for index in range(MAX_LISTED_SKILLS + 5):
        write_skill(
            root,
            f"s{index:03}",
            name=f"s{index:03}",
            body="body",
            description="d" * 1000,
        )
    listing = render_skill_listing(catalog_for(tmp_path, root))
    assert listing is not None
    assert len(listing.encode()) <= MAX_LISTING_BYTES + 64
    assert "more installed skills are not listed" in listing


def test_cli_lists_skills_and_explains_rejected_files(tmp_path: Path, workspace: Path) -> None:
    home = tmp_path / "home"
    root = home / ".harnessix/skills"
    write_skill(root, "review", name="review", body="body", description="Review code")
    broken = root / "broken/SKILL.md"
    broken.parent.mkdir()
    broken.write_text("no frontmatter here", encoding="utf-8")

    lines = list_product_skills(workspace, home=home)

    assert any(line.startswith("review  [user]  Review code") for line in lines)
    assert (
        "未采用：user/broken/SKILL.md：文件第一行必须是 ---，接着写 name 和 description，"
        "再用单独一行 --- 结束（skill_frontmatter_missing）"
    ) in lines


def test_cli_tells_how_to_fix_a_misnamed_or_wrongly_encoded_file(
    tmp_path: Path, workspace: Path
) -> None:
    """清单对每个没有被采用的文件写明原因与改法；BOM开头的文件照常采用。"""
    home = tmp_path / "home"
    root = home / ".harnessix/skills"
    with_bom = write_skill(root, "bom", name="bom", body="body", description="Has a BOM")
    with_bom.write_bytes(b"\xef\xbb\xbf" + with_bom.read_bytes())
    lower = write_skill(root, "lower", name="lower", body="body")
    lower.rename(lower.with_name("skill.md"))
    utf16 = write_skill(root, "utf16", name="utf16", body="body")
    utf16.write_bytes(utf16.read_text(encoding="utf-8").encode("utf-16"))

    lines = list_product_skills(workspace, home=home)

    assert "bom  [user]  Has a BOM" in lines
    assert (
        "未采用：user/lower/skill.md：文件名必须是大写的 SKILL.md，请把这个文件改名"
        "（skill_manifest_name_case）"
    ) in lines
    assert (
        "未采用：user/utf16/SKILL.md：文件不是 UTF-8 编码，请另存为 UTF-8（skill_invalid_utf8）"
    ) in lines


def test_cli_reports_credential_files_as_skipped_not_as_rejected_skills(
    tmp_path: Path, workspace: Path
) -> None:
    """Skill目录里的`.env`、密钥与`.git`目录只是不提供给Agent，同目录的Skill照常可用。"""
    home = tmp_path / "home"
    root = home / ".harnessix/skills"
    skill = write_skill(root, "review", name="review", body="body", description="Review code")
    (skill.parent / ".env").write_text("TOKEN=x\n", encoding="utf-8")
    (skill.parent / "secret.pem").write_text("KEY\n", encoding="utf-8")
    (skill.parent / ".git").mkdir()

    lines = list_product_skills(workspace, home=home)

    assert "review  [user]  Review code" in lines
    for name in (".env", "secret.pem", ".git"):
        assert (
            f"已跳过：user/review/{name}：凭据类文件或目录，不提供给 Agent"
            "（skill_sensitive_path_denied）"
        ) in lines
    assert not any(line.startswith("未采用") for line in lines)


def test_cli_says_a_skill_added_through_a_symlink_is_not_adopted(
    tmp_path: Path, workspace: Path
) -> None:
    """把别处的Skill目录用符号链接放进来（常见于用dotfiles管理）不会被采用，清单写明原因与改法。"""
    home = tmp_path / "home"
    root = home / ".harnessix/skills"
    write_skill(root, "review", name="review", body="body", description="Review code")
    elsewhere = tmp_path / "dotfiles"
    write_skill(elsewhere, "shared", name="shared", body="body")
    (root / "shared").symlink_to(elsewhere / "shared", target_is_directory=True)

    lines = list_product_skills(workspace, home=home)

    assert "review  [user]  Review code" in lines
    assert not any(line.startswith("shared") for line in lines)
    assert (
        "未采用：user/shared：是符号链接或特殊文件；Skill 目录里只接受普通文件和目录，"
        "请把内容复制进来（skill_path_denied）"
    ) in lines


def test_cli_lists_a_symlinked_skill_directory_with_the_reason(
    tmp_path: Path, workspace: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Skill目录是符号链接时不采用：清单写明是哪个目录、为什么，不再只留一行英文日志。"""
    home = tmp_path / "home"
    write_skill(home / ".harnessix/skills", "review", name="review", body="body")
    target = tmp_path / "elsewhere"
    write_skill(target, "shared", name="shared", body="body")
    (workspace / ".harnessix").mkdir()
    link = workspace / ".harnessix/skills"
    link.symlink_to(target, target_is_directory=True)

    lines = list_product_skills(workspace, home=home)

    assert any(line.startswith("review  [user]") for line in lines)
    assert not any(line.startswith("shared") for line in lines)
    assert lines[-1] == (
        f"未采用：workspace 的 Skill 目录 {link}：这个目录是符号链接、Junction，或不是目录；"
        "请改成普通目录（skill_source_invalid）"
    )
    assert caplog.records == []


def test_cli_reasons_quote_the_limits_the_runtime_enforces() -> None:
    """清单里写给用户的数值与运行时的上限一致。"""
    assert (MAX_SKILL_DOCUMENT_BYTES, MAX_FRONTMATTER_BYTES) == (256 * 1024, 16 * 1024)
    assert (MAX_FRONTMATTER_LINES, MAX_DISCOVERY_DEPTH) == (256, 6)
    assert "256 KiB" in _REASONS["skill_content_limit"]
    assert "16 KiB" in _REASONS["skill_frontmatter_limit"]
    assert "256 行" in _REASONS["skill_frontmatter_invalid"]
    assert "6 层" in _REASONS["skill_discovery_depth"]


def test_cli_without_roots_says_where_skills_go(tmp_path: Path, workspace: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    lines = list_product_skills(workspace, home=home)
    assert any(str(home / ".harnessix/skills") in line for line in lines)
    assert lines[-1] == "没有可用的 Skill。"
    assert not (home / ".harnessix").exists()


def test_no_root_means_no_sources_and_no_directory_is_created(
    tmp_path: Path, workspace: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    assert product_skill_sources(workspace, home=home) == ()
    assert not (home / ".harnessix").exists()
    assert not (workspace / ".harnessix").exists()


def test_existing_roots_become_sources_and_symlinked_root_is_ignored(
    tmp_path: Path, workspace: Path
) -> None:
    home = tmp_path / "home"
    (home / ".harnessix/skills").mkdir(parents=True)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (workspace / ".harnessix").mkdir()
    (workspace / ".harnessix/skills").symlink_to(target, target_is_directory=True)

    sources = product_skill_sources(workspace, home=home)
    assert [item.source_id for item in sources] == ["user"]


def test_empty_root_adds_no_tools_and_no_context(tmp_path: Path, workspace: Path) -> None:
    empty = tmp_path / "skills"
    empty.mkdir()
    with open_product_skills((SkillSource("user", "user", empty),)) as skills:
        assert skills is None
        assert skill_context_fragments(skills) == ()


def test_listing_enters_context_below_runtime_instructions(tmp_path: Path, workspace: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "review", name="review", body="body", description="Review code")
    for item in harness(tmp_path, workspace, ("user", root)):
        fragments = skill_context_fragments(item.skills)
        assert len(fragments) == 1
        assert fragments[0].kind.value == "project_instruction"
        assert "- review: Review code" in fragments[0].content
