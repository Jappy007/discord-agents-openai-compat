"""Phase 1: browser tool gating, provenance grants and result shape."""
import base64
import json

import aiosqlite
import pytest

from core.config import BotConfig
from core.vaults import VaultEnforcer
from core.workshop.backends.fake import FakeBackend
from core.workshop.jobs import JobStore
from core.workshop.scopes import Scope
from core.workshop.service import Workshop
from core.workshop.state import WorkshopState
from tools.browser_tools import BROWSER_TOOL, desktop_enabled, run_browser, url_host


def make_config(**workshop):
    data = {"bot_id": "alpha", "name": "Alpha",
            "workshop": {"enabled": True, "default_setting": "container", **workshop}}
    return BotConfig._from_dict(data)


def test_desktop_config_parses_and_validates():
    assert make_config(desktop="browser").workshop.desktop == "browser"
    assert make_config(desktop=False).workshop.desktop == "off"
    assert make_config(desktop=True).workshop.desktop == "browser"
    assert make_config().workshop.desktop == "off"
    assert make_config(desktop="browser")._validate_workshop() == []
    bad = make_config(desktop="hovercraft")
    assert any("workshop.desktop" in e for e in bad._validate_workshop())


def test_desktop_enabled_needs_the_setting():
    assert not desktop_enabled(make_config())
    assert desktop_enabled(make_config(desktop="browser"))
    # Pixel desktop is phase 2; the setting isn't accepted yet.
    assert any("workshop.desktop" in e for e in make_config(desktop="desktop")._validate_workshop())


def test_browser_tool_schema_is_plain_json():
    assert BROWSER_TOOL["name"] == "browser"
    assert BROWSER_TOOL["input_schema"]["required"] == ["action"]
    assert "snapshot" in BROWSER_TOOL["input_schema"]["properties"]["action"]["enum"]


def test_url_host_only_accepts_public_names():
    assert url_host("https://Example.COM:8443/a?b=1") == "example.com"
    assert url_host("http://example.com.") == "example.com"
    assert url_host("https://127.0.0.1/x") is None
    assert url_host("http://[::1]/") is None
    assert url_host("ftp://example.com") is None
    assert url_host("https://localhost/x") is None
    assert url_host("not a url") is None


def scripted_runner(sb, argv, env):
    if argv[3:4] == ["da-preview"]:
        log_path, preview_path = argv[4], argv[5]
        data = sb.files.get(log_path, b"")
        sb.write(preview_path, str(len(data)).encode() + b"\n" + data)
        return 0, 0.0
    command = argv[-1]
    log = argv[5]
    if "setup.sh" in command:
        sb.write(log, b"browser ready\n")
        sb.write("/etc/.da-browser-ready", b"1")
        sb.write("/workspace/.browser/ready", b"1")
    elif "driver.py" in command:
        sb.write(log, b"done\n")
        action = json.loads(sb.files["/workspace/.browser/action.json"])
        sb.write("/workspace/.browser/result.json", json.dumps({
            "ok": True, "text": "URL: https://example.com\nTitle: Example\nopened",
            "screenshot": action["action"] == "screenshot",
        }).encode())
        sb.write("/workspace/.browser/screenshot.png", b"\x89PNG\r\n\x1a\n" + b"0" * 40)
    return 0, 0.0


@pytest.fixture
async def workshop(tmp_path):
    db = await aiosqlite.connect(str(tmp_path / "messages.db"))
    db.row_factory = aiosqlite.Row
    jobs = JobStore(db, "alpha")
    await jobs.create_schema()
    (tmp_path / "root").mkdir()
    ws = Workshop(
        config=make_config(desktop="browser"), bot_id="alpha", data_root=tmp_path / "root",
        backend=FakeBackend(scripted_runner), jobs=jobs, vaults=VaultEnforcer([]),
        state=WorkshopState(tmp_path / "workshop" / "state.json"))
    await ws.start()
    await ws._template_task
    try:
        yield ws
    finally:
        await ws.close()
        await db.close()


@pytest.mark.asyncio
async def test_bad_action_is_rejected_before_any_sandbox_work(workshop):
    result = await run_browser(workshop, {"action": "teleport"}, server_id="1", channel_id="2")
    assert "action must be one of" in result
    assert not workshop.backend.sandboxes


@pytest.mark.asyncio
async def test_open_grants_only_hosts_the_person_mentioned(workshop):
    scope = Scope("server", "1")
    url = "https://example.com/page"
    result = await run_browser(workshop, {"action": "open", "url": url},
                               server_id="1", channel_id="2", user_urls={url})
    assert "URL: https://example.com" in result
    assert "example.com" in workshop._live_grants(scope.key)

    # A URL the model invented gets no grant (the proxy will refuse it).
    result = await run_browser(workshop, {"action": "open", "url": "https://evil.test/x"},
                               server_id="1", channel_id="2", user_urls={url})
    assert "URL:" in result
    assert "evil.test" not in workshop._live_grants(scope.key)


@pytest.mark.asyncio
async def test_screenshot_returns_an_image_block(workshop):
    result = await run_browser(workshop, {"action": "screenshot"}, server_id="1", channel_id="2")
    assert isinstance(result, dict)
    assert result["file_data"]["media_type"] == "image/png"
    assert base64.b64decode(result["file_data"]["data"]).startswith(b"\x89PNG")
