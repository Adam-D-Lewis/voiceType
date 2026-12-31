"""Tests for the RecordAudio stage and the PortAudio library it records with."""

import importlib
import sys
from pathlib import Path

import pytest

from voicetype import install
from voicetype.pipeline.stages import record_audio

linux_only = pytest.mark.skipif(
    sys.platform != "linux", reason="PortAudio comes with sounddevice elsewhere"
)


@pytest.mark.skipif(
    sys.platform != "linux" or not Path(sys.prefix, "conda-meta").is_dir(),
    reason="only applies to conda environments on Linux",
)
def test_environment_has_no_alsa_library():
    """PortAudio must use the system's ALSA to record from the default microphone.

    Conda's alsa-lib has no PipeWire plugin. If a dependency brings it into the
    environment, even the system's PortAudio loads it, can't open the "default"
    device, and records from the first sound card instead.
    """
    assert not list(Path(sys.prefix, "lib").glob("libasound.so*"))


@linux_only
def test_missing_portaudio_says_what_to_install(monkeypatch, tmp_path):
    error = "PortAudio library not found"
    (tmp_path / "sounddevice.py").write_text(f"raise OSError({error!r})")
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.delitem(sys.modules, "sounddevice")

    with pytest.raises(OSError, match=f"{error}(.|\\n)*apt install libportaudio2"):
        importlib.reload(record_audio)


@linux_only
def test_install_stops_if_portaudio_is_missing(monkeypatch, capsys):
    monkeypatch.setattr(install, "find_library", lambda name: None)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked first"))

    with pytest.raises(SystemExit) as exit_info:
        install.install_service()

    assert exit_info.value.code == 1
    assert "apt install libportaudio2" in capsys.readouterr().err
