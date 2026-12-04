"""Tool-loop caps are configurable from .env."""

import pytest

from core.reactive_engine import (
    MAX_TOOL_LOOP_ITERATIONS,
    WORKSHOP_TOOL_LOOP_ITERATIONS,
    WORKSHOP_TURN_WALL_CLOCK_SECONDS,
    _tool_loop_cap,
    _turn_wall_clock_seconds,
)


@pytest.fixture(autouse=True)
def clear_caps(monkeypatch):
    monkeypatch.delenv("MAX_TOOL_LOOP_ITERATIONS", raising=False)
    monkeypatch.delenv("WORKSHOP_TOOL_LOOP_ITERATIONS", raising=False)
    monkeypatch.delenv("TURN_WALL_CLOCK_SECONDS", raising=False)


def test_built_in_defaults():
    assert _tool_loop_cap(False) == MAX_TOOL_LOOP_ITERATIONS == 10
    assert _tool_loop_cap(True) == WORKSHOP_TOOL_LOOP_ITERATIONS == 25


def test_normal_cap_can_be_overridden(monkeypatch):
    monkeypatch.setenv("MAX_TOOL_LOOP_ITERATIONS", "3")

    assert _tool_loop_cap(False) == 3
    # Workshop turns keep their own cap.
    assert _tool_loop_cap(True) == 25


def test_workshop_cap_can_be_overridden(monkeypatch):
    monkeypatch.setenv("WORKSHOP_TOOL_LOOP_ITERATIONS", "40")

    assert _tool_loop_cap(True) == 40
    assert _tool_loop_cap(False) == 10


def test_invalid_value_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("MAX_TOOL_LOOP_ITERATIONS", "many")

    assert _tool_loop_cap(False) == 10


def test_zero_means_unlimited(monkeypatch):
    monkeypatch.setenv("MAX_TOOL_LOOP_ITERATIONS", "0")
    monkeypatch.setenv("WORKSHOP_TOOL_LOOP_ITERATIONS", "0")

    assert _tool_loop_cap(False) == 0
    assert _tool_loop_cap(True) == 0


def test_negative_value_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("MAX_TOOL_LOOP_ITERATIONS", "-1")

    assert _tool_loop_cap(False) == 10


def test_wall_clock_default_is_twenty_minutes():
    assert _turn_wall_clock_seconds() == WORKSHOP_TURN_WALL_CLOCK_SECONDS == 1200


def test_wall_clock_can_be_overridden(monkeypatch):
    monkeypatch.setenv("TURN_WALL_CLOCK_SECONDS", "30.5")

    assert _turn_wall_clock_seconds() == 30.5


def test_wall_clock_zero_disables_limit(monkeypatch):
    monkeypatch.setenv("TURN_WALL_CLOCK_SECONDS", "0")

    assert _turn_wall_clock_seconds() == 0


def test_wall_clock_invalid_or_negative_falls_back(monkeypatch):
    monkeypatch.setenv("TURN_WALL_CLOCK_SECONDS", "nope")
    assert _turn_wall_clock_seconds() == 1200

    monkeypatch.setenv("TURN_WALL_CLOCK_SECONDS", "-5")
    assert _turn_wall_clock_seconds() == 1200
