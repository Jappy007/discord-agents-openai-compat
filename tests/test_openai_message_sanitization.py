"""Regression tests for malformed conversation histories rejected by gateways."""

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
