"""Episode distillation must survive tool-heavy transcripts and bad model JSON."""
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from core.episode_manager import EpisodeManager, loose_json, message_text
from core.internal_constants import EPISODE_TRANSCRIPT_MAX_CHARS


def test_message_text_reads_tool_results_instead_of_repring_blocks():
    message = SimpleNamespace(content=[
        {"type": "text", "text": "hello"},
        {"type": "tool_result", "content": "browser snapshot text"},
        {"type": "tool_use", "name": "browser"},
    ])
    text = message_text(message)
    assert "hello" in text
    assert "[tool result] browser snapshot text" in text
    assert "[tool: browser]" in text
    assert "{'type'" not in text


def test_loose_json_handles_fences_padding_and_truncation():
    record = {"title": "A", "index_hook": "B"}
    assert loose_json(json.dumps(record)) == record
    assert loose_json(f"```json\n{json.dumps(record)}\n```") == record
    assert loose_json("padding " + json.dumps(record) + " trailing") == record
    assert loose_json('{"title": "cut off') is None


VALID = {
    "title": "A Long Night of Chess",
    "slug": "a-long-night-of-chess",
    "summary_markdown": "We played.",
    "participants": ["alice"],
    "standing_facts": [],
    "settled_questions": [],
    "used_jokes": [],
    "open_threads": ["rematch"],
    "artifacts": [],
    "index_hook": "Chess, then a rematch.",
}


class FakeLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts = []

    @property
    def beta(self):
        return self

    @property
    def messages(self):
        return self

    async def create(self, **kwargs):
        self.prompts.append(kwargs["messages"][0]["content"])
        text = self.responses.pop(0)
        block = SimpleNamespace(type="text", text=text)
        return SimpleNamespace(content=[block])


class FakeMemory:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.writes = {}

    async def get_server_for_channel(self, channel_id):
        return "1"

    def get_channel_context_path(self, server_id, channel_id):
        return "/memories/1/channels/2/state.md"

    def get_episodes_dir_path(self, server_id, channel_id):
        return "/memories/1/channels/2/episodes"

    def resolve_path(self, virtual):
        return self.tmp_path

    async def read(self, path):
        return "# Channel State\n\n## Standing Facts\n- old fact\n"

    async def write(self, path, body):
        self.writes[path] = body


def segment(huge=False):
    content = [{"type": "tool_result", "content": "x" * 30000}] if huge else "let's play"
    count = 8 if huge else 2   # enough capped lines to exceed the retry threshold
    return [SimpleNamespace(
        message_id=100 + i, guild_id="1", author_name="alice", is_bot=False,
        has_attachments=False, timestamp=datetime(2026, 12, 5, 20, 0, i), content=content,
    ) for i in range(count)]


@pytest.mark.asyncio
async def test_bad_first_json_retries_with_a_shorter_prompt(tmp_path):
    memory = FakeMemory(tmp_path)
    llm = FakeLLM(['{"title": "truncated', json.dumps(VALID)])
    manager = EpisodeManager(memory, memory, None, llm)
    data = await manager._distill_segment("2", segment(huge=True))
    assert data["title"] == VALID["title"]
    assert len(llm.prompts) == 2
    assert "Return ONLY a compact JSON object" in llm.prompts[1]
    assert len(llm.prompts[0]) < EPISODE_TRANSCRIPT_MAX_CHARS + 2000
    assert "{'type':" not in llm.prompts[0]


@pytest.mark.asyncio
async def test_persistently_bad_json_returns_a_placeholder(tmp_path):
    memory = FakeMemory(tmp_path)
    llm = FakeLLM(['not json', '{"slug": "oops'])
    manager = EpisodeManager(memory, memory, None, llm)
    data = await manager._distill_segment("2", segment())
    assert data["title"] == "Untitled Episode"
    assert data["index_hook"] == "No content available"
    assert len(llm.prompts) == 1   # short transcript fits, so no second attempt
