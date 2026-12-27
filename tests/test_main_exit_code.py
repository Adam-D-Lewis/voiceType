"""Tests for the application's process exit code."""

from unittest.mock import MagicMock

import pytest

import voicetype.__main__ as app
from voicetype.settings import Settings


@pytest.fixture
def tray(monkeypatch, tmp_path):
    """Run main() with a fake tray, no pipelines, and no log file."""
    tray = MagicMock()
    monkeypatch.setattr(app.sys, "argv", ["voicetype"])
    monkeypatch.setattr(app, "load_settings", lambda path: Settings(pipelines=[]))
    monkeypatch.setattr(app, "configure_logging", lambda path: tmp_path / "log")
    monkeypatch.setattr(app, "create_tray", lambda ctx: tray)
    monkeypatch.setattr(app, "_build_menu", lambda ctx, icon: None)
    return tray


def test_normal_quit_returns_zero(tray):
    assert app.main() == 0


def test_ctrl_c_returns_zero(tray):
    tray.run.side_effect = KeyboardInterrupt
    assert app.main() == 0


@pytest.mark.parametrize("error", [RuntimeError, NotImplementedError])
def test_failure_returns_one(tray, error):
    tray.run.side_effect = error("Failed to setup GlobalShortcuts session")
    assert app.main() == 1
