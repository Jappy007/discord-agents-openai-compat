# OpenAI Compatibility

This project is built exclusively for OpenAI-compatible endpoints. Every model
call goes through `core/llm_providers/openai_compatible.py`, which talks to any
`/chat/completions` API:

- OpenAI
- OpenRouter, Together, Groq, and similar hosted providers
- Local servers such as Ollama, LM Studio, and vLLM

## Configuration

Set these in `.env`:

```bash
OPENAI_API_KEY=...
OPENAI_BASE_URL=https://api.openai.com/v1
# Optional; overrides api.model from bots/<bot>.yaml
OPENAI_MODEL=gpt-4o
# Optional; caps outgoing max_tokens
OPENAI_MAX_OUTPUT_TOKENS=16384
# Optional; model for episode distillation and watch evaluation
OPENAI_UTILITY_MODEL=gpt-4o-mini
# Optional; retry count and cooldown for transient endpoint failures
OPENAI_MAX_RETRIES=2
OPENAI_RETRY_COOLDOWN_SECONDS=60
```

`OPENAI_API_KEY` and `OPENAI_BASE_URL` are required. A model must be configured
either through `OPENAI_MODEL` or `api.model` in the bot YAML.

## Transient failures and provider outages

Transient responses (429, 408, 409, 500, 502, 503, 504, Cloudflare 520-527
including 524 origin response timeout, timeouts and connection errors) are
retried at the `/chat/completions` request boundary, up to
`OPENAI_MAX_RETRIES` times after the first attempt. Setting
`OPENAI_RETRY_COOLDOWN_SECONDS` gives a fixed pause that overrides any
provider hint; when it is unset, the provider's `retry_after` is used (Cloudflare
502s include one in the JSON body), falling back to 60s. Failed requests are
generally not billed, so retrying a 502 is cheap. The SDK's built-in retries are
disabled because their sub-second backoff ignores the cooldown and just hammers
an overloaded origin.

The effective policy is logged on startup as `Model retry policy: N retries,
cooldown ...`, and each retry logs `retry i/N`. If an edit to `.env` is not
reflected, restart the bot (not just the provider call) - the supervisor's
environment is overridden by `.env` on each bot spawn.

Retrying only the model request (never the surrounding tool loop) means tool
calls with side effects are not executed twice. Once the retry budget is
exhausted, an @mention gets a brief error reply and a periodic scan is simply
skipped - the next scan tries again. These expected outages are logged as
short warnings (status, error name, Cloudflare ray ID), not full tracebacks.

A 502 saying `origin_bad_gateway` means the endpoint's own upstream failed; no
client-side retry can repair it, and the site operator must fix the origin.

## How it works

`OpenAICompatibleClient` exposes the client shape the shared code expects
(`client.messages.create`, `client.beta.messages.stream`, and responses with
`.content`, `.stop_reason`, `.usage`). At the boundary it translates:

- system prompt (string or text blocks) → OpenAI system message
- text / tool_use / tool_result blocks → OpenAI messages + `tool_calls`
- image blocks (base64 or URL) → OpenAI `image_url` parts
- `tools[].input_schema` → OpenAI function `parameters`
- `output_config.format.json_schema` → `response_format` (best effort)
- OpenAI completion → the internal response shape

Only client-side function tools are supported.

## What works

| Feature | Status |
|---|---|
| Core conversation | Full support |
| Client-side tool calling | Full support |
| Vision / image attachments | Full support (base64 data URLs) |
| Memory | Full support: the memory tool is declared as an explicit function schema and executed locally |
| Episode distillation | Full support via `response_format` JSON schema (backend permitting) |
| Client-side web search / fetch | Full support via the keyless `ddgs` backend |
| `create_pptx` | Full support; builds the file locally and attaches it to the reply |
| MCP tools | Full support |
| `ask_prime` cross-server messaging | Full support |

## What is not supported

The following were provider-specific server-side features and have been removed:

- Code execution / skills containers
- Files API attachment uploads
- Batches API
- Native web search / fetch server tools
- Extended thinking / effort parameters
- Prompt caching (`cache_control`)

Attachments are stored locally. Images are sent inline as base64; other files
remain on disk and are referenced by path through the attachment tools.

## Notes on backends

- `response_format` with JSON schema is not implemented by every
  OpenAI-compatible server. Episode distillation catches and logs failures.
- Some local servers ignore `OPENAI_API_KEY`; any non-empty placeholder works.
- Model names are provider-specific. Nothing in the codebase assumes a
  particular model family.
- Token usage/cost: token counts are reported when the endpoint returns them;
  dollar cost is not estimated because prices vary by endpoint and model.
