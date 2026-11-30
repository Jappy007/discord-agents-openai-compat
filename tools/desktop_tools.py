"""The `desktop` tool (phase 2): a minimal X display inside the scope's
sandbox. Xvfb + Openbox + xdotool + scrot, no full desktop environment — that
is what fits on an RPi4. Chromium from phase 1 is the main app; the bot can
launch any other lightweight app with a shell command.

The X server and VNC bind inside the sandbox only. The model sees the screen
through screenshots (image blocks) and acts with mouse/keyboard commands.
"""
import base64
import json

from core.internal_constants import (
    WORKSHOP_DESKTOP_ACTION_TIMEOUT_S,
    WORKSHOP_DESKTOP_DIR,
    WORKSHOP_DESKTOP_SCREENSHOT_MAX_BYTES,
    WORKSHOP_DESKTOP_SETUP_TIMEOUT_S,
    WORKSHOP_SCREENSHOTS_PER_TURN,
)
from core.workshop.backend import SandboxUnavailable
from core.workshop.service import WorkshopUnavailable

PIXEL_ACTIONS = ("screenshot", "click", "type", "key", "scroll", "move", "launch", "wait")


def take_shot(budget) -> bool:
    """Consume one image from a per-turn budget (a mutable [remaining] list)."""
    if budget is None:
        return True
    if budget[0] <= 0:
        return False
    budget[0] -= 1
    return True


def shot_budget_message() -> str:
    return (f"You've used this turn's screenshot budget ({WORKSHOP_SCREENSHOTS_PER_TURN}). "
            "Use text snapshots or finish the turn.")


def desktop_enabled(config) -> bool:
    """Any desktop layer on (browser or pixel)."""
    return getattr(getattr(config, "workshop", None), "desktop", "off") in ("browser", "desktop")


def desktop_pixel_enabled(config) -> bool:
    return getattr(getattr(config, "workshop", None), "desktop", "off") == "desktop"


def get_desktop_tool(vision: bool = True) -> dict:
    """Screenshots need an image-capable endpoint; the other actions don't."""
    actions = list(PIXEL_ACTIONS) if vision else [a for a in PIXEL_ACTIONS if a != "screenshot"]
    return {
        "name": "desktop",
        "description": (
            "Use the small desktop in your workshop: a 1024x768 screen with a "
            "window manager, Chromium, a terminal and a file manager. Take a "
            "screenshot to see it, then click, type, press keys or scroll. "
            "Prefer the `browser` tool for web pages - it reads text directly "
            "and is much cheaper than pixels."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": actions},
                "x": {"type": "integer", "description": "For click/move/scroll: X pixel."},
                "y": {"type": "integer", "description": "For click/move/scroll: Y pixel."},
                "button": {"type": "string",
                           "description": "For click: left (default), middle or right."},
                "text": {"type": "string", "description": "For type/launch: text or command."},
                "key": {"type": "string",
                        "description": "For key: an xdotool key, e.g. Return or ctrl+c."},
                "direction": {"type": "string", "enum": ["up", "down"],
                              "description": "For scroll: which way."},
                "amount": {"type": "integer", "description": "For scroll: number of steps."},
                "seconds": {"type": "number", "description": "For wait: seconds."},
            },
            "required": ["action"],
        },
    }


SETUP_SCRIPT = r"""#!/bin/bash
set -e
apt-get update -q >/dev/null
apt-get install -y -q --no-install-recommends \
  xvfb openbox x11vnc xdotool scrot xterm procps chromium fonts-liberation >/dev/null
apt-get clean && rm -rf /var/lib/apt/lists/*
mkdir -p /workspace/.desktop
cat > /workspace/.desktop/browser <<'EOF'
#!/bin/bash
exec chromium --no-sandbox --disable-dev-shm-usage "$@"
EOF
chmod +x /workspace/.desktop/browser
touch /etc/.da-desktop-ready
touch /workspace/.desktop/ready
echo 'desktop ready'
"""

START_SCRIPT = r"""#!/bin/bash
export DISPLAY=:99
pgrep -x Xvfb >/dev/null || nohup Xvfb :99 -screen 0 1024x768x16 -nolisten tcp >/dev/null 2>&1 &
sleep 1
pgrep -x openbox >/dev/null || nohup openbox >/dev/null 2>&1 &
pgrep -x x11vnc >/dev/null || nohup x11vnc -localhost -rfbport 5900 -forever -shared -nopw >/dev/null 2>&1 &
echo started
"""

# Same file-RPC shape as the browser driver: one action per command, result
# written to a file the host reads back. No network listener for the model.
DRIVER_SCRIPT = r'''import json, os, pathlib, subprocess, time

BASE = pathlib.Path("/workspace/.desktop")
RESULT = BASE / "result.json"
SHOT = BASE / "screenshot.png"
ENV = {**os.environ, "DISPLAY": ":99"}


def sh(cmd, timeout=20):
    r = subprocess.run(cmd, shell=True, env=ENV, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip()[-500:] or f"exit {r.returncode}")
    return r.stdout.strip()


def quote(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


def call(a):
    action = a["action"]
    if action == "screenshot":
        sh(f"scrot -o {SHOT}")
        return "screenshot saved"
    if action == "click":
        x, y = int(a["x"]), int(a["y"])
        button = {"left": 1, "middle": 2, "right": 3}.get(a.get("button", "left"), 1)
        sh(f"xdotool mousemove {x} {y} click {button}")
        return f"clicked {a.get('button', 'left')} at {x},{y}"
    if action == "move":
        x, y = int(a["x"]), int(a["y"])
        sh(f"xdotool mousemove {x} {y}")
        return f"moved to {x},{y}"
    if action == "type":
        sh(f"xdotool type --clearmodifiers --delay 1 {quote(a.get('text') or '')}")
        return "typed"
    if action == "key":
        key = a.get("key") or ""
        if not key:
            raise ValueError("key needs a key")
        sh(f"xdotool key --clearmodifiers {quote(key)}")
        return f"pressed {key}"
    if action == "scroll":
        x, y = int(a["x"]), int(a["y"])
        button = 4 if a.get("direction", "down") == "up" else 5
        n = max(1, min(20, int(a.get("amount") or 3)))
        sh(f"xdotool mousemove {x} {y} click --repeat {n} --delay 100 {button}")
        return f"scrolled {a.get('direction', 'down')} at {x},{y}"
    if action == "launch":
        cmd = a.get("text") or ""
        if not cmd:
            raise ValueError("launch needs a command")
        sh(f"nohup bash -c {quote(cmd)} >/dev/null 2>&1 &")
        time.sleep(1)
        return f"launched: {cmd}"
    if action == "wait":
        time.sleep(max(0.0, min(30.0, float(a.get("seconds") or 1))))
        return "waited"
    raise ValueError(f"unknown action {action!r}")


def main():
    a = json.loads((BASE / "action.json").read_text())
    out = {"ok": False}
    try:
        detail = call(a)
        out = {"ok": True, "text": detail, "screenshot": a["action"] == "screenshot"}
    except Exception as e:
        out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    RESULT.write_text(json.dumps(out))


main()
'''


async def run_desktop(workshop, tool_input: dict, *, server_id, channel_id,
                      parent_id=None, is_thread=False, vision: bool = True,
                      screenshot_budget=None) -> dict | str:
    action = (tool_input.get("action") or "").strip()
    if action not in PIXEL_ACTIONS:
        return f"Error: desktop action must be one of {', '.join(PIXEL_ACTIONS)}."
    if action == "screenshot" and not vision:
        return "Screenshots are off for this model (api.vision: false); use `browser` snapshot instead."
    if action == "screenshot" and not take_shot(screenshot_budget):
        return shot_budget_message()
    scope = workshop.scope_for_turn(server_id, channel_id, parent_id=parent_id,
                                    is_thread=is_thread)
    name = await workshop.sandbox(scope)
    log = ""
    try:
        for path, script in (("setup.sh", SETUP_SCRIPT), ("start.sh", START_SCRIPT),
                             ("driver.py", DRIVER_SCRIPT)):
            await workshop.backend.write_file(name, f"{WORKSHOP_DESKTOP_DIR}/{path}",
                                              script.encode())
        await workshop.backend.write_file(name, f"{WORKSHOP_DESKTOP_DIR}/action.json",
                                          json.dumps(tool_input).encode())
        ready = (await workshop.backend.exists(name, "/etc/.da-desktop-ready")
                 and await workshop.backend.exists(name, f"{WORKSHOP_DESKTOP_DIR}/ready"))
        provisioned = not ready
        if provisioned:
            result = await workshop.run_command(
                scope, f"resident:desktop:{channel_id}",
                f"bash {WORKSHOP_DESKTOP_DIR}/setup.sh",
                home_server_id=server_id, home_channel_id=channel_id,
                timeout_s=WORKSHOP_DESKTOP_SETUP_TIMEOUT_S,
                ceiling_s=WORKSHOP_DESKTOP_SETUP_TIMEOUT_S)
            log = result.text
            if "desktop ready" not in log:
                return "The desktop couldn't be set up here: " + log[-800:]
        result = await workshop.run_command(
            scope, f"resident:desktop:{channel_id}",
            f"bash {WORKSHOP_DESKTOP_DIR}/start.sh; "
            f"rm -f {WORKSHOP_DESKTOP_DIR}/result.json {WORKSHOP_DESKTOP_DIR}/screenshot.png; "
            f"python3 {WORKSHOP_DESKTOP_DIR}/driver.py",
            home_server_id=server_id, home_channel_id=channel_id,
            timeout_s=WORKSHOP_DESKTOP_ACTION_TIMEOUT_S,
            ceiling_s=WORKSHOP_DESKTOP_ACTION_TIMEOUT_S)
        log = result.text
        raw = await workshop.backend.read_file(name, f"{WORKSHOP_DESKTOP_DIR}/result.json",
                                               max_bytes=64 * 1024)
        outcome = json.loads(raw.decode("utf-8", errors="replace"))
    except WorkshopUnavailable as e:
        return f"The workshop isn't available: {e}."
    except SandboxUnavailable as e:
        return f"The workshop's machine isn't reachable right now ({e}); try again in a moment."
    except (FileNotFoundError, ValueError) as e:
        return f"The desktop didn't return a result ({e}): {log[-800:]}. Try bash instead."

    if not outcome.get("ok"):
        return f"The desktop couldn't do that: {outcome.get('error', 'unknown error')}."
    text = outcome.get("text") or ""
    if provisioned:
        text = "(the desktop was set up on this machine first)\n" + text
    if not outcome.get("screenshot"):
        return text
    try:
        image = await workshop.backend.read_file(
            name, f"{WORKSHOP_DESKTOP_DIR}/screenshot.png",
            max_bytes=WORKSHOP_DESKTOP_SCREENSHOT_MAX_BYTES)
    except (FileNotFoundError, ValueError):
        return text + "\n[screenshot wasn't written]"
    return {"text": text, "file_data": {"method": "base64",
                                        "media_type": "image/png",
                                        "data": base64.b64encode(image).decode()}}
