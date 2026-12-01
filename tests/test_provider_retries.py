"""Regression tests for transient model-endpoint failures (Cloudflare 502s)."""

from types import SimpleNamespace

import httpx2
import pytest
from openai import APIStatusError, AuthenticationError, InternalServerError

from core.llm_providers import openai_compatible as provider


URL = "https://100milionseek.top/v1/chat/completions"


def make_error(status, body=None, headers=None):
    response = httpx2.Response(
        status,
        headers=headers or {},
        request=httpx2.Request("POST", URL),
    )
    cls = {
        401: AuthenticationError,
        502: InternalServerError,
        503: APIStatusError,
    }.get(status, APIStatusError)
    return cls("model call failed", response=response, body=body or {})


def cloudflare_502():
    return make_error(502, {
        "error_name": "origin_bad_gateway",
        "ray_id": "a634617698c6b354",
        "retry_after": 60,
        "retryable": True,
    })


class FakeCompletions:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def create(self, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeClient:
    def __init__(self, outcomes):
        self.chat = SimpleNamespace(completions=FakeCompletions(outcomes))


def patch_sleep(monkeypatch):
    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    # Replace only the provider module's reference, not the global asyncio.
    monkeypatch.setattr(provider, "asyncio", SimpleNamespace(sleep=fake_sleep))
    return delays


async def test_502_honors_server_retry_after(monkeypatch):
    client = FakeClient([cloudflare_502(), cloudflare_502(), "ok"])
    delays = patch_sleep(monkeypatch)

    result = await provider._create_completion(
        client, provider.RetryPolicy(max_retries=2), {"model": "m"})

    assert result == "ok"
    assert client.chat.completions.calls == 3
    assert delays == [60.0, 60.0]


async def test_retries_exhausted_reraises_last_error(monkeypatch):
    client = FakeClient([cloudflare_502(), cloudflare_502(), cloudflare_502()])
    delays = patch_sleep(monkeypatch)

    with pytest.raises(InternalServerError):
        await provider._create_completion(
            client, provider.RetryPolicy(max_retries=2), {"model": "m"})

    assert client.chat.completions.calls == 3
    assert delays == [60.0, 60.0]


async def test_non_retryable_error_is_not_retried(monkeypatch):
    client = FakeClient([make_error(401, {"error_name": "invalid_api_key"})])
    delays = patch_sleep(monkeypatch)

    with pytest.raises(AuthenticationError):
        await provider._create_completion(
            client, provider.RetryPolicy(max_retries=2), {"model": "m"})

    assert client.chat.completions.calls == 1
    assert delays == []


async def test_backoff_without_retry_hint_uses_jittered_exponential(monkeypatch):
    client = FakeClient([make_error(503), make_error(503), "ok"])
    delays = patch_sleep(monkeypatch)
    monkeypatch.setattr(provider.random, "random", lambda: 0.5)  # 0.75 factor

    result = await provider._create_completion(
        client,
        provider.RetryPolicy(max_retries=2, base_delay=1.0, max_delay=60.0),
        {"model": "m"},
    )

    assert result == "ok"
    assert delays == [0.75, 1.5]


async def test_retry_after_is_capped_by_policy(monkeypatch):
    client = FakeClient([cloudflare_502(), "ok"])
    delays = patch_sleep(monkeypatch)

    await provider._create_completion(
        client, provider.RetryPolicy(max_retries=1, max_delay=10.0), {"model": "m"})

    assert delays == [10.0]


def test_retry_policy_from_env(monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_RETRIES", "4")
    monkeypatch.setenv("OPENAI_RETRY_BASE_DELAY_SECONDS", "2.5")
    monkeypatch.setenv("OPENAI_MAX_RETRY_DELAY_SECONDS", "90")

    assert provider.RetryPolicy.from_env() == provider.RetryPolicy(4, 2.5, 90.0)


def test_invalid_env_values_fall_back_to_defaults(monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_RETRIES", "oops")
    monkeypatch.setenv("OPENAI_RETRY_BASE_DELAY_SECONDS", "oops")

    policy = provider.RetryPolicy.from_env()
    assert policy.max_retries == provider.RetryPolicy.max_retries
    assert policy.base_delay == provider.RetryPolicy.base_delay


def test_summarize_error_is_short_and_keeps_ray_id():
    body = {
        "error_name": "origin_bad_gateway",
        "ray_id": "a634617698c6b354",
        "what_you_should_do": "x" * 2000,
    }
    summary = provider.summarize_api_error(make_error(502, body))

    assert summary == "HTTP 502, origin_bad_gateway, ray a634617698c6b354"
    assert "x" * 2000 not in summary


def test_client_disables_sdk_retries_and_reads_policy(monkeypatch):
    captured = {}

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(provider, "AsyncOpenAI", FakeAsyncOpenAI)
    monkeypatch.setenv("OPENAI_MAX_RETRIES", "5")

    client = provider.OpenAICompatibleClient("key", "https://example.test/v1")

    assert captured["max_retries"] == 0
    assert client.messages._policy.max_retries == 5


async def test_adapter_create_uses_retry_path(monkeypatch):
    completion = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(content="hello", tool_calls=None),
            finish_reason="stop")],
        usage=None,
        model="m",
    )
    fake = FakeClient([cloudflare_502(), completion])
    delays = patch_sleep(monkeypatch)

    monkeypatch.setattr(provider, "AsyncOpenAI", lambda **kwargs: fake)
    client = provider.OpenAICompatibleClient("key", URL)
    result = await client.messages.create(model="m", messages=[])

    assert result.content[0].text == "hello"
    assert delays == [60.0]
