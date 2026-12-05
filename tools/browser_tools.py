"""The `browser` tool: a real browser in the workshop, driven through
agent-browser's persistent daemon.

The CLI itself is short-lived. A background daemon keeps one Chromium alive
between turns, so an action costs a command round-trip rather than a cold
browser start. `snapshot` reads a compact accessibility tree with `@eN` refs;
`batch` runs a whole sequence in one call, which is what makes a live chess game
possible — one model decision per move instead of one per click.
"""
import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import pathlib
import re
import weakref
from urllib.parse import urlparse

from core.internal_constants import (
    WORKSHOP_BROWSER_AB_RELEASE,
    WORKSHOP_BROWSER_AB_SHA256,
    WORKSHOP_BROWSER_AB_VERSION,
    WORKSHOP_BROWSER_DIR,
    WORKSHOP_BROWSER_MAX_OUTPUT,
    WORKSHOP_BROWSER_SCREENSHOT_MAX_BYTES,
    WORKSHOP_BROWSER_SNAPSHOT_CHARS,
    WORKSHOP_BROWSER_TIMEOUT_S,
    WORKSHOP_BROWSER_SETUP_TIMEOUT_S,
    WORKSHOP_BROWSER_SESSION,
)
from core.workshop.backend import SandboxUnavailable
from core.workshop.service import WorkshopUnavailable
from tools.desktop_tools import desktop_enabled, shot_budget_message, take_shot

ACTIONS = ("open", "navigate", "click", "type", "press", "snapshot",
           "screenshot", "back", "batch", "eval", "chess_move")

_SESSION_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")
_logger = logging.getLogger(__name__)

# One action at a time per scope: two concurrent first commands could spawn
# two daemons (and therefore two browsers) for the same session.
_BROWSER_LOCKS: dict[str, asyncio.Lock] = {}
_BROWSER_LIVE = weakref.WeakKeyDictionary()   # workshop -> scope key -> (scope, server, channel)


def _browser_lock(scope_key: str) -> asyncio.Lock:
    return _BROWSER_LOCKS.setdefault(scope_key, asyncio.Lock())


def _remember_browser(workshop, scope, server_id, channel_id) -> None:
    """Track scopes with a resident browser and register one teardown per
    workshop, so shutdown can close the daemon before the proxy goes away."""
    if not getattr(workshop, "_browser_cleanup_registered", False):
        workshop._browser_cleanup_registered = True
        workshop.register_cleanup(lambda: _close_browsers(workshop))
    _BROWSER_LIVE.setdefault(workshop, {})[scope.key] = (scope, server_id, channel_id)


async def _close_browsers(workshop) -> None:
    for key, (scope, server_id, channel_id) in list(_BROWSER_LIVE.get(workshop, {}).items()):
        try:
            name = await workshop.sandbox(scope)
            if not await workshop.backend.exists(name, f"{WORKSHOP_BROWSER_DIR}/agent-browser"):
                continue
            await workshop.run_command(
                scope, f"resident:browser:{scope.id}",
                f"{WORKSHOP_BROWSER_DIR}/agent-browser close --all >/dev/null 2>&1 || true",
                home_server_id=server_id, home_channel_id=channel_id,
                timeout_s=30, ceiling_s=30)
            _logger.info(f"closed the browser daemon for {key}")
        except Exception as exc:
            _logger.warning(f"couldn't close the browser for {key}: {exc}")


BROWSER_TOOL = {
    "name": "browser",
    "description": (
        "Use a real browser in your workshop. `snapshot` reads a compact text "
        "view with @eN refs and is cheap; `screenshot` shows pixels and costs "
        "more, so use it when layout matters. `batch` runs several actions in "
        "one call — use it for any multi-step task (especially chess.com moves). "
        "The browser stays open between turns and keeps your logins. Sites a "
        "person mentioned can be opened directly; other hosts need "
        "request_network_access first. Use `bash` for files and downloads."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS),
                       "description": "What to do in the browser."},
            "url": {"type": "string", "description": "For open/navigate: an https:// URL."},
            "selector": {"type": "string",
                         "description": "For click/type: a CSS selector, text=LABEL, "
                                        "role=button:NAME, or an @eN ref from the last snapshot."},
            "text": {"type": "string", "description": "For type: the text to enter."},
            "key": {"type": "string", "description": "For press: a key like Enter or Tab."},
            "commands": {"type": "array",
                         "description": "For batch: command strings or argv arrays, "
                                        "e.g. [\"snapshot -i\", [\"click\", \"@e3\"]]."},
            "script": {"type": "string", "description": "For eval: JavaScript to run on the page."},
            "from_square": {"type": "string", "description": "For chess_move: e.g. e2."},
            "to_square": {"type": "string", "description": "For chess_move: e.g. e4."},
            "promotion": {"type": "string",
                          "description": "For chess_move: q, r, b or n (optional)."},
            "depth": {"type": "integer",
                      "description": "For chess_move: Stockfish depth when no move is given."},
        },
        "required": ["action"],
    },
}


def url_host(url: str) -> str | None:
    try:
        parsed = urlparse((url or "").strip())
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not host:
        return None
    try:
        ipaddress.ip_address(host)   # exact hosts only; the proxy refuses IPs
        return None
    except ValueError:
        return host if "." in host else None


def browser_session(scope) -> str:
    """Stable agent-browser session per scope. Sessions own a daemon and a
    browser, so this is what keeps a game alive between Discord turns."""
    raw = f"{WORKSHOP_BROWSER_SESSION}-{scope.kind}-{scope.id}"
    return _SESSION_UNSAFE.sub("-", raw).strip("-")[:80] or WORKSHOP_BROWSER_SESSION


# Host-only: allowlist the chess host when someone names the game without a
# full URL. The proxy still enforces public IP, port 443 and SNI.
CHESS_HOSTS = frozenset(("chess.com", "www.chess.com"))


# One-time installation inside the scope. agent-browser ships native binaries
# as GitHub release assets, which the workshop's proxy already allows — no npm
# registry access is needed. Chrome for Testing has no arm64 Linux build, so the
# engine is the distro Chromium (already used by the old Playwright driver).
SETUP_SCRIPT = r"""#!/bin/bash
set -e
BASE=/workspace/.browser
mkdir -p "$BASE/browsers" "$BASE/profile" "$BASE/sockets"
AB="$BASE/agent-browser"
if [ ! -x "$AB" ]; then
  case "$(uname -m)" in
    aarch64|arm64) PLATFORM=linux-arm64 ;;
    x86_64|amd64)  PLATFORM=linux-x64 ;;
    *) echo "agent-browser has no binary for $(uname -m)" >&2; exit 1 ;;
  esac
  URL="RELEASE_URL"
  curl -fsSL "$URL" -o "$AB"
  chmod +x "$AB"
  case "$PLATFORM" in
    linux-arm64) SUM=SUMS_ARM64 ;;
    linux-x64)   SUM=SUMS_X64 ;;
  esac
  echo "$SUM  $AB" | sha256sum -c - >/dev/null
fi
if [ ! -x /usr/bin/chromium ] || ! command -v stockfish >/dev/null 2>&1; then
  apt-get update -q >/dev/null
  apt-get install -y -q --no-install-recommends chromium stockfish >/dev/null
fi
python3 -m pip install -q --no-cache-dir --disable-pip-version-check --root-user-action=ignore python-chess
cat > "$BASE/ab-config.json" <<'EOF'
{
  "executablePath": "/usr/bin/chromium",
  "args": "--no-sandbox,--disable-dev-shm-usage,--disable-gpu",
  "proxyBypass": "localhost,127.0.0.1,host.microsandbox.internal",
  "idleTimeout": "0",
  "maxOutput": MAX_OUTPUT,
  "contentBoundaries": true,
  "screenshotFormat": "png"
}
EOF
touch /etc/.da-browser-ready-v2
touch "$BASE/ready-v2"
echo 'browser ready'
"""


def setup_script() -> str:
    sums = WORKSHOP_BROWSER_AB_SHA256
    return (SETUP_SCRIPT
            .replace("RELEASE_URL", WORKSHOP_BROWSER_AB_RELEASE.format(
                version=WORKSHOP_BROWSER_AB_VERSION, platform="$PLATFORM"))
            .replace("MAX_OUTPUT", str(WORKSHOP_BROWSER_MAX_OUTPUT))
            .replace("SUMS_ARM64", sums.get("linux-arm64", ""))
            .replace("SUMS_X64", sums.get("linux-x64", "")))


# Written once into /workspace/.browser/driver.py. Each action is one short
# CLI call against the daemon; the result.json file-RPC shape is kept so the
# tool-result image path in reactive_engine needs no changes.
DRIVER_SCRIPT = r'''import json, os, pathlib, shlex, subprocess, traceback
from urllib.parse import urlparse

BASE = pathlib.Path("/workspace/.browser")
STATE = BASE / "state.json"
RESULT = BASE / "result.json"
SHOT = BASE / "screenshot.png"
AB = str(BASE / "agent-browser")
CONFIG = str(BASE / "ab-config.json")
PROFILE = str(BASE / "profile")
CHESS = str(BASE / "chess_move.py")


def parse_json(text):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = text.find(opener), text.rfind(closer)
        if i >= 0 and j > i:
            try:
                return json.loads(text[i:j + 1])
            except ValueError:
                continue
    return None


def field(obj, *names):
    if isinstance(obj, dict):
        for name in names:
            if isinstance(obj.get(name), str):
                return obj[name]
        for value in obj.values():
            got = field(value, *names)
            if got:
                return got
    elif isinstance(obj, list):
        for value in obj:
            got = field(value, *names)
            if got:
                return got
    return None


def find_box(obj):
    if isinstance(obj, dict):
        if all(k in obj for k in ("x", "y", "width", "height")):
            return obj
        for value in obj.values():
            got = find_box(value)
            if got:
                return got
    elif isinstance(obj, list):
        for value in obj:
            got = find_box(value)
            if got:
                return got
    return None


def base(action):
    return [AB, "--config", CONFIG, "--session",
            action.get("_session") or "da-browser-default",
            "--profile", PROFILE, "--json"]


def run(argv, stdin=None, timeout=60):
    # agent-browser's daemon is spawned by the first CLI call, so the proxy it
    # launches Chrome with comes from this environment. Use its explicit proxy
    # variable as well as the standard ones the workshop injects.
    env = os.environ.copy()
    if env.get("HTTPS_PROXY") and not env.get("AGENT_BROWSER_PROXY"):
        env["AGENT_BROWSER_PROXY"] = env["HTTPS_PROXY"]
    proc = subprocess.run(argv, input=stdin, capture_output=True, text=True,
                          timeout=timeout, env=env)
    data = parse_json(proc.stdout)
    raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    if data is None and not raw:
        raw = f"agent-browser exited {proc.returncode} without output"
    for result in (data, data.get("data") if isinstance(data, dict) else None):
        if isinstance(result, dict) and result.get("success") is False:
            raise RuntimeError(str(result.get("error") or result.get("message") or raw)[:400])
    return proc.returncode, data, raw


def as_text(data, raw, limit):
    if isinstance(data, str):
        return data[:limit]
    text = field(data, "text", "snapshot", "tree", "result", "output", "stdout",
                 "message", "url", "title", "value")
    if text is not None:
        return text[:limit]
    if data is None:
        return raw[:limit]
    return json.dumps(data, ensure_ascii=False)[:limit]


# Chess.com pulls in well over a hundred ad/tracker hosts on every load. On a
# small VM that turns one page view into a minute of network work and a wall of
# proxy log lines. Routes are installed before the first navigation of a fresh
# daemon; chess.com's own APIs, Cloudflare and login stay reachable.
AD_HOSTS = (
    "doubleclick.net", "googlesyndication.com", "adtrafficquality.google",
    "aditude.io", "rubiconproject.com", "criteo.com", "openx.net",
    "smartadserver.com", "pubmatic.com", "quantserve.com", "quantcount.com",
    "vidazoo.com", "btloader.com", "amazon-adsystem.com", "bidswitch.net",
    "adnxs.com", "casalemedia.com", "indexww.com", "3lift.com", "cootlogix.com",
    "adform.net", "stackadapt.com", "everesttech.net", "id5-sync.com",
    "sharethrough.com", "33across.com", "sentry.io", "disqus.com",
)


def ensure_routes(argv, session):
    marker = BASE / "routes-ready"
    try:
        if marker.read_text().strip() == session:
            return
    except OSError:
        pass
    run(argv + ["open"])   # launch at about:blank so routes precede navigation
    for host in AD_HOSTS:
        run(argv + ["network", "route", f"**/*{host}/**", "--abort"])
    marker.write_text(session)


BOARD_JS = r"""(() => {
  const b = document.querySelector('cg-board');
  const cls = (b ? b.className : '') + ' ' + (b && b.parentElement ? b.parentElement.className : '');
  const orientation = /orientation-black/.test(cls) ? 'black' : 'white';
  const sanRe = /^(?:O-O(?:-O)?|[KQRBN]?[a-h]?[1-8]?x?[a-h][1-8](?:=[QRBN])?[+#]?)$/;
  const sans = Array.from(document.querySelectorAll('move, .move, .move-node, [class*="move"], [data-san]'))
    .map(e => (e.getAttribute('data-san') || e.getAttribute('title') || e.innerText || '').trim())
    .filter(t => sanRe.test(t)).slice(0, 400);
  return JSON.stringify({orientation: orientation, sans: sans});
})()"""


def chess_move(action, argv, limit):
    box = None
    for selector in ("cg-board", "#board", ".board", "board"):
        code, data, raw = run(argv + ["get", "box", selector])
        box = find_box(data)
        if box:
            break
    if not box:
        raise RuntimeError("I can't find the chess board on the page")

    code, data, raw = run(argv + ["eval", BOARD_JS])
    state = data if isinstance(data, dict) else parse_json(as_text(data, raw, limit * 2))
    if isinstance(state, str):
        state = parse_json(state)
    if not isinstance(state, dict):
        state = {}

    supplied = {}
    if action.get("from_square") and action.get("to_square"):
        supplied = {"from": action["from_square"], "to": action["to_square"],
                    "promotion": action.get("promotion") or ""}

    payload = json.dumps({
        "sans": state.get("sans") or [],
        "orientation": state.get("orientation") or "white",
        "board": box,
        "move": supplied,
        "depth": action.get("depth") or 8,
    })
    proc = subprocess.run(["python3", CHESS], input=payload, capture_output=True,
                          text=True, timeout=30)
    plan = parse_json(proc.stdout)
    if not plan or not plan.get("ok"):
        raise RuntimeError((plan or {}).get("error") or proc.stderr or "chess_move failed")

    commands = [[str(part) for part in command] for command in plan["commands"]]
    code, data, raw = run(argv + ["batch", "--json", "--bail"],
                          stdin=json.dumps(commands))
    read = f"Read {len(state.get('sans') or [])} moves (orientation: {state.get('orientation') or 'white'}). "
    detail = read + plan["summary"] + "\n" + as_text(data, raw, limit)
    for warning in plan.get("warnings") or []:
        detail += "\nWarning: " + str(warning)
    return detail, False


def main():
    action = json.loads((BASE / "action.json").read_text())
    limit = int(action.get("_snapshot_chars", 6000)) * 2
    name = (action.get("action") or "").strip()
    argv = base(action)
    session = action.get("_session") or "da-browser-default"
    screenshot = False
    try:
        ensure_routes(argv, session)
        if name in ("open", "navigate"):
            url = (action.get("url") or "").strip()
            if urlparse(url).scheme not in ("http", "https"):
                raise ValueError("open/navigate needs an http(s) URL")
            prior = {}
            try:
                prior = json.loads(STATE.read_text()) if STATE.exists() else {}
            except ValueError:
                pass
            # `open` is idempotent: a model that repeats it gets a fresh look
            # at the page instead of a reload that restarts every ad request.
            # `navigate` is the explicit way to reload the same URL.
            already = name == "open" and str(prior.get("url") or "").rstrip("/") == url.rstrip("/")
            if not already:
                run(argv + ["open", url])
            code, data, raw = run(argv + ["snapshot", "-i"])
            lead = ("Already open — I did not reload: re-opening cannot change the page. "
                    "Act on what you see with `chess_move`, `click` or `batch`."
                    if already else "opened")
            detail = lead + "\n" + as_text(data, raw, limit)
        elif name == "snapshot":
            code, data, raw = run(argv + ["snapshot", "-i"])
            detail = as_text(data, raw, limit)
        elif name in ("click", "type"):
            sel = (action.get("selector") or "").strip()
            if not sel:
                raise ValueError(f"{name} needs a selector")
            text_value = action.get("text") or ""
            verb = "click" if name == "click" else "fill"
            if sel.startswith("text="):
                target = ["find", "text", sel[5:], verb]
                if name == "type":
                    target += ["--", text_value]
            elif sel.startswith("role="):
                role, _, label = sel[5:].partition(":")
                target = ["find", "role", role.strip(), verb]
                if label:
                    target += ["--name", label.strip()]
                if name == "type":
                    target += ["--", text_value]
            elif name == "type":
                target = ["fill", sel, "--", text_value]
            else:
                target = [verb, sel]
            run(argv + target)
            detail = "clicked" if name == "click" else "typed"
        elif name == "press":
            key = (action.get("key") or "").strip()
            if not key:
                raise ValueError("press needs a key")
            run(argv + ["press", key])
            detail = "pressed " + key
        elif name == "back":
            run(argv + ["back"])
            detail = "went back"
        elif name == "screenshot":
            run(argv + ["screenshot", str(SHOT)])
            screenshot = SHOT.exists()
            detail = "screenshot saved" if screenshot else "screenshot not written"
        elif name == "eval":
            code, data, raw = run(argv + ["eval", action.get("script") or ""])
            detail = as_text(data, raw, limit)
        elif name == "batch":
            commands = action.get("commands") or []
            normal = []
            for command in commands:
                normal.append(shlex.split(command) if isinstance(command, str)
                              else [str(part) for part in command])
            if not normal:
                raise ValueError("batch needs at least one command")
            code, data, raw = run(argv + ["batch", "--json", "--bail"],
                                  stdin=json.dumps(normal))
            detail = as_text(data, raw, limit)
        elif name == "chess_move":
            detail, screenshot = chess_move(action, argv, limit)
        else:
            raise ValueError(f"unknown action {name!r}")

        code, data, raw = run(argv + ["get", "url"])
        url = as_text(data, raw, 512).strip()
        code, data, raw = run(argv + ["get", "title"])
        title = as_text(data, raw, 512).strip()
        STATE.write_text(json.dumps({"url": url, "title": title}))
        RESULT.write_text(json.dumps({
            "ok": True,
            "text": f"URL: {url}\nTitle: {title}\n{detail}",
            "screenshot": screenshot,
        }))
    except Exception as exc:
        RESULT.write_text(json.dumps({
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "trace": traceback.format_exc(limit=2),
        }))


main()
'''


async def _run_browser_locked(workshop, tool_input: dict, *, server_id, channel_id,
                              parent_id=None, is_thread=False, user_urls=None,
                              screenshot_budget=None) -> dict | str:
    """Run one browser action while holding the scope's browser lock."""
    action = (tool_input.get("action") or "").strip()
    if action not in ACTIONS:
        return f"Error: browser action must be one of {', '.join(ACTIONS)}."
    if action == "screenshot" and not take_shot(screenshot_budget):
        return shot_budget_message()
    if action == "batch":
        commands = tool_input.get("commands")
        if not isinstance(commands, list) or not commands:
            return "Error: batch needs a non-empty `commands` array."
        for command in commands:
            if not (isinstance(command, str) or
                    (isinstance(command, list) and command and
                     all(isinstance(part, str) for part in command))):
                return "Error: each batch command must be a string or an array of strings."
    if action == "eval" and not isinstance(tool_input.get("script"), str):
        return "Error: eval needs a `script` string."

    scope = workshop.scope_for_turn(server_id, channel_id, parent_id=parent_id,
                                    is_thread=is_thread)
    _remember_browser(workshop, scope, server_id, channel_id)
    name = await workshop.sandbox(scope)

    # A host a person mentioned in this conversation gets a short-lived grant;
    # the proxy's public-IP and SNI checks still apply to every connection.
    url = (tool_input.get("url") or "").strip()
    mentioned = set(user_urls or ())
    if url in mentioned:
        host = url_host(url)
        if host:
            workshop.grant_hosts(scope.key, {host})
    text = (tool_input.get("text") or "").lower()
    if "chess.com" in text or any("chess.com" in str(u).lower() for u in mentioned):
        workshop.grant_hosts(scope.key, CHESS_HOSTS)

    chess_source = pathlib.Path(__file__).with_name("chess_move.py")
    try:
        chess_code = chess_source.read_text()
    except OSError as exc:
        return f"The chess helper is missing from this install: {exc}."

    try:
        await workshop.backend.write_file(name, f"{WORKSHOP_BROWSER_DIR}/setup.sh",
                                          setup_script().encode())
        await workshop.backend.write_file(name, f"{WORKSHOP_BROWSER_DIR}/driver.py",
                                          DRIVER_SCRIPT.encode())
        await workshop.backend.write_file(name, f"{WORKSHOP_BROWSER_DIR}/chess_move.py",
                                          chess_code.encode())
        await workshop.backend.write_file(name, f"{WORKSHOP_BROWSER_DIR}/action.json",
                                          json.dumps({**tool_input,
                                                      "_session": browser_session(scope),
                                                      "_snapshot_chars": WORKSHOP_BROWSER_SNAPSHOT_CHARS}).encode())

        # The workshop retires every scope's proxy credential on startup. A
        # resident browser daemon from before that restart still sends the old
        # one, so its CONNECTs get "no valid credential" forever. Fingerprint
        # the user (never the password) in the persistent volume and close the
        # stale daemon before the next command spawns a fresh one.
        cred = workshop.state.credential(scope.key)
        fingerprint = hashlib.sha256(cred["user"].encode()).hexdigest()[:16]
        marker = f"{WORKSHOP_BROWSER_DIR}/session-credential"
        try:
            current = (await workshop.backend.read_file(name, marker, max_bytes=256)
                       ).decode("utf-8", "replace").strip()
        except (FileNotFoundError, ValueError):
            current = ""
        if current != fingerprint:
            if await workshop.backend.exists(name, f"{WORKSHOP_BROWSER_DIR}/agent-browser"):
                await workshop.run_command(
                    scope, f"resident:browser:{channel_id}",
                    f"{WORKSHOP_BROWSER_DIR}/agent-browser close --all >/dev/null 2>&1 || true",
                    home_server_id=server_id, home_channel_id=channel_id,
                    timeout_s=30, ceiling_s=30)
            await workshop.backend.write_file(name, marker, fingerprint.encode())
            # Routes belong to that daemon; make the next action reinstall them.
            await workshop.backend.write_file(name, f"{WORKSHOP_BROWSER_DIR}/routes-ready", b"")

        ready = (await workshop.backend.exists(name, "/etc/.da-browser-ready-v2")
                 and await workshop.backend.exists(name, f"{WORKSHOP_BROWSER_DIR}/ready-v2"))
        provisioned = not ready
        log = ""
        if provisioned:
            result = await workshop.run_command(
                scope, f"resident:browser:{channel_id}",
                f"bash {WORKSHOP_BROWSER_DIR}/setup.sh",
                home_server_id=server_id, home_channel_id=channel_id,
                timeout_s=WORKSHOP_BROWSER_SETUP_TIMEOUT_S,
                ceiling_s=WORKSHOP_BROWSER_SETUP_TIMEOUT_S)
            log = result.text
            if "browser ready" not in log:
                return "The browser couldn't be set up here: " + log[-800:]
        result = await workshop.run_command(
            scope, f"resident:browser:{channel_id}",
            f"rm -f {WORKSHOP_BROWSER_DIR}/result.json {WORKSHOP_BROWSER_DIR}/screenshot.png; "
            f"python3 {WORKSHOP_BROWSER_DIR}/driver.py",
            home_server_id=server_id, home_channel_id=channel_id,
            timeout_s=WORKSHOP_BROWSER_TIMEOUT_S,
            ceiling_s=WORKSHOP_BROWSER_TIMEOUT_S)
        log = result.text
        raw = await workshop.backend.read_file(
            name, f"{WORKSHOP_BROWSER_DIR}/result.json", max_bytes=64 * 1024)
        outcome = json.loads(raw.decode("utf-8", errors="replace"))
    except WorkshopUnavailable as e:
        return f"The workshop isn't available: {e}."
    except SandboxUnavailable as e:
        return f"The workshop's machine isn't reachable right now ({e}); try again in a moment."
    except (FileNotFoundError, ValueError) as e:
        return f"The browser didn't return a result ({e}): {log[-800:]}. Try bash instead."

    if not outcome.get("ok"):
        return f"The browser couldn't do that: {outcome.get('error', 'unknown error')}."
    text = outcome.get("text") or ""
    if provisioned:
        text = "(the browser was set up on this machine first)\n" + text
    if not outcome.get("screenshot"):
        return text[:WORKSHOP_BROWSER_SNAPSHOT_CHARS * 2]
    try:
        image = await workshop.backend.read_file(
            name, f"{WORKSHOP_BROWSER_DIR}/screenshot.png",
            max_bytes=WORKSHOP_BROWSER_SCREENSHOT_MAX_BYTES)
    except (FileNotFoundError, ValueError):
        return text + "\n[screenshot wasn't written]"
    return {"text": text, "file_data": {"method": "base64",
                                        "media_type": "image/png",
                                        "data": base64.b64encode(image).decode()}}


async def run_browser(workshop, tool_input: dict, *, server_id, channel_id,
                      parent_id=None, is_thread=False, user_urls=None,
                      screenshot_budget=None) -> dict | str:
    """Public entry point: validate cheaply, then serialize actions per scope
    so at most one browser daemon exists for a scope at any time."""
    action = (tool_input.get("action") or "").strip()
    if action not in ACTIONS:
        return f"Error: browser action must be one of {', '.join(ACTIONS)}."
    if action == "screenshot" and not take_shot(screenshot_budget):
        return shot_budget_message()
    if action == "batch":
        commands = tool_input.get("commands")
        if not isinstance(commands, list) or not commands:
            return "Error: batch needs a non-empty `commands` array."
        for command in commands:
            if not (isinstance(command, str) or
                    (isinstance(command, list) and command and
                     all(isinstance(part, str) for part in command))):
                return "Error: each batch command must be a string or an array of strings."
    if action == "eval" and not isinstance(tool_input.get("script"), str):
        return "Error: eval needs a `script` string."

    scope = workshop.scope_for_turn(server_id, channel_id, parent_id=parent_id,
                                    is_thread=is_thread)
    async with _browser_lock(scope.key):
        return await _run_browser_locked(
            workshop, tool_input, server_id=server_id, channel_id=channel_id,
            parent_id=parent_id, is_thread=is_thread, user_urls=user_urls,
            screenshot_budget=screenshot_budget)
