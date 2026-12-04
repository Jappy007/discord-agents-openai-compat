"""Regression tests for transient model-endpoint failures (Cloudflare 5xx)."""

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
    if status == 401:
        cls = AuthenticationError
    elif 500 <= status < 600:
        cls = InternalServerError
    else:
        cls = APIStatusError
    return cls("model call failed", response=response, body=body or {})


def cloudflare_502():
    return make_error(502, {
        "error_name": "origin_bad_gateway",
        "ray_id": "a634617698c6b354",
        "retry_after": 60,
        "retryable": True,
    })


def cloudflare_524():
    return make_error(524, {
        "error_name": "origin_response_timeout",
        "ray_id": "a64c719e489c4a6b",
        "retry_after": 120,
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


async def test_502_retries_with_configured_cooldown(monkeypatch):
    client = FakeClient([cloudflare_502(), cloudflare_502(), "ok"])
    delays = patch_sleep(monkeypatch)

    result = await provider._create_completion(
        client, provider.RetryPolicy(max_retries=2, cooldown=30.0), {"model": "m"})

    assert result == "ok"
    assert client.chat.completions.calls == 3
    # The explicit 30s cooldown overrides Cloudflare's 60s retry_after.
    assert delays == [30.0, 30.0]


async def test_no_cooldown_override_uses_server_hint(monkeypatch):
    client = FakeClient([cloudflare_502(), "ok"])
    delays = patch_sleep(monkeypatch)

    await provider._create_completion(
        client, provider.RetryPolicy(max_retries=1), {"model": "m"})

    assert delays == [60.0]


async def test_524_origin_timeout_is_retried_with_120s_hint(monkeypatch):
    client = FakeClient([cloudflare_524(), "ok"])
    delays = patch_sleep(monkeypatch)

    result = await provider._create_completion(
        client, provider.RetryPolicy(max_retries=1), {"model": "m"})

    assert result == "ok"
    assert client.chat.completions.calls == 2
    assert delays == [120.0]


def test_all_cloudflare_origin_errors_are_retryable():
    for status in range(520, 528):
        assert provider.is_retryable_api_error(make_error(status)), status


def test_524_error_summary_includes_name_and_ray():
    summary = provider.summarize_api_error(cloudflare_524())
    assert summary == "HTTP 524, origin_response_timeout, ray a64c719e489c4a6b"


async def test_retries_exhausted_reraises_last_error(monkeypatch):
    client = FakeClient([cloudflare_502(), cloudflare_502(), cloudflare_502()])
    delays = patch_sleep(monkeypatch)

    with pytest.raises(InternalServerError):
        await provider._create_completion(
            client, provider.RetryPolicy(max_retries=2, cooldown=60.0), {"model": "m"})

    assert client.chat.completions.calls == 3
    assert delays == [60.0, 60.0]


async def test_non_retryable_error_is_not_retried(monkeypatch):
    client = FakeClient([make_error(401, {"error_name": "invalid_api_key"})])
    delays = patch_sleep(monkeypatch)

    with pytest.raises(AuthenticationError):
        await provider._create_completion(
            client, provider.RetryPolicy(max_retries=2, cooldown=60.0), {"model": "m"})

    assert client.chat.completions.calls == 1
    assert delays == []


async def test_fixed_cooldown_without_server_hint(monkeypatch):
    client = FakeClient([make_error(503), make_error(503), "ok"])
    delays = patch_sleep(monkeypatch)

    result = await provider._create_completion(
        client, provider.RetryPolicy(max_retries=2, cooldown=10.0), {"model": "m"})

    assert result == "ok"
    assert delays == [10.0, 10.0]


async def test_configured_cooldown_can_exceed_server_hint(monkeypatch):
    client = FakeClient([cloudflare_502(), "ok"])
    delays = patch_sleep(monkeypatch)

    await provider._create_completion(
        client, provider.RetryPolicy(max_retries=1, cooldown=90.0), {"model": "m"})

    # The env setting wins when it asks for a longer wait than retry_after.
    assert delays == [90.0]


def test_retry_policy_from_env(monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_RETRIES", "4")
    monkeypatch.setenv("OPENAI_RETRY_COOLDOWN_SECONDS", "15")

    assert provider.RetryPolicy.from_env() == provider.RetryPolicy(4, 15.0)


def test_unset_cooldown_follows_server_hint(monkeypatch):
    monkeypatch.delenv("OPENAI_RETRY_COOLDOWN_SECONDS", raising=False)

    assert provider.RetryPolicy.from_env().cooldown is None


def test_invalid_env_values_fall_back_to_defaults(monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_RETRIES", "oops")
    monkeypatch.setenv("OPENAI_RETRY_COOLDOWN_SECONDS", "oops")

    policy = provider.RetryPolicy.from_env()
    assert policy.max_retries == provider.RetryPolicy.max_retries
    assert policy.cooldown == 60.0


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
