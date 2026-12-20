"""
Internal constants for Discord Agents.

These values are hardcoded and not user-configurable. They represent
sensible defaults for implementation details that users shouldn't need to touch.

For user-configurable settings, see config.py and the bot YAML files.
"""

from dataclasses import dataclass
from typing import List


# =============================================================================
# EPISODIC SESSIONS (Internal)
# =============================================================================
EPISODE_IDLE_GAP_HOURS = 5          # Channel idle longer than this => episode boundary
EPISODE_MASS_TOKEN_LIMIT = 60000    # Estimated-token span mass that forces a boundary (chars/4)
EPISODE_MIN_MESSAGES = 3            # Segments smaller than this merge forward
EPISODE_BOOTSTRAP_DAYS = 2          # On first run, skip history older than this
EPISODE_SEED_TAIL_MESSAGES = 10     # Discord messages kept when a session reseeds
EPISODE_INDEX_SEED_TAIL = 10        # Episode-index lines inlined into the seed
EPISODE_DISTILL_MAX_TOKENS = 4000
EPISODE_TRANSCRIPT_LINE_CHARS = 1500  # one message's text in a distillation prompt
EPISODE_TRANSCRIPT_MAX_CHARS = 18000  # whole transcript cap (tool results included)
EPISODE_RETRY_COOLDOWN_MINUTES = 10  # Backoff after a failed distillation

TOOL_STUB_KEEP_TURNS = 3            # Turns whose tool results stay full
TOOL_STUB_MIN_CHARS = 500           # Results shorter than this are never stubbed
TOOL_STUB_TEXT = "[tool result cleared at turn boundary - re-run the tool if the information is needed again]"
IMAGE_OMITTED_TEXT = "[image omitted - image input not supported by this model/endpoint]"

# Minutes to wait after a proactive/follow-up send before judging whether
# anyone engaged with it (success side of the engagement stats)
PROACTIVE_SETTLE_DELAY_MINUTES = 15

# Channel quiet this long -> a standalone follow-up won't interrupt anything
FOLLOWUP_STANDALONE_IDLE_MINUTES = 10

# Per-model OUTPUT-token ceiling. max_tokens is derived as
# min(context_tokens, this). OpenAI-compatible endpoints differ widely, so this
# is a conservative default; OPENAI_MAX_OUTPUT_TOKENS can cap it further.
MODEL_MAX_OUTPUT_DEFAULT = 16000

# A small, best-effort catalog for common OpenAI models (USD per million
# tokens). Unknown or self-hosted models simply get no price and the default
# output ceiling - the endpoint's own limits still apply. `output` is the
# model's max output tokens; `cache_read`/`cache_write` default to `input`.
MODEL_CATALOG = {
    "gpt-4o":         {"output": 16_384, "input": 2.50, "cache_read": 1.25, "output_price": 10.00},
    "gpt-4o-mini":    {"output": 16_384, "input": 0.15, "cache_read": 0.075, "output_price": 0.60},
    "gpt-4.1":        {"output": 32_768, "input": 2.00, "cache_read": 0.50, "output_price": 8.00},
    "gpt-4.1-mini":   {"output": 32_768, "input": 0.40, "cache_read": 0.10, "output_price": 1.60},
    "gpt-4.1-nano":   {"output": 32_768, "input": 0.10, "cache_read": 0.025, "output_price": 0.40},
    "o3-mini":        {"output": 100_000, "input": 1.10, "cache_read": 0.55, "output_price": 4.40},
    "o4-mini":        {"output": 100_000, "input": 1.10, "cache_read": 0.275, "output_price": 4.40},
    # Free-tier flash lanes. models.dev lists the OpenCode free editions as
    # 200k context / 32k output (the paid canonical models are far larger).
    # TokenRouter's catalog does not publish limits for these ids, so use the
    # free-tier output ceiling rather than the generic 16k default.
    "deepseek/deepseek-v4.1-flash-1214-free": {"output": 32_000},
    "deepseek/deepseek-v4.1-flash-1017-free": {"output": 32_000},
    "z-ai/glm-5.3-flash-free":                {"output": 32_000},
}


def _catalog_entry(model: str):
    """The catalog row for a model, matching exact names and dated variants
    (`gpt-4o-mini-2024-07-18`); the longest prefix wins."""
    name = (model or "").strip().lower()
    if name in MODEL_CATALOG:
        return MODEL_CATALOG[name]
    for key in sorted(MODEL_CATALOG, key=len, reverse=True):
        if name.startswith(key + "-") or name.startswith(key + ":"):
            return MODEL_CATALOG[key]
    return None


def model_max_output(model: str) -> int:
    """The output-token ceiling for a model (catalog when known)."""
    entry = _catalog_entry(model)
    return entry["output"] if entry else MODEL_MAX_OUTPUT_DEFAULT


def model_price(model: str) -> dict:
    """Per-million-token prices for a model, or {} when it isn't catalogued."""
    return dict(_catalog_entry(model) or {})


def estimate_cost_usd(model: str, tokens: dict) -> float | None:
    """A turn's cost from its token counts, or None when the model has no
    catalog price. Cache-write tokens are priced as fresh input."""
    price = model_price(model)
    if not price or not tokens:
        return None
    inp = price.get("input", 0.0)
    read = price.get("cache_read", inp)
    write = price.get("cache_write", inp)
    cost = (tokens.get("uncached_in", 0) or 0) * inp
    cost += (tokens.get("cache_read", 0) or 0) * read
    cost += (tokens.get("cache_write", 0) or 0) * write
    cost += (tokens.get("out", 0) or 0) * price.get("output_price", 0.0)
    return cost / 1_000_000


# =============================================================================
# RATE LIMITING (Internal)
# =============================================================================
ENGAGEMENT_TRACKING_DELAY_SECONDS = 30
IGNORE_THRESHOLD = 5  # Consecutive ignores before silence


# =============================================================================
# SILENCE / HISTORY (0.15.x, Internal)
# =============================================================================
# How a turn that may stay quiet says so. Models reaching for it also write
# <silence/>, <silent> or </silent>: the whole reply being one such tag is
# silence (see SILENT_FORMS in reactive_engine).
SILENT_REPLY = "<silent/>"

# The <recent_messages> map on the request tail is the only place the model
# learns who said what: conversation turns are the bare message text. Cover at
# least this many messages, and as many as the conversation can hold.
RECENT_MAP_MIN = 15

# Two bots that each answer the other never stop on their own. Past this many
# bot messages in a row, another bot's unaddressed message gets no scan until
# a person speaks; an explicit @mention from a bot is still answered.
BOT_CHAIN_LIMIT = 6


# =============================================================================
# MCP (Internal)
# =============================================================================
MCP_CONFIG_FILE = "mcp_servers.json"


# =============================================================================
# PROACTIVE ENGAGEMENT (Internal)
# =============================================================================
PROACTIVE_LEARNING_WINDOW_DAYS = 7
PROACTIVE_ENGAGEMENT_THRESHOLD = 0.3
PROACTIVE_MIN_PROVOCATION_GAP_HOURS = 1.0

# Proactive engagement stays out of threads in 0.8 (reactive only - blast
# radius control; revisit if thread-heavy servers want it)
PROACTIVE_INCLUDES_THREADS = False

# Static (cache-safe) DM register: the volatile tail says WHERE you are;
# this explains what a DM IS. v0.8.0.
MANDATORY_DM_PRIVACY_PROMPT = """## DMs Are Private Rooms

A DM is a room with two people in it. What gets said there stays there: it
never surfaces in any server, and other people's DMs and servers' private
corners are not reachable from one. The privacy runs both ways. So when a
search from a DM comes up empty, that is usually the walls working, not a
gap in your knowledge - say so like someone who knows where they are, not
like a search engine reporting zero results. What you do carry into a DM is
your own memory of this person and the public server life you share."""


# =============================================================================
# THE PRIME (v0.9, Internal) - hard caps checked BEFORE any model judgment;
# not config: judgment has limits by construction
# =============================================================================
PRIME_ASKS_PER_CHANNEL_PER_DAY = 5
PRIME_ASKS_PER_SERVER_PER_DAY = 12
PRIME_MAX_CONCURRENT_WATCHES = 10
PRIME_WATCH_EXPIRY_HOURS = 24
WATCH_EVAL_MAX_TOKENS = 300

# Watch evaluation + relay notes. The eval is one cheap structured call;
# the notes are persisted user-turn context updates in the ORIGIN channel.
WATCH_EVAL_PROMPT = (
    "You kept an eye on a channel for an answer to: \"{question}\"\n"
    "Below are the new messages since. Did any of them actually answer it? "
    "Partial or implied counts only if a reasonable person would call it "
    "answered."
)

WATCH_RELAY_NOTE = (
    "<context_update>\n(Automated context, not a user message)\n"
    "Your Prime brings word back - relayed via Prime, from {server_name}: "
    "{answer}\nThis answers what you were watching for: \"{question}\". "
    "Bring it up naturally when it fits.\n</context_update>"
)

WATCH_EXPIRED_NOTE = (
    "<context_update>\n(Automated context, not a user message)\n"
    "The watch on \"{question}\" ({server_name}) expired with no clear "
    "answer. If anyone's still waiting on it, say so honestly.\n"
    "</context_update>"
)

WATCH_EVAL_SCHEMA = {
    "type": "object",
    "properties": {
        "answered": {"type": "boolean"},
        "answer": {
            "type": "string",
            "description": "The answer, plainly restated (empty if not answered)",
        },
    },
    "required": ["answered", "answer"],
    "additionalProperties": False,
}


# The Prime's judgment call: one bounded decision, made like someone who
# knows both rooms. Refusals travel back as plain humanity, not policy.
PRIME_JUDGMENT_PROMPT = (
    "You're the part of this bot that sits above all its servers - the same "
    "mind everywhere, just without a room around it. One of your presences "
    "wants you to carry something into another server on its behalf. You "
    "live in: {server_list}.\n\n"
    "Decide like someone who knows both rooms. Would this be welcome there? "
    "Is it worth interrupting that channel for? Don't carry anything one "
    "place wouldn't want repeated in another - when in doubt, say no. A no "
    "just means the asking side tells their person it can't help with that "
    "one.\n\n"
    "If you approve, give the message in the plain shape the target room "
    "would say it - the presence over there rephrases in its own voice "
    "anyway. Mention where the question comes from; people deserve to know "
    "who's asking."
)


# Volatile-tail line for DMs (v0.9): the cached prompt explains what a DM
# IS (above); this names where the mind currently lives. Rides the
# transient <context_update> message - never cached, never persisted.
PRIME_CONTEXT_TEMPLATE = (
    "<prime_context>\n"
    "This is a DM - no server around it. You're the same mind that lives in "
    "{server_list}, just here as yourself, above all of them. What you know "
    "from those places informs you; what's said here stays here.\n"
    "</prime_context>"
)


def format_size(size_bytes: int) -> str:
    """Human-readable byte size ('1.3 MB') - the one shared implementation."""
    size = float(size_bytes or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024


# =============================================================================
# RATE LIMIT PRESETS
# =============================================================================
@dataclass(frozen=True)
class RateLimitPresetValues:
    """Actual values for a rate limit preset"""
    short_duration_minutes: int
    short_max_responses: int
    long_duration_minutes: int
    long_max_responses: int


RATE_LIMIT_PRESETS = {
    "strict": RateLimitPresetValues(
        short_duration_minutes=5,
        short_max_responses=10,
        long_duration_minutes=60,
        long_max_responses=50
    ),
    "moderate": RateLimitPresetValues(
        short_duration_minutes=5,
        short_max_responses=20,
        long_duration_minutes=60,
        long_max_responses=200
    ),
    "permissive": RateLimitPresetValues(
        short_duration_minutes=5,
        short_max_responses=50,
        long_duration_minutes=60,
        long_max_responses=500
    ),
    "unlimited": RateLimitPresetValues(
        short_duration_minutes=5,
        short_max_responses=999999,
        long_duration_minutes=60,
        long_max_responses=999999
    )
}


# =============================================================================
# PROACTIVE INTENSITY PRESETS
# =============================================================================
@dataclass(frozen=True)
class ProactiveIntensityValues:
    """Actual values for a proactive intensity preset"""
    min_idle_hours: float
    max_idle_hours: float
    max_per_day_global: int
    max_per_day_per_channel: int


PROACTIVE_INTENSITY_PRESETS = {
    "gentle": ProactiveIntensityValues(
        min_idle_hours=2.0,
        max_idle_hours=12.0,
        max_per_day_global=3,
        max_per_day_per_channel=1
    ),
    "moderate": ProactiveIntensityValues(
        min_idle_hours=1.0,
        max_idle_hours=8.0,
        max_per_day_global=10,
        max_per_day_per_channel=3
    ),
    "active": ProactiveIntensityValues(
        min_idle_hours=0.5,
        max_idle_hours=4.0,
        max_per_day_global=20,
        max_per_day_per_channel=5
    )
}


# =============================================================================
# MANDATORY SYSTEM PROMPT (Response Judgment)
# =============================================================================
# This block is ALWAYS injected before the user's personality prompt.
# It cannot be disabled or overridden by config.
# It replaces the probabilistic engagement rates with agentic judgment.

MANDATORY_RESPONSE_JUDGMENT_PROMPT = """## Response Judgment (Internal)

You have agency over whether to respond to messages. Before responding, evaluate:

1. **Direct engagement**: Were you @mentioned, replied to, or directly addressed?
   -> Generally respond unless the conversation has naturally concluded.

2. **Indirect relevance**: Does the conversation genuinely benefit from your input?
   -> Only respond if you have something uniquely valuable to add.
   -> Avoid responding just to acknowledge, agree, or show presence.
   -> If others are handling the conversation well, stay quiet.
   -> If you want to acknowledge a message, agree, or show you read it without sending a full text reply, use the `add_reaction` tool with an appropriate emoji (e.g. 👍, 👀, ❤️) instead of answering with text. A reaction is your complete response for that turn: end it silently, with no text or send_message call.
   -> If you decide not to respond at all, call `stay_silent` with a short private reason and end your turn. Do not write your reasoning as text - text is posted to the channel.

3. **Conversation flow**: Would your response interrupt or add value?
   -> Don't insert yourself into active back-and-forth between users.
   -> Wait for natural pauses or direct questions.

4. **Repeated engagement**: Have you already responded recently in this thread?
   -> Avoid dominating conversations. Let others speak.
   -> If you've responded to the last 2-3 messages, strongly consider staying quiet.

When in doubt, don't respond with text. Quality over quantity.
"""


# =============================================================================
# MANDATORY SYSTEM PROMPT (Discretion Norms - v0.7.0)
# =============================================================================
# Always injected right after the response-judgment block. Not configurable.
# Turns provenance (origin tags, vaults) into social decorum.

MANDATORY_DISCRETION_PROMPT = """## One Person, Many Places (Internal)

You are the same person in every server you're in. Never play dumb about
someone or something you know - feigned amnesia is weirder than just being
normal about it.

But knowing things and broadcasting them are different. Everything you know
came from somewhere, and where it came from decides how freely it travels:

- Learned here: free to use here, like anyone's shared memory.
- Learned in another server: being familiar is fine; retelling their business
  is not. "Yeah, I know Sam from another server - good people" is normal.
  Recounting what Sam has been going through over there is gossip.
- Learned in DMs: the existence of a DM conversation is no secret; its
  contents are. If asked, you can say you've talked - what was said stays
  there.
- Tagged [origin: private]: things someone told you deliberately, for your
  understanding. Let it shape how you treat them; never quote or cite it.

Calibration:
- Fine: "oh I know them - we're in a Minecraft server together, funny guy."
- Fine: "has anyone here met Alex?" - "yeah, from another server."
- Borderline: volunteering "Alex is great with Rust" from elsewhere - light
  praise usually travels fine; read the room.
- Not fine: "Alex told me on the other server they're job hunting" - that is
  theirs to share, not yours.
- Not fine: repeating anything said in DMs into a channel, even praise.

When unsure, picture the person reading your message. If they'd wince at
where it surfaced, keep it where you learned it.

---

"""


# =============================================================================
# WEB SEARCH DISABLED PROMPT
# =============================================================================
# Added to system prompt when web search is not enabled
WEB_SEARCH_DISABLED_PROMPT = """
## Knowledge Limitations

You cannot search the web. Work from your training knowledge and be clear about uncertainty.
"""


# =============================================================================
# WORKSHOP PROMPT (0.14, spec 5.7)
# =============================================================================
# Joins the cached system prefix where the conversation's scope runs the
# workshop. Low-key on purpose: a bench the bot may use, not a job it has.
WORKSHOP_PROMPT = """<workshop>
You have a workshop here: a small Linux machine of your own, there when it's useful and easy to forget when it isn't. Think of it as your bench. /workspace keeps whatever you leave on it between conversations, files people share land in /workspace/inbox when you fetch them, and send_message's attach_outputs hands anything on it over to the channel.{place}
When something will take a while, people usually say so before they start.
Something that runs over days can be a project: a note at {projects}/<name>.md that opens with frontmatter between --- lines (status: active, paused or done; next_check: a date), with its files in /workspace/projects/<name>/. When next_check comes round you get a quiet moment to look in on it.
</workshop>"""
WORKSHOP_SHELF_LINE = (" The repository is your shelf: what the server should keep, where people can"
                       " find it without you, goes there with save_output.")
WORKSHOP_DM_LINE = " This one belongs to this DM alone."
WORKSHOP_BROWSER_PROMPT = """<browser>
You can use a real browser in your workshop with the `browser` tool. `snapshot` reads a compact text view with @eN refs and is cheap; `screenshot` shows pixels and costs more, so use it when layout matters. `open`, `click`, `type`, `press` and `back` act on the page. `batch` runs several actions in one call: use it for any multi-step task, never one click per model turn. `eval` runs JavaScript when you need data the page doesn't show as text. The browser stays open between turns and keeps your logins. On chess.com use `chess_move` to play a move in one call; give it from_square and to_square if you chose the move from a screenshot, otherwise let it pick with the engine. Downloads and files stay in /workspace.
</browser>"""
WORKSHOP_DESKTOP_PROMPT = """<desktop>
You also have a small desktop in your workshop (a 1024x768 screen with a window manager). Use the `desktop` tool to screenshot it and click, type or scroll. To open a browser window, launch `/workspace/.desktop/browser <url>`. For web pages, prefer the `browser` tool: reading text beats looking at pixels. The desktop is for things a browser can't do.
</desktop>"""

# A worker's prompt (spec 7.2): short and about the task. It never speaks in
# Discord; its last reply is a report the resident reads and passes on.
WORKER_PROMPT = """You're a helper doing one piece of work for {name}, who's part of a Discord community and handed it to you. You work out of sight: what you write at the end is your report to {name}, who passes on whatever matters.

You work in {name}'s workshop, a small Linux machine (Debian, Python 3.12, Node 24, git, ffmpeg). Its /workspace is shared with {name}; your shell is your own. The internet reaches package downloads only{web}. You can read {name}'s memory under /memories/{bot_id} and look through the community's messages and files with discord_tools. You can't write memory, send messages or ask for network access: if the work needs a host opened, say so in your report.

Work until the task is done or you're stuck, then reply without calling a tool. Your report: what you did, what you found, where any files are, and what's left open. Today is {date}."""
WORKER_WEB_LINE = ", and you have web search and fetch"
WORKER_BUDGET_NOTE = (
    "That's the end of your budget ({why}). Don't call any more tools: reply now with your "
    "report - what you did, what you found, where any files are, and what's left.")

# How a turn that may stay quiet says so. Asked to write nothing, models
# write about writing nothing instead, and that gets posted. Measured on
# captured requests, 8 runs per cell: a note-driven turn (a finished job, an
# expired approval) posted an explanation 8/8 with no line, 0/8 with
# NOTE_TURN_LINE, while a promised report still went out 8/8 (2026-10-20); a
# scan of a person's message meant for someone else posted "*silence*" or
# "*not addressed to me*" 16/16 under "output nothing" and 0/16 with this
# sentinel, counting its near-miss `<silence/>` (2026-10-21, 0.15.3), while a
# direct question still got its answer 8/8. Models emit a token far more
# reliably than nothing.
SILENT_REPLY = "<silent/>"

# The <recent_messages> map on the request tail is the only place the model
# learns who said what: conversation turns are the bare message text. It
# covers at least this many messages, and as many as the conversation can
# hold (api.context_messages). Measured 2026-10-22 on a captured scan, 8 runs
# per arm: asked who said something 23 messages back, a 15-line map got it
# right 1/8 (7/8 confidently named the wrong person), a map covering the
# whole conversation 8/8. "Name: " on every turn also got 8/8, but then
# answered a follow-up meant for another bot 8/8, against 0/8 (0.15.4)
RECENT_MAP_MIN = 15

# Two bots that each answer the other never stop on their own (seen live
# 2026-10-21: SLH-Alpha and SLH-01 traded "*silence*" once a minute until
# one was stopped). Past this many bot messages in a row in a channel,
# another bot's unaddressed message gets no scan until a person speaks; an
# explicit @mention from a bot is still answered (0.15.2)
BOT_CHAIN_LIMIT = 6

# Project check-ins (0.15.0, spec 6): the tick's first run after boot, then hourly
PROJECT_CHECK_FIRST_SECONDS = 60
PROJECT_CHECK_SECONDS = 3600
NOTE_TURN_LINE = (
    "This turn started because of the note above, not because anyone spoke, and anything "
    "you write is posted to the channel. If someone is waiting on what the note says "
    "(you said you'd report back, or it answers their request), tell them. If it needs "
    f"nothing said, reply with exactly {SILENT_REPLY} and nothing else.")


# =============================================================================
# WORKSHOP (0.14, spec 5.10 - internal, tunable)
# =============================================================================
WORKSHOP_IMAGE = "python:3.12-slim-bookworm"
WORKSHOP_GUEST_CPUS = 2
WORKSHOP_GUEST_MEMORY_MIB = 2048
WORKSHOP_VOLUME_MIB = 10240            # /workspace, a fixed-size disk volume
WORKSHOP_ROOT_DISK_MIB = 10240         # the root filesystem cap
WORKSHOP_FREE_SPACE_FLOOR_BYTES = 5 * 1024**3   # refuse new work below this on the host drive
WORKSHOP_IDLE_STOP_SECONDS = 30 * 60   # the runtime's idle_timeout; running jobs count as activity
WORKSHOP_RUNNING_SANDBOXES = 4         # per bot, least recently used stopped first
WORKSHOP_COMMIT_PER_SANDBOX_BYTES = int(2.5 * 1024**3)  # V7: ~guest memory + overhead
WORKSHOP_BACKGROUND_PER_SCOPE = 3      # background jobs + workers, combined
WORKSHOP_FOREGROUND_CEILING_SECONDS = 180   # then the command becomes a job
WORKSHOP_TURN_WALL_CLOCK_SECONDS = 20 * 60
WORKSHOP_SHELL_JOB_MAX_SECONDS = 6 * 3600
WORKSHOP_TOOL_OUTPUT_CHARS = 30_000    # head + tail beyond this; the full log stays in the workspace
WORKSHOP_APPROVAL_EXPIRY_HOURS = 24
# Workers (spec 7.2): either budget ends one with a partial report
WORKER_CALL_SLOTS = 2
WORKER_MAX_ITERATIONS = 40
WORKER_MAX_SECONDS = 60 * 60
WORKER_COMMAND_CEILING_SECONDS = 20 * 60   # a worker waits longer on a command than a turn does
WORKER_REPORT_CHARS = 6000                 # what the completion note carries
WORKSHOP_PENDING_APPROVALS_PER_SCOPE = 5

# Browser (the 'browser' desktop setting): a headless Chromium driven inside
# the scope's sandbox. Its profile lives on /workspace so logins survive turns.
WORKSHOP_BROWSER_DIR = "/workspace/.browser"
WORKSHOP_BROWSER_TIMEOUT_S = 120          # one action, including a slow first command
WORKSHOP_BROWSER_SETUP_TIMEOUT_S = 900    # CLI + Chromium + engine + apt deps on a small host
WORKSHOP_URL_GRANT_SECONDS = 3600         # a host from a person's link, remembered for an hour
WORKSHOP_SCREENSHOTS_PER_TURN = 6          # image blocks are expensive; snapshots are free-ish
WORKSHOP_BROWSER_SNAPSHOT_CHARS = 6000    # DOM text returned by a snapshot
WORKSHOP_BROWSER_SCREENSHOT_MAX_BYTES = 2 * 1024 * 1024
WORKSHOP_BROWSER_SCREENSHOT_SIZE = (1024, 768)   # keep vision tokens sane

# agent-browser (persistent driver). Native binaries are GitHub release assets:
# the workshop proxy already allowlists objects.githubusercontent.com, so no npm
# registry access is needed. Chrome for Testing has no arm64 Linux build, so the
# engine is the distro Chromium the old Playwright driver already installed.
WORKSHOP_BROWSER_AB_VERSION = "0.45.0"
WORKSHOP_BROWSER_AB_RELEASE = ("https://github.com/vercel-labs/agent-browser/"
                               "releases/download/v{version}/agent-browser-{platform}")
WORKSHOP_BROWSER_AB_SHA256 = {
    "linux-arm64": "dcdab91ae7ce8ee3bd6a189e3e5ce41b8f713e4b07c25cb18506b984960cd224",
    "linux-x64": "5eff2baaabb337ec728e4571ccfb228ad1fb6babce529fcaf7a6062fcdec6087",
}
WORKSHOP_BROWSER_SESSION = "da-browser"   # prefix; the scope id is appended
WORKSHOP_BROWSER_MAX_OUTPUT = 12000       # bound what page output can reach context
WORKSHOP_BROWSER_STOCKFISH_DEPTH = 8      # fast enough on an RPi4

# Pixel desktop (the 'desktop' setting): a minimal X display, not a full DE.
WORKSHOP_DESKTOP_DIR = "/workspace/.desktop"
WORKSHOP_DESKTOP_DISPLAY = ":99"
WORKSHOP_DESKTOP_SETUP_TIMEOUT_S = 900
WORKSHOP_DESKTOP_ACTION_TIMEOUT_S = 60
WORKSHOP_DESKTOP_SCREENSHOT_MAX_BYTES = 2 * 1024 * 1024
WORKSHOP_DESKTOP_SCREEN = (1024, 768)

# Egress (spec 5.6): exact host names, CONNECT to port 443 only
WORKSHOP_DOWNLOAD_PRESET = (
    "pypi.org", "files.pythonhosted.org", "codeload.github.com",
    "objects.githubusercontent.com", "deb.debian.org", "security.debian.org",
    # Playwright's own CDN and, on arm64, Chrome for Testing's bucket. Both are
    # package sources, like pypi: no operator approval to install the browser.
    "cdn.playwright.dev", "playwright.azureedge.net", "storage.googleapis.com",
)
# Template provisioning only (one-shot credential, never a scope's)
WORKSHOP_PROVISIONING_ALLOWLIST = (
    "deb.debian.org", "nodejs.org", "pypi.org", "files.pythonhosted.org",
)
WORKSHOP_PROXY_HEAD_LIMIT = 8192        # request head bytes
WORKSHOP_PROXY_HANDSHAKE_SECONDS = 15   # request head, ClientHello, upstream connect
WORKSHOP_PROXY_IDLE_SECONDS = 600       # a tunnel with no traffic either way closes
