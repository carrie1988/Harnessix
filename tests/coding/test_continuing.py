"""识别没有做完就结束的回复。"""

import pytest

from harnessix.coding.continuing import announces_next_step, is_call_as_text

# 真实案例：整条回复是一条消息，文字后面跟着工具调用。
_MESSAGE_WITH_CALL = (
    '{"id":"105f","type":"message","role":"assistant","content":[{"text":"Let me look.",'
    '"type":"text"},{"input":{"cmd":"ls"},"id":"toolu_01","name":"exec","type":"tool_use"}]}'
)


@pytest.mark.parametrize(
    "text",
    [
        '<tool_call>\n{"name": "exec", "arguments": {"cmd": "ls"}}\n</tool_call>',
        'Running it now.\n<tool_call>\n{"name": "exec", "arguments": {"cmd"',
        '<invoke name="exec"><parameter name="cmd">ls</parameter></invoke>',
        "<function=execute>\n<parameter=command>ls</parameter>\n</function>",
        'Running.\n<|tool_call_begin|>{"name":"exec","arguments":{"cmd":"make"}}',
        '[TOOL_CALLS] [{"name": "exec", "arguments": {"cmd": "ls"}}]',
        # 真实案例：用工具的名称作标签。
        "<bash>\ngit log --oneline -3 && ls src | head -50\n</parameter>\n</bash>",
        "<read_file>\n<file_path>/repo/a.py</file_path>\n</read_file>",
        '{"name":"grep","arguments":{"query":"x"}}',
        '```json\n{"name":"grep","parameters":{"query":"x"}}\n```',
        '{"type":"function","function":{"name":"grep","arguments":"{}"}}',
        _MESSAGE_WITH_CALL,
        # 没有写完，或格式有误。
        '{"c":100,"l":{"detail":"mid_session","turn_requests":1},"trs":36,"was":true',
        '[{"path":"a.py","edits":[{"old":"x"',
        '```json\n{"name":"edit_file","arguments":{"file_path":"a',
        '{"name":"exec","arguments":{"cmd":"ls"},}',
        "{'name': 'exec', 'arguments': {'cmd': 'ls'}}",
    ],
)
def test_calls_written_as_text(text) -> None:
    assert is_call_as_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "Fixed `parse()`; tests pass.",
        "{not json} is how the template marks a slot",
        '["a", "list"]',
        '{"status": "ok", "count": 3}',
        "[x] parser fixed\n[x] tests pass",
        '{"retries": 3} is the shape the endpoint returns now.',
        '```json\n{"name":"grep","arguments":{}}\n```\nThis is the call the parser accepts.',
        "The template wraps calls in `<tool_call>` tags; the parser now strips them.",
        "Wrap the command like this:\n<bash>\nmake test\n</bash>",
        "<config>\n  <parameter>1</parameter>\n</config>",
        "```python\nprint(1)\n```\nThe script prints 1.",
        "[" * 100_000,
    ],
)
def test_answers_that_contain_data_or_markup(text) -> None:
    assert not is_call_as_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "Next step: enlarge the basis and rerun the search.",
        "**Next step:** run the tests",
        "I'll check the other call sites",
        "I’ll check the other call sites",
        "接下来运行相关测试文件确认。",
        "All good so far — let me run the tests",
        "The change is ready, running this now:",
    ],
)
@pytest.mark.parametrize("closing", [False, True])
def test_announced_steps(text, closing) -> None:
    assert announces_next_step(text, closing=closing)


@pytest.mark.parametrize(
    "text",
    [
        "All 11 failures are date-related. My next step is to confirm they fail on the original.",
        "The compiled classes need the helper from the jar — I just need both on the classpath. ",
        "The race is clear: both paths write without the lock. Let me look at more context.",
        "The patch is in.\n\nNext, I will rerun the reproduction.",
        "Reproduced the failure. I'm going to patch the parser.",
        "根因已确认。接下来我运行相关测试。",
    ],
)
def test_intentions_at_the_end_count_only_without_a_user(text) -> None:
    assert announces_next_step(text, closing=True)
    assert not announces_next_step(text, closing=False)


@pytest.mark.parametrize(
    "text",
    [
        "Fixed the parser to keep the root key; tests pass.",
        "已修复，相关测试通过。",
        "Fixed and verified. Let me know if you want the docs updated as well.",
        "Fixed and verified.\n\nNext steps for you: run the full suite in CI.",
        "The fix is in `parse()`. The next step in the pipeline is unchanged.",
        "The parser is fixed. No further changes were needed.",
        "已修复。下一步建议在CI中运行全量测试。",
        "接下来要我修改配置文件吗？",
        "Next, should I update the docs?",
        # 按用户要求给出的 JSON 只有一行，其中的说明文字不是打算。
        '{"summary": "我将空值改为抛出异常", "passed": true}',
        '检查通过。\n\n{"summary": "Now I return early"}',
        '```json\n["I will keep the old name"]\n```',
    ],
)
@pytest.mark.parametrize("closing", [False, True])
def test_answers_and_questions(text, closing) -> None:
    assert not announces_next_step(text, closing=closing)
