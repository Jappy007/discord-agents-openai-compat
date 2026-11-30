"""The `browser` tool (phase 1 of the desktop): a real headless Chromium inside
the scope's sandbox, driven by Playwright. The user-data-dir lives on
/workspace, so logins and cookies survive turns; each action is one command
in the workshop, with its own timeout and the scope's proxy credential.

A single tool with an `action` parameter keeps the tool list (and the cached
system prefix) small. DOM snapshots are the cheap default; screenshots are
explicit and returned as image blocks.
"""
import base64
import ipaddress
import json
from urllib.parse import urlparse

from core.internal_constants import (
    WORKSHOP_BROWSER_DIR,
    WORKSHOP_BROWSER_SCREENSHOT_MAX_BYTES,
    WORKSHOP_BROWSER_SETUP_TIMEOUT_S,
    WORKSHOP_BROWSER_SNAPSHOT_CHARS,
    WORKSHOP_BROWSER_TIMEOUT_S,
)
from core.workshop.backend import SandboxUnavailable
from core.workshop.service import WorkshopUnavailable
from tools.desktop_tools import desktop_enabled, shot_budget_message, take_shot

ACTIONS = ("open", "navigate", "click", "type", "press", "snapshot", "screenshot", "back")


BROWSER_TOOL = {
    "name": "browser",
    "description": (
        "Use a real web browser in your workshop. DOM snapshots are cheap; a "
        "screenshot shows pixels and costs more, so use it when layout matters. "
        "The browser keeps your logins between turns. Sites a person mentioned "
        "in the conversation can be opened directly; other hosts need "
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
                                        "or role=button:NAME."},
            "text": {"type": "string", "description": "For type: the text to enter."},
            "key": {"type": "string", "description": "For press: a key like Enter or Tab."},
        },
        "required": ["action"],
    },
}


# Runs on the host only to decide whether a URL a person mentioned may be
# opened without an operator approval. The proxy still checks it; this just
# avoids making the model ask for every host in a link someone posted.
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


SETUP_SCRIPT = r"""#!/bin/bash
set -e
mkdir -p /workspace/.browser/browsers
python3 -m pip install -q --no-cache-dir --disable-pip-version-check playwright
# In desktop mode apt already installed Chromium; don't download a second one.
if [ ! -x /usr/bin/chromium ]; then
  export PLAYWRIGHT_BROWSERS_PATH=/workspace/.browser/browsers
  python3 -m playwright install chromium
  python3 -m playwright install-deps chromium
fi
touch /etc/.da-browser-ready
touch /workspace/.browser/ready
echo 'browser ready'
"""

# Written once into /workspace/.browser/driver.py and run with the scope's
# proxy environment. Chromium is launched fresh per call: cold start costs a
# second or two on an RPi4, but there is no long-lived process to leak state
# across scopes, and a hung action is bounded by the command timeout.
DRIVER_SCRIPT = r'''import json, os, pathlib, sys, traceback
from urllib.parse import urlparse

BASE = pathlib.Path("/workspace/.browser")
STATE = BASE / "state.json"
RESULT = BASE / "result.json"
SHOT = BASE / "screenshot.png"


def proxy_kwargs():
    url = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not url:
        return None
    p = urlparse(url)
    kw = {"server": f"http://{p.hostname}:{p.port or 80}",
          "bypass": "localhost,127.0.0.1,host.microsandbox.internal"}
    if p.username:
        kw["username"] = p.username
    if p.password:
        kw["password"] = p.password
    return kw


def call(page, action, a):
    if action in ("open", "navigate"):
        url = (a.get("url") or "").strip()
        if urlparse(url).scheme not in ("http", "https"):
            raise ValueError("open/navigate needs an http(s) URL")
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        return "opened"
    if action in ("click", "type"):
        sel = (a.get("selector") or "").strip()
        if not sel:
            raise ValueError(f"{action} needs a selector")
        if sel.startswith("text="):
            loc = page.get_by_text(sel[5:], exact=False).first
        elif sel.startswith("role="):
            role, _, name = sel[5:].partition(":")
            loc = page.get_by_role(role.strip(), name=name.strip() if name else None).first
        else:
            loc = page.locator(sel).first
        if action == "click":
            loc.click(timeout=15000)
            return "clicked"
        loc.fill(a.get("text") or "", timeout=15000)
        return "typed"
    if action == "press":
        key = (a.get("key") or "").strip()
        if not key:
            raise ValueError("press needs a key")
        page.keyboard.press(key)
        return f"pressed {key}"
    if action == "back":
        page.go_back(wait_until="domcontentloaded", timeout=30000)
        return "went back"
    if action == "screenshot":
        page.screenshot(path=str(SHOT), full_page=False, type="png")
        return "screenshot saved"
    if action == "snapshot":
        return "snapshot"
    raise ValueError(f"unknown action {action!r}")


def main():
    a = json.loads((BASE / "action.json").read_text())
    action = a.get("action")
    state = json.loads(STATE.read_text()) if STATE.exists() else {"url": "about:blank"}
    out = {"ok": False}
    try:
        from playwright.sync_api import sync_playwright
        kw = {"executable_path": "/usr/bin/chromium"} if pathlib.Path("/usr/bin/chromium").exists() else {}
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(BASE / "profile"), headless=True, proxy=proxy_kwargs(),
                viewport={"width": 1024, "height": 768},
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"], **kw)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            detail = call(page, action, a)
            state["url"] = page.url
            try:
                state["title"] = page.title()
            except Exception:
                state["title"] = ""
            STATE.write_text(json.dumps(state))
            text = f"URL: {state['url']}\nTitle: {state.get('title', '')}\n{detail}"
            if action == "snapshot":
                body = page.locator("body")
                visible = body.inner_text(timeout=5000) if body.count() else "(no body)"
                text += "\n" + visible[:a.get("_snapshot_chars", 6000)]
            out = {"ok": True, "text": text, "screenshot": action == "screenshot"}
            ctx.close()
    except Exception as e:
        out = {"ok": False, "error": f"{type(e).__name__}: {e}",
               "trace": traceback.format_exc(limit=2)}
    RESULT.write_text(json.dumps(out))


main()
'''


async def run_browser(workshop, tool_input: dict, *, server_id, channel_id,
                      parent_id=None, is_thread=False, user_urls=None,
                      screenshot_budget=None) -> dict | str:
    """Run one browser action. Returns a structured dict for screenshots
    (reused by the tool-result image path) or plain text for everything else."""
    action = (tool_input.get("action") or "").strip()
    if action not in ACTIONS:
        return f"Error: browser action must be one of {', '.join(ACTIONS)}."
    if action == "screenshot" and not take_shot(screenshot_budget):
        return shot_budget_message()
    scope = workshop.scope_for_turn(server_id, channel_id, parent_id=parent_id,
                                    is_thread=is_thread)
    name = await workshop.sandbox(scope)

    # A host a person mentioned in this conversation gets a short-lived grant;
    # the proxy's public-IP and SNI checks still apply to every connection.
    url = (tool_input.get("url") or "").strip()
    if url and url in set(user_urls or ()):
        host = url_host(url)
        if host:
            workshop.grant_hosts(scope.key, {host})

    try:
        await workshop.backend.write_file(name, f"{WORKSHOP_BROWSER_DIR}/setup.sh",
                                          SETUP_SCRIPT.encode())
        await workshop.backend.write_file(name, f"{WORKSHOP_BROWSER_DIR}/driver.py",
                                          DRIVER_SCRIPT.encode())
        await workshop.backend.write_file(name, f"{WORKSHOP_BROWSER_DIR}/action.json",
                                          json.dumps({**tool_input,
                                                      "_snapshot_chars": WORKSHOP_BROWSER_SNAPSHOT_CHARS}).encode())
        ready = (await workshop.backend.exists(name, "/etc/.da-browser-ready")
                 and await workshop.backend.exists(name, f"{WORKSHOP_BROWSER_DIR}/ready"))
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
            f"PLAYWRIGHT_BROWSERS_PATH={WORKSHOP_BROWSER_DIR}/browsers "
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
        text = text[:WORKSHOP_BROWSER_SNAPSHOT_CHARS * 2]
        return text
    try:
        image = await workshop.backend.read_file(
            name, f"{WORKSHOP_BROWSER_DIR}/screenshot.png",
            max_bytes=WORKSHOP_BROWSER_SCREENSHOT_MAX_BYTES)
    except (FileNotFoundError, ValueError):
        return text + "\n[screenshot wasn't written]"
    return {"text": text, "file_data": {"method": "base64",
                                        "media_type": "image/png",
                                        "data": base64.b64encode(image).decode()}}
