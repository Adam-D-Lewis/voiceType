"""Tests for the version in the tray menu, in the log and from --version."""

import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from loguru import logger

import voicetype.__main__ as app
from voicetype import trayicon, version
from voicetype.app_context import AppContext
from voicetype.settings import Settings
from voicetype.state import AppState

INSTALLED = "0.5.1.dev13+gbf9cad243"


def git(repo, *args):
    identity = ["-c", "user.name=alice", "-c", "user.email=user@example.com"]
    return subprocess.run(
        ["git", *identity, "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(repo, text):
    """Commit a change to the repository's only file and return the short hash."""
    (repo / "file").write_text(text)
    git(repo, "add", "file")
    git(repo, "commit", "-q", "-m", text)
    return git(repo, "rev-parse", "--short", "HEAD")


@pytest.fixture(autouse=True)
def cleanup_sounddevice():
    """Replace the one in conftest.py, which restarts PortAudio: no sound is used here."""


@pytest.fixture(autouse=True)
def installed(monkeypatch, tmp_path):
    """Pretend VoiceType is installed in tmp_path, which isn't a git checkout."""
    monkeypatch.setattr(version, "REPO", tmp_path)
    monkeypatch.setattr(version, "__version__", INSTALLED)
    version.get_version_text.cache_clear()
    yield
    version.get_version_text.cache_clear()


@pytest.fixture
def checkout(tmp_path):
    git(tmp_path, "init", "-q")
    commit(tmp_path, "one")
    git(tmp_path, "tag", "v0.5.0")
    return tmp_path


def test_checkout_at_a_release(checkout):
    head = git(checkout, "rev-parse", "--short", "HEAD")
    assert version.get_version_text() == f"VoiceType 0.5.0 ({head})"


def test_checkout_after_a_release(checkout):
    head = commit(checkout, "two")
    assert version.get_version_text() == f"VoiceType 0.5.0 + 1 commit ({head})"
    version.get_version_text.cache_clear()
    head = commit(checkout, "three")
    assert version.get_version_text() == f"VoiceType 0.5.0 + 2 commits ({head})"


def test_checkout_with_local_changes(checkout):
    head = git(checkout, "rev-parse", "--short", "HEAD")
    (checkout / "file").write_text("edited")
    assert version.get_version_text() == f"VoiceType 0.5.0 ({head}, modified)"


def test_checkout_without_tags(checkout):
    git(checkout, "tag", "-d", "v0.5.0")
    head = git(checkout, "rev-parse", "--short", "HEAD")
    assert version.get_version_text() == f"VoiceType ({head})"


def test_pull_while_running_keeps_the_running_commit(checkout):
    running = version.get_version_text()
    commit(checkout, "pulled")
    assert version.get_version_text() == running


def test_checkout_without_git(checkout, monkeypatch):
    monkeypatch.setenv("PATH", "")
    assert version.get_version_text() == f"VoiceType {INSTALLED} (may be outdated)"


@pytest.mark.parametrize(
    "error",
    [subprocess.TimeoutExpired("git", 2), subprocess.CalledProcessError(128, "git")],
)
def test_checkout_where_git_fails(checkout, monkeypatch, error):
    monkeypatch.setattr(version.subprocess, "run", Mock(side_effect=error))
    assert version.get_version_text() == f"VoiceType {INSTALLED} (may be outdated)"


@pytest.mark.parametrize(
    "folder",
    [
        "dist/voicetype/_internal",  # the Windows build, before it's copied elsewhere
        ".venv/lib/python3.13/site-packages",
    ],
)
def test_installed_inside_another_repository(checkout, monkeypatch, folder):
    monkeypatch.setattr(version, "REPO", checkout / folder)
    run = Mock()
    monkeypatch.setattr(version.subprocess, "run", run)
    assert version.get_version_text() == f"VoiceType {INSTALLED}"
    run.assert_not_called()


def test_no_version_file(tmp_path):
    package = tmp_path / "voicetype"
    package.mkdir()
    for name in ("__init__.py", "version.py"):
        shutil.copy(Path(version.__file__).with_name(name), package)
    code = "from voicetype.version import get_version_text; print(get_version_text())"
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.stdout == "VoiceType unknown version\n", result.stderr


def test_menu_shows_the_version_as_plain_text():
    ctx = AppContext(state=AppState(), hotkey_listener=None)
    menu = trayicon._build_menu(ctx, MagicMock())
    line, restart, quit_ = list(menu)[-3:]
    assert line.text == f"VoiceType {INSTALLED}"
    assert not line.enabled
    assert [restart.text, quit_.text] == ["Restart", "Quit"]


@pytest.fixture
def settings(monkeypatch):
    load = Mock(return_value=Settings(pipelines=[]))
    monkeypatch.setattr(app, "load_settings", load)
    return load


def test_version_option_prints_and_exits(monkeypatch, capsys, settings):
    monkeypatch.setattr(sys, "argv", ["run-voicetype", "--version"])
    assert app.main() == 0
    assert capsys.readouterr().out == f"VoiceType {INSTALLED}\n"
    settings.assert_not_called()


def test_version_option_in_the_windows_build(monkeypatch, settings):
    """It has no console, so there is nowhere to print to."""
    monkeypatch.setattr(sys, "argv", ["voicetype.exe", "--version"])
    monkeypatch.setattr(sys, "stdout", None)
    assert app.main() == 0
    settings.assert_not_called()


def test_startup_logs_the_version(monkeypatch, tmp_path, settings):
    monkeypatch.setattr(sys, "argv", ["run-voicetype"])
    for name in ("initialize_telemetry", "shutdown_telemetry", "create_tray"):
        monkeypatch.setattr(app, name, Mock())
    monkeypatch.setattr(app, "configure_logging", lambda path: tmp_path / "log")
    lines = []
    handler = logger.add(lines.append, format="{message}")
    try:
        assert app.main() == 0
    finally:
        logger.remove(handler)
    assert f"Starting VoiceType {INSTALLED}\n" in lines
