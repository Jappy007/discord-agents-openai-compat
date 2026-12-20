"""Regression tests for malformed conversation histories rejected by gateways."""

import json
from types import SimpleNamespace

from core.llm_providers import openai_compatible as provider


def test_missing_tool_result_is_synthesized():
    messages = provider.internal_messages_to_openai(
        "sys",
        [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "call_1", "name": "bash", "input": {}}]},
            # A hallucinated/unknown tool never produced a tool_result block.
            {"role": "user", "content": [{"type": "text", "text": "<context_update>x</context_update>"}]},
        ],
    )

    roles = [m["role"] for m in messages]
    assert roles == ["system", "user", "assistant", "tool", "user"]
    assert messages[3]["tool_call_id"] == "call_1"
    assert messages[-1]["role"] == "user"


def test_orphan_tool_result_is_dropped():
    messages = provider.internal_messages_to_openai(
        None,
        [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "gone", "content": "x"}]},
            {"role": "user", "content": [{"type": "text", "text": "next"}]},
        ],
    )

    assert all(m["role"] != "tool" for m in messages)
    assert [m["role"] for m in messages] == ["user", "user"]


def test_empty_turns_are_dropped_and_final_assistant_gets_user_tail():
    messages = provider.internal_messages_to_openai(
        "sys",
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "text", "text": "   "}]},
            {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
            {"role": "user", "content": "   "},
        ],
    )

    assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
    assert messages[-1]["content"] == "(continue)"


def test_missing_tool_ids_are_generated_and_paired():
    messages = provider.internal_messages_to_openai(
        None,
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "tool_use", "name": "bash", "input": {"command": "ls"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "", "content": "ok"}]},
        ],
    )

    tool_call = messages[1]["tool_calls"][0]
    assert tool_call["id"].startswith("call_")
    assert messages[2]["role"] == "tool"
    assert messages[2]["tool_call_id"] == tool_call["id"]


def test_response_tool_call_without_id_gets_one():
    tc = SimpleNamespace(
        id="",
        function=SimpleNamespace(name="bash", arguments='{"command": "ls"}'),
    )
    block = provider._block_from_tool_call(tc)

    assert block.id.startswith("call_")


def test_summarize_api_error_reads_nested_gateway_error():
    class Error(Exception):
        status_code = 400
        body = {
            "error": {
                "message": "The model rejected the request parameters.",
                "type": "invalid_request_error",
                "param": "",
                "code": "prefill_validation",
            },
            "id": 45112,
            "org_id": "",
            "role": 1,
        }

    assert provider.summarize_api_error(Error()) == "HTTP 400, prefill_validation"


def test_duplicate_tool_call_ids_are_rewritten_and_paired():
    messages = provider.internal_messages_to_openai(
        None,
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "dup", "name": "a", "input": {}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "dup", "content": "one"},
            ]},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "dup", "name": "b", "input": {}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "dup", "content": "two"},
            ]},
        ],
    )

    call_ids = [m["tool_calls"][0]["id"] for m in messages if m["role"] == "assistant"]
    tool_msgs = [m for m in messages if m["role"] == "tool"]
    assert call_ids[0] == "dup"
    assert call_ids[1] != "dup"
    assert [m["tool_call_id"] for m in tool_msgs] == call_ids
    assert [m["content"] for m in tool_msgs] == ["one", "two"]


def test_duplicate_ids_in_one_assistant_turn_get_distinct_results():
    messages = provider._sanitize_openai_messages([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "dup", "type": "function", "function": {"name": "a", "arguments": "{}"}},
            {"id": "dup", "type": "function", "function": {"name": "b", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "dup", "content": "first"},
        {"role": "tool", "tool_call_id": "dup", "content": "second"},
    ])

    ids = [tc["id"] for tc in messages[1]["tool_calls"]]
    assert ids[0] == "dup"
    assert ids[1] != "dup"
    assert [m["tool_call_id"] for m in messages[2:]] == ids
    assert [m["content"] for m in messages[2:]] == ["first", "second"]


def test_invalid_tool_arguments_and_name_are_repaired():
    messages = provider._sanitize_openai_messages([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "", "arguments": "not json"}},
            {"id": "c2", "type": "function",
             "function": {"name": "tool", "arguments": "[1, 2]"}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "tool", "tool_call_id": "c2", "content": "ok"},
    ])

    calls = messages[1]["tool_calls"]
    assert calls[0]["function"]["name"] == "unknown_tool"
    assert json.loads(calls[0]["function"]["arguments"]) == {}
    assert json.loads(calls[1]["function"]["arguments"]) == {}


def test_describe_request_reports_shape_without_content_or_base64():
    request = {
        "model": "m",
        "max_tokens": 1234,
        "tools": [{"type": "function"}],
        "messages": [
            {"role": "system", "content": "SUPER_SECRET_SYSTEM_PROMPT"},
            {"role": "user", "content": [
                {"type": "text", "text": "SECRET_USER_TEXT"},
                {"type": "image_url", "image_url": {
                    "url": "data:image/png;base64," + ("AAAA" * 100),
                }},
            ]},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "dup", "type": "function",
                 "function": {"name": "a", "arguments": "{}"}},
                {"id": "dup", "type": "function",
                 "function": {"name": "b", "arguments": "{}"}},
            ]},
        ],
    }

    summary = provider.describe_request(request)

    assert "model='m'" in summary
    assert "max_tokens=1234" in summary
    assert "messages=3" in summary
    assert "tools=1" in summary
    assert "images=1" in summary
    assert "image_formats={'image/png': 1}" in summary
    assert "duplicate_tool_call_ids=1" in summary
    assert "est_tokens~=" in summary
    assert "SUPER_SECRET_SYSTEM_PROMPT" not in summary
    assert "SECRET_USER_TEXT" not in summary
    assert "AAAA" not in summary


def test_describe_request_reports_image_formats_without_payload():
    summary = provider.describe_request({
        "model": "m",
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/webp;base64," + ("BBBB" * 100)}},
        ]}],
    })

    assert "image_formats={'image/webp': 1}" in summary
    assert "BBBB" not in summary
    assert "webp;base64" not in summary


def test_duplicate_tool_names_are_dropped_from_openai_request():
    tools = provider.internal_tools_to_openai([
        {"name": "add_reaction", "description": "first",
         "input_schema": {"type": "object", "properties": {}}},
        {"name": "add_reaction", "description": "duplicate",
         "input_schema": {"type": "object", "properties": {}}},
        {"name": "send_message", "description": "send",
         "input_schema": {"type": "object", "properties": {}}},
    ])

    assert [t["function"]["name"] for t in tools] == ["add_reaction", "send_message"]
    assert tools[0]["function"]["description"] == "first"


def test_describe_request_counts_duplicate_tool_names():
    summary = provider.describe_request({
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [
            {"type": "function", "function": {"name": "same"}},
            {"type": "function", "function": {"name": "same"}},
            {"type": "function", "function": {"name": "other"}},
        ],
    })

    assert "tools=3" in summary
    assert "duplicate_tool_names=1" in summary


def test_unknown_tool_call_gets_error_result():
    from core.reactive_engine import ReactiveEngine

    engine = object.__new__(ReactiveEngine)
    engine.mcp_manager = None
    response = SimpleNamespace(content=[
        SimpleNamespace(type="tool_use", id="call_x", name="not_a_real_tool", input={}),
    ])
    message = SimpleNamespace(
        channel=SimpleNamespace(id=123, parent_id=None),
        guild=None,
    )

    import asyncio
    tool_results, pending = asyncio.run(
        engine._execute_tool_blocks(response, message, conversation_state=None)
    )

    assert pending == []
    assert len(tool_results) == 1
    assert tool_results[0]["tool_use_id"] == "call_x"
    assert tool_results[0]["is_error"] is True
