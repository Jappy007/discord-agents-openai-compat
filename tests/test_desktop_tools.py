"""Phase 2: minimal pixel desktop — gating, result shape, vision opt-out."""
import base64
import json

import aiosqlite
import pytest

from core.config import BotConfig
from core.vaults import VaultEnforcer
from core.workshop.backends.fake import FakeBackend
from core.workshop.jobs import JobStore
from core.workshop.service import Workshop
from core.workshop.state import WorkshopState
from tools.desktop_tools import (desktop_enabled, desktop_pixel_enabled,
                                 get_desktop_tool, run_desktop)


def make_config(**workshop):
    data = {"bot_id": "alpha", "name": "Alpha",
            "workshop": {"enabled": True, "default_setting": "container", **workshop}}
    return BotConfig._from_dict(data)


def test_desktop_mode_is_valid_and_opt_in():
    assert not desktop_enabled(make_config())
    assert desktop_enabled(make_config(desktop="browser"))
    assert desktop_enabled(make_config(desktop="desktop"))
    assert desktop_pixel_enabled(make_config(desktop="desktop"))
    assert not desktop_pixel_enabled(make_config(desktop="browser"))
    assert make_config(desktop="desktop")._validate_workshop() == []


def test_vision_flag_is_configurable():
    assert make_config().api.vision is True
    assert BotConfig._from_dict({"bot_id": "a", "name": "A",
                                 "api": {"vision": False}}).api.vision is False


def test_screenshot_action_hidden_without_vision():
    with_vision = get_desktop_tool(True)["input_schema"]["properties"]["action"]["enum"]
    without = get_desktop_tool(False)["input_schema"]["properties"]["action"]["enum"]
    assert "screenshot" in with_vision
    assert "screenshot" not in without
    assert "click" in without


def scripted_runner(sb, argv, env):
    if argv[3:4] == ["da-preview"]:
        log_path, preview_path = argv[4], argv[5]
        data = sb.files.get(log_path, b"")
        sb.write(preview_path, str(len(data)).encode() + b"\n" + data)
        return 0, 0.0
    command = argv[-1]
    log = argv[5]
    if "setup.sh" in command:
        sb.write(log, b"desktop ready\n")
        sb.write("/etc/.da-desktop-ready", b"1")
        sb.write("/workspace/.desktop/ready", b"1")
    elif "driver.py" in command:
        sb.write(log, b"done\n")
        action = json.loads(sb.files["/workspace/.desktop/action.json"])
        shot = action["action"] == "screenshot"
        sb.write("/workspace/.desktop/result.json", json.dumps({
            "ok": True, "text": f"clicked left at {action.get('x')},{action.get('y')}" if not shot
            else "screenshot saved",
            "screenshot": shot,
        }).encode())
        if shot:
            sb.write("/workspace/.desktop/screenshot.png", b"\x89PNG\r\n\x1a\n" + b"1" * 32)
    return 0, 0.0


@pytest.fixture
async def workshop(tmp_path):
    db = await aiosqlite.connect(str(tmp_path / "messages.db"))
    db.row_factory = aiosqlite.Row
    jobs = JobStore(db, "alpha")
    await jobs.create_schema()
    (tmp_path / "root").mkdir()
    ws = Workshop(
        config=make_config(desktop="desktop"), bot_id="alpha", data_root=tmp_path / "root",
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
    result = await run_desktop(workshop, {"action": "teleport"}, server_id="1", channel_id="2")
    assert "action must be one of" in result
    assert not workshop.backend.sandboxes


@pytest.mark.asyncio
async def test_click_passes_coordinates_to_the_driver(workshop):
    result = await run_desktop(workshop, {"action": "click", "x": 42, "y": 17},
                               server_id="1", channel_id="2")
    assert "clicked left at 42,17" in result


@pytest.mark.asyncio
async def test_screenshot_returns_an_image_block(workshop):
    result = await run_desktop(workshop, {"action": "screenshot"}, server_id="1", channel_id="2")
    assert isinstance(result, dict)
    assert result["file_data"]["media_type"] == "image/png"
    assert base64.b64decode(result["file_data"]["data"]).startswith(b"\x89PNG")


@pytest.mark.asyncio
async def test_vision_off_refuses_screenshots(workshop):
    result = await run_desktop(workshop, {"action": "screenshot"}, server_id="1",
                               channel_id="2", vision=False)
    assert "api.vision" in result


@pytest.mark.asyncio
async def test_screenshot_budget_is_enforced(workshop):
    budget = [1]
    first = await run_desktop(workshop, {"action": "screenshot"}, server_id="1",
                              channel_id="2", screenshot_budget=budget)
    assert isinstance(first, dict)
    assert budget == [0]
    second = await run_desktop(workshop, {"action": "screenshot"}, server_id="1",
                               channel_id="2", screenshot_budget=budget)
    assert "screenshot budget" in second
