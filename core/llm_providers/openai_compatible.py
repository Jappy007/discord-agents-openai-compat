"""
OpenAICompatibleClient - a drop-in stand-in for the internal client
interface, backed by any OpenAI-compatible /chat/completions endpoint.

The rest of the codebase speaks an internal message/tool-block shape.
This module translates at the boundary:

  - system prompt (string or text blocks) -> OpenAI system message
  - text / tool_use / tool_result blocks  -> OpenAI messages + tool_calls
  - image blocks (base64 or url)          -> OpenAI image_url parts
  - `tools[].input_schema`                -> OpenAI function parameters
  - `output_config.format.json_schema`    -> `response_format` (best effort)
  - OpenAI completion                     -> internal response object

Only client-side function tools are supported; there are no server-side
tools, thinking or prompt caching.
"""
import asyncio
import json
import logging
import os
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
)

from core.internal_constants import IMAGE_OMITTED_TEXT

logger = logging.getLogger(__name__)

# Transient upstream/gateway failures. Note that 5xx from a CDN such as
# Cloudflare (520-527, including 524 origin response timeout) are *not*
# client bugs - the origin is overloaded or misconfigured - but the request
# itself is safe to send again.
RETRYABLE_STATUSES = frozenset({
    408, 409, 429, 500, 502, 503, 504,
    520, 521, 522, 523, 524, 525, 526, 527,
})
DEFAULT_COOLDOWN_SECONDS = 60.0


@dataclass(frozen=True)
class RetryPolicy:
    """Retry budget for a single model request.

    ``max_retries`` counts retries *after* the initial attempt. An explicit
    ``cooldown`` (from OPENAI_RETRY_COOLDOWN_SECONDS) always wins; when it is
    None the server's ``retry_after`` is used, falling back to 60s.
    """

    max_retries: int = 2
    cooldown: Optional[float] = None

    @classmethod
    def from_env(cls) -> "RetryPolicy":
        raw = os.getenv("OPENAI_RETRY_COOLDOWN_SECONDS")
        return cls(
            max_retries=_env_int("OPENAI_MAX_RETRIES", cls.max_retries),
            cooldown=(_env_float("OPENAI_RETRY_COOLDOWN_SECONDS",
                                 DEFAULT_COOLDOWN_SECONDS)
                      if raw is not None else None),
        )


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("Invalid %s=%r; using %s", name, raw, default)
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        logger.warning("Invalid %s=%r; using %s", name, raw, default)
        return default


def is_retryable_api_error(exc: Exception) -> bool:
    """Whether an SDK error is a transient failure worth retrying."""
    if isinstance(exc, (APIConnectionError, APITimeoutError)):
        return True
    return isinstance(exc, APIStatusError) and exc.status_code in RETRYABLE_STATUSES


def _error_detail(exc: Exception) -> dict:
    """The inner error object from an SDK error/summary, when present."""
    body = getattr(exc, "body", None)
    detail = body if isinstance(body, dict) else {}
    # Some gateways wrap the provider error: {"error": {...}, "id": ...}.
    nested = detail.get("error")
    if isinstance(nested, dict):
        detail = nested
    return detail


def summarize_api_error(exc: Exception) -> str:
    """Short one-line description of an SDK error (no multi-KB JSON body)."""
    status = getattr(exc, "status_code", None)
    detail = _error_detail(exc)
    parts = [f"HTTP {status}" if status is not None else type(exc).__name__]
    for key in ("error_name", "code"):
        if detail.get(key):
            parts.append(str(detail[key]))
            break
    if detail.get("ray_id"):
        parts.append(f"ray {detail['ray_id']}")
    return ", ".join(parts)


# 400 bodies that mean "the submitted conversation/tool framing failed a
# strict gateway validator" rather than a transient failure. Some hosted
# gateways (notably WorkBuddy/CodeBuddy-style proxies and the hosted
# TokenRouter endpoint's `prefill_validation` code) use these phrasings.
# Image-format rejections belong here too: the fix is to omit the images, not
# to retry the identical body (e.g. InferHub rejects image/webp with
# `invalid_multimodal_input`).
_VALIDATION_400_HINTS = (
    "prefill_validation",
    "invalid request parameters",
    "rejected the request parameters",
    "rejected by the model provider",
    "tool calls and tool results do not match",
    "invalid_multimodal_input",
    "unsupported image format",
    "unsupported image media type",
    "image format not supported",
    "11133",
    "11148",
)


def is_request_validation_error(exc: Exception) -> bool:
    """Whether a 400 looks like a request/prefill/image validation rejection."""
    if not isinstance(exc, APIStatusError) or exc.status_code != 400:
        return False
    detail = _error_detail(exc)
    haystack = " ".join(str(part) for part in (
        detail.get("code"),
        detail.get("type"),
        detail.get("message"),
        getattr(exc, "body", None),
        str(exc),
    ) if part).lower()
    return any(hint in haystack for hint in _VALIDATION_400_HINTS)


def describe_request(request: dict) -> str:
    """Compact structural summary of an outgoing request for 400 diagnostics.

    Logs sizes, roles, tool-call pairing shape and image counts only -
    never message text, tool arguments or base64 payloads.
    """
    messages = request.get("messages") or []
    role_counts: Dict[str, int] = {}
    total_chars = 0
    image_count = 0
    image_bytes = 0
    image_formats: Dict[str, int] = {}
    tool_call_count = 0
    call_ids: List[str] = []
    tail: List[str] = []

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role", "?"))
        role_counts[role] = role_counts.get(role, 0) + 1
        label = [role]
        content = msg.get("content")
        if isinstance(content, str):
            total_chars += len(content)
            label.append(f"str({len(content)})")
        elif isinstance(content, list):
            part_types = []
            for part in content:
                if not isinstance(part, dict):
                    part_types.append(type(part).__name__)
                    continue
                ptype = str(part.get("type", "?"))
                part_types.append(ptype)
                if ptype == "text":
                    total_chars += len(str(part.get("text", "")))
                elif ptype in ("image_url", "image"):
                    image_count += 1
                    image = part.get("image_url") or part.get("source") or {}
                    if isinstance(image, dict):
                        url = image.get("url")
                        data = image.get("data")
                        if isinstance(url, str) and url.startswith("data:"):
                            image_bytes += len(url)
                        elif isinstance(data, str):
                            image_bytes += len(data)
                        # Media type only - never the data URL or base64 body.
                        media_type = image.get("media_type")
                        if isinstance(media_type, str) and media_type:
                            fmt = media_type.split(";", 1)[0].lower()
                        elif isinstance(url, str) and url.startswith("data:"):
                            fmt = url.split(";", 1)[0][5:].lower() or "data"
                        elif isinstance(url, str):
                            fmt = "url"
                        elif isinstance(data, str):
                            fmt = "base64"
                        else:
                            fmt = "?"
                        image_formats[fmt] = image_formats.get(fmt, 0) + 1
                else:
                    total_chars += len(json.dumps(part, default=str))
            label.append("list[" + ",".join(part_types) + "]")
        elif content is not None:
            total_chars += len(str(content))
            label.append(type(content).__name__)
        else:
            label.append("empty")

        tool_calls = msg.get("tool_calls") or []
        if tool_calls:
            tool_call_count += len(tool_calls)
            for tc in tool_calls:
                if isinstance(tc, dict):
                    tid = tc.get("id")
                    call_ids.append(str(tid) if tid else "")
            label.append(f"tool_calls={len(tool_calls)}")
        if role == "tool":
            tid = msg.get("tool_call_id")
            label.append(f"result_for={tid or '<empty>'}")
        tail.append(":".join(label))

    duplicate_ids = len(call_ids) - len(set(i for i in call_ids if i))
    empty_ids = sum(1 for i in call_ids if not i)
    tool_names = []
    for tool in request.get("tools") or []:
        if isinstance(tool, dict):
            function = tool.get("function")
            if isinstance(function, dict):
                name = function.get("name")
                if name:
                    tool_names.append(str(name))
    duplicate_tool_names = len(tool_names) - len(set(tool_names))
    return (
        f"model={request.get('model')!r} max_tokens={request.get('max_tokens')} "
        f"messages={len(messages)} roles={role_counts} "
        f"tools={len(request.get('tools') or [])} "
        f"duplicate_tool_names={duplicate_tool_names} chars={total_chars} "
        f"est_tokens~={total_chars // 4} images={image_count} "
        f"image_formats={image_formats} image_b64_bytes={image_bytes} "
        f"tool_calls={tool_call_count} "
        f"duplicate_tool_call_ids={duplicate_ids} empty_tool_call_ids={empty_ids} "
        f"tail=[{' > '.join(tail[-5:])}]"
    )


def _retry_delay(exc: Exception, policy: RetryPolicy) -> float:
    """Env cooldown wins; otherwise honor the server hint, else the default."""
    if policy.cooldown is not None:
        return policy.cooldown
    body = getattr(exc, "body", None)
    hint = body.get("retry_after") if isinstance(body, dict) else None
    if hint is None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None)
        if headers is not None:
            hint = headers.get("retry-after")
    try:
        hint = float(hint) if hint is not None else None
    except (TypeError, ValueError):
        hint = None
    if hint is not None and hint > 0:
        return hint
    return DEFAULT_COOLDOWN_SECONDS


async def _request_completion(client: AsyncOpenAI, policy: RetryPolicy, request: dict):
    """One request with transient-failure retries.

    On a final non-retryable HTTP 400, logs a content-free structural summary
    of the request so a poisoned history can be diagnosed from production logs.
    """
    for attempt in range(policy.max_retries + 1):
        try:
            return await client.chat.completions.create(**request)
        except (APIStatusError, APIConnectionError, APITimeoutError) as exc:
            if not is_retryable_api_error(exc) or attempt >= policy.max_retries:
                if isinstance(exc, APIStatusError) and exc.status_code == 400:
                    logger.error(
                        "Model request rejected (%s); request=%s",
                        summarize_api_error(exc), describe_request(request),
                    )
                raise
            delay = _retry_delay(exc, policy)
            logger.warning(
                "Model request failed (%s); retry %d/%d in %.1fs",
                summarize_api_error(exc), attempt + 1, policy.max_retries, delay,
            )
            await asyncio.sleep(delay)


def _replace_images_in_content(content):
    """Replace image_url parts with a text placeholder; returns (content, count)."""
    if not isinstance(content, list):
        return content, 0
    replaced = 0
    new_parts = []
    for part in content:
        if isinstance(part, dict) and part.get("type") in ("image_url", "image"):
            new_parts.append({"type": "text", "text": IMAGE_OMITTED_TEXT})
            replaced += 1
        else:
            new_parts.append(part)
    return new_parts, replaced


def _strip_images_from_request(request: dict):
    """Return (request without inline images, number of images removed)."""
    new_messages = []
    removed = 0
    for msg in request.get("messages") or []:
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            new_content, count = _replace_images_in_content(msg["content"])
            if count:
                removed += count
                msg = {**msg, "content": new_content}
        new_messages.append(msg)
    return {**request, "messages": new_messages}, removed


def _minimal_prefill_request(request: dict) -> Optional[dict]:
    """System messages + the latest user turn, with any images omitted."""
    messages = request.get("messages") or []
    system_messages = [
        m for m in messages
        if isinstance(m, dict) and m.get("role") in ("system", "developer")
    ]
    last_user = None
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            last_user = msg
            break
    if last_user is None:
        return None
    trimmed = system_messages + [last_user]
    stripped, _ = _strip_images_from_request({"messages": trimmed})
    return {**request, "messages": stripped["messages"]}


async def _create_completion_with_recovery(client: AsyncOpenAI, policy: RetryPolicy, request: dict):
    """Send a request, falling back on request/prefill/image validation 400s.

    Strict gateways can reject a whole history for reasons remote to the
    current turn (an old inline image, an oversized/poisoned flushed prefix,
    or an image format the endpoint cannot decode, such as image/webp).
    Retrying the identical body is pointless, so on a validation 400 we try
    progressively minimal requests: first without inline images, then with
    only the system prompt and latest user turn.

    Returns ``(completion, recovered_via)`` where ``recovered_via`` is None,
    ``"strip_images"``, or ``"minimal_prefill"``.
    """
    try:
        return await _request_completion(client, policy, request), None
    except (APIStatusError, APIConnectionError, APITimeoutError) as exc:
        if not is_request_validation_error(exc):
            raise
        current_error = exc

    stripped_request, removed = _strip_images_from_request(request)
    if removed:
        logger.warning(
            "Model rejected request (%s); retrying without %d image(s)",
            summarize_api_error(current_error), removed,
        )
        try:
            return await _request_completion(client, policy, stripped_request), "strip_images"
        except (APIStatusError, APIConnectionError, APITimeoutError) as exc:
            if not is_request_validation_error(exc):
                raise
            current_error = exc

    minimal_request = _minimal_prefill_request(request)
    if (minimal_request is not None
            and minimal_request.get("messages") != request.get("messages")):
        logger.warning(
            "Model rejected request (%s); retrying with minimal prefill "
            "(%d message(s))",
            summarize_api_error(current_error), len(minimal_request["messages"]),
        )
        try:
            return await _request_completion(client, policy, minimal_request), "minimal_prefill"
        except (APIStatusError, APIConnectionError, APITimeoutError) as exc:
            if not is_request_validation_error(exc):
                raise
            current_error = exc

    raise current_error


async def _create_completion(client: AsyncOpenAI, policy: RetryPolicy, request: dict):
    """Backward-compatible helper returning just the completion object."""
    completion, _ = await _create_completion_with_recovery(client, policy, request)
    return completion


# ---------------------------------------------------------------------------
# Internal request shape -> OpenAI request shape
# ---------------------------------------------------------------------------

def _flatten_text(content) -> str:
    """System param (str, or list of text blocks) -> plain str."""
    if not content:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for block in content:
        btype = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
        if btype == "text":
            parts.append(block.get("text") if isinstance(block, dict) else block.text)
    return "\n".join(p for p in parts if p)


def _tool_result_text(content) -> str:
    """tool_result content (str, or list of blocks) -> plain string."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for block in content:
        if isinstance(block, dict):
            btype = block.get("type")
            if btype == "text":
                parts.append(block.get("text", ""))
            elif btype == "image":
                parts.append("[image omitted - not supported in tool results over this connection]")
            else:
                parts.append(json.dumps(block, default=str))
        else:
            parts.append(str(block))
    return "\n".join(parts)


def _image_block_to_openai(block: dict) -> Optional[dict]:
    source = block.get("source", {}) or {}
    stype = source.get("type")
    if stype == "base64":
        media_type = source.get("media_type", "image/png")
        data = source.get("data", "")
        return {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{data}"}}
    if stype == "url":
        return {"type": "image_url", "image_url": {"url": source.get("url")}}
    logger.warning("Unsupported image source type '%s' for the OpenAI-compatible provider - image dropped", stype)
    return None


def _new_tool_call_id() -> str:
    return f"call_{uuid.uuid4().hex[:24]}"


def internal_messages_to_openai(system, messages: List[dict]) -> List[dict]:
    openai_messages = []
    system_text = _flatten_text(system)
    if system_text:
        openai_messages.append({"role": "system", "content": system_text})

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")

        if isinstance(content, str):
            if not content.strip():
                logger.debug("Skipping empty %s message in OpenAI request", role)
                continue
            openai_messages.append({"role": role, "content": content})
            continue

        if role == "assistant":
            text_parts, tool_calls = [], []
            for block in content or []:
                btype = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
                if btype == "text":
                    text = block.get("text") if isinstance(block, dict) else block.text
                    if isinstance(text, str) and text.strip():
                        text_parts.append(text)
                elif btype == "tool_use":
                    name = block.get("name") if isinstance(block, dict) else block.name
                    tool_input = block.get("input") if isinstance(block, dict) else block.input
                    tool_id = block.get("id") if isinstance(block, dict) else block.id
                    if not tool_id:
                        tool_id = _new_tool_call_id()
                    tool_calls.append({
                        "id": str(tool_id),
                        "type": "function",
                        "function": {
                            "name": str(name or "unknown_tool"),
                            "arguments": json.dumps(tool_input or {}, default=str),
                        },
                    })
            if not text_parts and not tool_calls:
                logger.debug("Skipping empty assistant message in OpenAI request")
                continue
            entry: Dict[str, Any] = {"role": "assistant", "content": "\n".join(text_parts) or None}
            if tool_calls:
                entry["tool_calls"] = tool_calls
            openai_messages.append(entry)
            continue

        # user role: text / tool_result / image blocks
        text_parts, image_parts, tool_messages = [], [], []
        for block in content or []:
            btype = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
            if btype == "text":
                text = block.get("text") if isinstance(block, dict) else block.text
                if isinstance(text, str) and text.strip():
                    text_parts.append(text)
            elif btype == "tool_result":
                tool_use_id = block.get("tool_use_id")
                result_text = _tool_result_text(block.get("content"))
                if block.get("is_error"):
                    result_text = f"[error] {result_text}"
                tool_messages.append({"role": "tool", "tool_call_id": tool_use_id, "content": result_text or "(empty result)"})
            elif btype == "image":
                img = _image_block_to_openai(block)
                if img:
                    image_parts.append(img)

        # Tool results must come before any other content in the same turn.
        openai_messages.extend(tool_messages)
        if image_parts:
            parts = [{"type": "text", "text": t} for t in text_parts] + image_parts
            openai_messages.append({"role": "user", "content": parts})
        elif text_parts:
            openai_messages.append({"role": "user", "content": "\n".join(text_parts)})

    return _sanitize_openai_messages(openai_messages)


def _normalize_tool_arguments(arguments) -> str:
    """Return a JSON-object argument string, repairing invalid/non-object input."""
    if isinstance(arguments, str):
        raw = arguments
    elif arguments is None:
        return "{}"
    else:
        try:
            raw = json.dumps(arguments, default=str)
        except (TypeError, ValueError):
            raw = "{}"
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except (TypeError, json.JSONDecodeError):
        logger.warning("Repairing non-JSON tool call arguments in OpenAI request")
        return "{}"
    if not isinstance(parsed, dict):
        logger.warning("Repairing non-object tool call arguments in OpenAI request")
        return "{}"
    return json.dumps(parsed, default=str)


def _sanitize_openai_messages(messages: List[dict]) -> List[dict]:
    """Heal message histories strict gateways reject with a 400.

    A replayed transcript can end up with an assistant ``tool_calls`` message
    whose matching ``role: "tool"`` entries are missing (e.g. a hallucinated
    tool name that was never dispatched, a legacy state heal, or a trimmed
    history), duplicate/empty tool-call ids, or non-object arguments. Some
    gateways validate the whole prefill and reject every later request on the
    channel - manifesting as periodic scans failing with a non-retryable 400.
    Never send unpaired/duplicate tool calls or results, empty names or
    arguments, empty turns, or a trailing assistant prefill.
    """
    sanitized: List[dict] = []
    pending: List[tuple] = []  # (original id, rewritten/final id)
    used_ids = set()

    def new_unique_id() -> str:
        while True:
            candidate = _new_tool_call_id()
            if candidate not in used_ids:
                used_ids.add(candidate)
                return candidate

    def flush_missing() -> None:
        nonlocal pending
        for _original_id, effective_id in pending:
            sanitized.append({
                "role": "tool",
                "tool_call_id": effective_id,
                "content": "(no result recorded)",
            })
            logger.warning(
                "OpenAI request was missing a tool result for %s - synthesized one",
                effective_id,
            )
        pending = []

    for msg in messages:
        role = msg.get("role")
        if role == "tool":
            raw_id = msg.get("tool_call_id")
            original_key = str(raw_id) if raw_id else ""
            match_idx = None
            for idx, (original_id, _effective_id) in enumerate(pending):
                if original_id == original_key:
                    match_idx = idx
                    break
            if match_idx is None and not original_key and len(pending) == 1:
                match_idx = 0
            if match_idx is None:
                logger.warning("Dropping orphan tool result (%r) from OpenAI request", raw_id)
                continue
            _original_id, effective_id = pending.pop(match_idx)
            content = msg.get("content")
            if not isinstance(content, str):
                content = "" if content is None else json.dumps(content, default=str)
            if not content.strip():
                content = "(empty result)"
            sanitized.append({
                "role": "tool",
                "tool_call_id": effective_id,
                "content": content,
            })
            continue

        flush_missing()

        if role == "assistant":
            content = msg.get("content")
            raw_tool_calls = msg.get("tool_calls") or []
            normalized_calls = []
            new_pending = []
            for tc in raw_tool_calls:
                if not isinstance(tc, dict):
                    continue
                raw_id = tc.get("id")
                original_id = str(raw_id) if raw_id else ""
                if original_id and original_id not in used_ids:
                    effective_id = original_id
                    used_ids.add(effective_id)
                else:
                    effective_id = new_unique_id()
                if not original_id:
                    logger.warning(
                        "OpenAI request had a tool call without an id - assigned %s",
                        effective_id,
                    )
                elif original_id != effective_id:
                    logger.warning(
                        "OpenAI request had duplicate tool call id %s - assigned %s",
                        original_id, effective_id,
                    )
                function = tc.get("function")
                if not isinstance(function, dict):
                    function = {}
                name = function.get("name")
                if not isinstance(name, str) or not name.strip():
                    name = "unknown_tool"
                normalized_calls.append({
                    "id": effective_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": _normalize_tool_arguments(function.get("arguments")),
                    },
                })
                new_pending.append((original_id, effective_id))

            has_text = isinstance(content, str) and bool(content.strip())
            if not has_text and not normalized_calls:
                continue
            entry: Dict[str, Any] = {"role": "assistant", "content": content if has_text else None}
            if normalized_calls:
                entry["tool_calls"] = normalized_calls
                pending = new_pending
            else:
                pending = []
            sanitized.append(entry)
            continue

        content = msg.get("content")
        if isinstance(content, str) and not content.strip():
            continue
        if isinstance(content, list) and not content:
            continue
        sanitized.append(msg)

    flush_missing()

    if sanitized and sanitized[-1].get("role") == "assistant":
        sanitized.append({"role": "user", "content": "(continue)"})

    return sanitized


def internal_tools_to_openai(tools: Optional[List[dict]]) -> List[dict]:
    if not tools:
        return []
    openai_tools = []
    seen_names = set()
    for tool in tools:
        name = tool.get("name")
        if not name:
            continue
        if name in seen_names:
            logger.warning("Dropping duplicate tool definition %r from OpenAI request", name)
            continue
        seen_names.add(name)
        openai_tools.append({
            "type": "function",
            "function": {
                "name": name,
                "description": tool.get("description", ""),
                "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
            },
        })
    return openai_tools


def _output_config_to_response_format(output_config: Optional[dict]) -> Optional[dict]:
    if not output_config:
        return None
    fmt = output_config.get("format") or {}
    if fmt.get("type") == "json_schema" and fmt.get("schema"):
        return {
            "type": "json_schema",
            "json_schema": {"name": "response", "strict": True, "schema": fmt["schema"]},
        }
    return None


# ---------------------------------------------------------------------------
# OpenAI response shape -> internal response shape
# ---------------------------------------------------------------------------

_FINISH_REASON_MAP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "content_filter": "end_turn",
}


def _block_from_tool_call(tc) -> SimpleNamespace:
    try:
        parsed_input = json.loads(tc.function.arguments) if tc.function.arguments else {}
    except (json.JSONDecodeError, TypeError):
        logger.warning("Could not parse tool call arguments as JSON: %r", tc.function.arguments)
        parsed_input = {}
    # Some endpoints omit tool-call ids; an empty id replays as an invalid
    # tool_call/tool message pair on every later request (400). Give it one.
    tool_id = getattr(tc, "id", None) or _new_tool_call_id()
    return SimpleNamespace(type="tool_use", id=tool_id, name=tc.function.name, input=parsed_input)


def openai_response_to_internal(completion) -> SimpleNamespace:
    choice = completion.choices[0]
    msg = choice.message
    content = []
    if msg.content:
        content.append(SimpleNamespace(type="text", text=msg.content))
    for tc in (getattr(msg, "tool_calls", None) or []):
        content.append(_block_from_tool_call(tc))

    usage_obj = getattr(completion, "usage", None)
    usage = SimpleNamespace(
        input_tokens=getattr(usage_obj, "prompt_tokens", 0) or 0,
        output_tokens=getattr(usage_obj, "completion_tokens", 0) or 0,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )

    return SimpleNamespace(
        content=content,
        stop_reason=_FINISH_REASON_MAP.get(choice.finish_reason, "end_turn"),
        usage=usage,
        container=None,
        model=getattr(completion, "model", None),
    )


# ---------------------------------------------------------------------------
# The adapter surface: mimics the client attribute shape used by shared code
# ---------------------------------------------------------------------------

class _FinalMessageStream:
    """Mimics the async-context-manager returned by `.beta.messages.stream()`
    closely enough for `async with ... as s: await s.get_final_message()`.
    Not a real token stream - it issues one request and returns the full
    response, which is all the call sites consume."""

    def __init__(self, client: AsyncOpenAI, request: dict, policy: RetryPolicy):
        self._client = client
        self._request = request
        self._policy = policy

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get_final_message(self):
        completion, recovery = await _create_completion_with_recovery(
            self._client, self._policy, self._request)
        response = openai_response_to_internal(completion)
        response.recovered_via = recovery
        return response


class _MessagesNamespace:
    """Backs both `client.messages` and `client.beta.messages`."""

    def __init__(self, client: AsyncOpenAI, default_model: Optional[str],
                 max_output_tokens: Optional[int], policy: RetryPolicy):
        self._client = client
        self._default_model = default_model
        self._max_output_tokens = max_output_tokens
        self._policy = policy

    def _build_request(self, **api_params) -> dict:
        model = api_params.get("model") or self._default_model
        if not model:
            raise ValueError(
                "No model specified. Set 'model' in bots/<bot>.yaml, or set "
                "OPENAI_MODEL in .env to apply a default for every request."
            )
        messages = internal_messages_to_openai(api_params.get("system"), api_params.get("messages", []))
        tools = internal_tools_to_openai(api_params.get("tools"))

        max_tokens = api_params.get("max_tokens")
        if self._max_output_tokens:
            max_tokens = min(max_tokens, self._max_output_tokens) if max_tokens else self._max_output_tokens

        request: Dict[str, Any] = {"model": model, "messages": messages}
        if tools:
            request["tools"] = tools
        if max_tokens:
            request["max_tokens"] = max_tokens

        response_format = _output_config_to_response_format(api_params.get("output_config"))
        if response_format:
            request["response_format"] = response_format

        return request

    def stream(self, **api_params):
        return _FinalMessageStream(self._client, self._build_request(**api_params), self._policy)

    async def create(self, **api_params):
        completion, recovery = await _create_completion_with_recovery(
            self._client, self._policy, self._build_request(**api_params))
        response = openai_response_to_internal(completion)
        response.recovered_via = recovery
        return response


class _Beta:
    def __init__(self, messages: _MessagesNamespace):
        self.messages = messages


class OpenAICompatibleClient:
    """Drop-in stand-in for the internal client, backed by any
    OpenAI-compatible /chat/completions endpoint."""

    def __init__(self, api_key: Optional[str], base_url: str,
                 default_model: Optional[str] = None,
                 max_output_tokens: Optional[int] = None):
        # The SDK's own retries are short (0.5s/1s) and ignore the server's
        # retry_after hint - useless against a 60s Cloudflare backoff. We own
        # the retry budget in _create_completion instead.
        self._client = AsyncOpenAI(
            api_key=api_key or "not-needed", base_url=base_url, max_retries=0)
        policy = RetryPolicy.from_env()
        cooldown = (f"{policy.cooldown:.1f}s (env override)"
                    if policy.cooldown is not None
                    else "server retry_after / 60s default")
        logger.info(
            "Model retry policy: %d retries, cooldown %s",
            policy.max_retries, cooldown,
        )
        self.messages = _MessagesNamespace(
            self._client, default_model, max_output_tokens, policy)
        self.beta = _Beta(self.messages)
