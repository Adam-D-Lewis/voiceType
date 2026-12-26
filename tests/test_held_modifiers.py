"""Tests for waiting until modifier keys are released before typing."""

import threading
import time
from unittest.mock import MagicMock

import pytest

from voicetype import held_modifiers
from voicetype.held_modifiers import hotkey_has_modifiers, wait_for_modifier_release
from voicetype.pipeline import HotkeyDispatcher
from voicetype.pipeline.context import PipelineContext
from voicetype.pipeline.stages import type_text as type_text_module
from voicetype.pipeline.stages.keyboard_backends import RemoteKeyboard
from voicetype.pipeline.trigger_events import HotkeyTriggerEvent

DELAY = 0.1


def set_held(monkeypatch, *states):
    """Make modifiers_held() return each state in turn, then repeat the last."""
    remaining = list(states)
    monkeypatch.setattr(
        held_modifiers,
        "modifiers_held",
        lambda: remaining.pop(0) if len(remaining) > 1 else remaining[0],
    )
    return remaining


def released(hotkey):
    event = HotkeyTriggerEvent(hotkey)
    event.signal_release()
    return event


def timed_wait(event, cancel=None):
    start = time.monotonic()
    wait_for_modifier_release(event, cancel or threading.Event(), DELAY)
    return time.monotonic() - start


@pytest.mark.parametrize(
    "hotkey, expected",
    [
        ("<ctrl>+<alt>+<space>", True),
        ("<SHIFT>+a", True),
        ("<ctrl_l>+p", True),
        ("<cmd>+p", True),
        ("<insert>", False),
        ("<pause>", False),
        ("remote:main", False),
        (None, False),
    ],
)
def test_hotkey_has_modifiers(hotkey, expected):
    assert hotkey_has_modifiers(hotkey) is expected


def test_waits_while_modifiers_are_held(monkeypatch):
    remaining = set_held(monkeypatch, True, True, True, False)
    wait_for_modifier_release(released("<ctrl>+a"), threading.Event(), DELAY)
    assert remaining == [False]


def test_gives_up_on_a_stuck_modifier(monkeypatch):
    monkeypatch.setattr(held_modifiers, "MAX_WAIT_S", 0.05)
    set_held(monkeypatch, True)
    assert 0.05 <= timed_wait(released("<ctrl>+a")) < 1


def test_cancelling_ends_the_wait(monkeypatch):
    set_held(monkeypatch, True)
    cancel = threading.Event()
    cancel.set()
    assert timed_wait(released("<ctrl>+a"), cancel) < 1


def test_unknown_state_waits_out_the_delay(monkeypatch):
    set_held(monkeypatch, None)
    event = released("<ctrl>+<alt>+<space>")
    wait_for_modifier_release(event, threading.Event(), DELAY)
    assert time.monotonic() - event.release_time >= DELAY * 0.9


def test_unknown_state_counts_time_since_release(monkeypatch):
    """Slow transcription already gave the user time, so don't add more."""
    set_held(monkeypatch, None)
    event = released("<ctrl>+a")
    event.release_time -= 10
    assert timed_wait(event) < DELAY / 2


@pytest.mark.parametrize(
    "event", [released("<insert>"), HotkeyTriggerEvent("<ctrl>+a"), None]
)
def test_unknown_state_without_a_released_modifier_does_not_wait(monkeypatch, event):
    set_held(monkeypatch, None)
    assert timed_wait(event) < DELAY / 2


def test_state_is_unknown_on_wayland(monkeypatch):
    monkeypatch.setattr(held_modifiers.sys, "platform", "linux")
    monkeypatch.setattr("voicetype.platform_detection.is_x11", lambda: False)
    assert held_modifiers.modifiers_held() is None


def test_state_is_unknown_if_reading_it_fails(monkeypatch):
    def fail():
        raise OSError("no display")

    monkeypatch.setattr(held_modifiers.sys, "platform", "linux")
    monkeypatch.setattr("voicetype.platform_detection.is_x11", lambda: True)
    monkeypatch.setattr(held_modifiers, "_x11_modifiers_held", fail)
    assert held_modifiers.modifiers_held() is None


def test_dispatcher_records_the_hotkey():
    manager = MagicMock()
    HotkeyDispatcher(manager)._on_press("<ctrl>+a")
    assert manager.trigger_pipeline.call_args.args[1].hotkey == "<ctrl>+a"


class TestTypeText:
    def run(self, monkeypatch, backend, on_wait=lambda cancel: None, config=None):
        calls = []
        backend.type_text = lambda text: calls.append(text)

        def wait(event, cancel, release_delay):
            calls.append(("wait", release_delay))
            on_wait(cancel)

        monkeypatch.setattr(
            type_text_module, "create_keyboard_backend", lambda **kw: backend
        )
        monkeypatch.setattr(type_text_module, "wait_for_modifier_release", wait)
        context = PipelineContext(config={}, icon_controller=MagicMock())
        type_text_module.TypeText(config or {}).execute("hi", context)
        return calls

    def test_waits_before_typing(self, monkeypatch):
        assert self.run(monkeypatch, MagicMock()) == [("wait", 0.1), "hi"]

    def test_delay_is_configurable(self, monkeypatch):
        config = {"modifier_release_delay": 0.3}
        calls = self.run(monkeypatch, MagicMock(), config=config)
        assert calls == [("wait", 0.3), "hi"]

    def test_cancelled_while_waiting(self, monkeypatch):
        calls = self.run(monkeypatch, MagicMock(), lambda cancel: cancel.set())
        assert calls == [("wait", 0.1)]

    def test_remote_typing_does_not_wait(self, monkeypatch):
        backend = RemoteKeyboard.__new__(RemoteKeyboard)
        assert self.run(monkeypatch, backend) == ["hi"]
