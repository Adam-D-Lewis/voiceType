"""Tests for the Parakeet (onnx-asr) runtime of the Transcribe stage.

The model constructor is patched, so these run without downloading or loading
the real model.
"""

from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import soundfile as sf
from pydantic import ValidationError

import voicetype.pipeline.stages.transcribe as transcribe_mod
from voicetype.pipeline.stages.transcribe import (
    LocalSTTRuntime,
    ParakeetSTTRuntime,
    Transcribe,
    TranscribeConfig,
)


@pytest.fixture(autouse=True)
def clear_model_cache():
    """Reset the module-level cache and runtime override around each test."""
    transcribe_mod._MODEL_CACHE.clear()
    transcribe_mod._keep_loaded_override = None
    yield
    transcribe_mod._MODEL_CACHE.clear()
    transcribe_mod._keep_loaded_override = None


def write_wav(path, audio, sample_rate):
    sf.write(path, audio, sample_rate, subtype="PCM_16")
    return str(path)


class FakeParakeet:
    """Stands in for an onnx-asr model; records what it was asked to transcribe."""

    def __init__(self, text="  hello world "):
        self.text = text
        self.calls = []

    def recognize(self, audio, sample_rate):
        self.calls.append((audio, sample_rate))
        return self.text


class TestParakeetConfig:
    def test_defaults(self):
        runtime = ParakeetSTTRuntime()
        assert runtime.provider == "parakeet"
        assert runtime.model == "parakeet-tdt-0.6b-v3"
        assert runtime.num_threads is None
        assert runtime.keep_loaded is False

    def test_parsed_from_provider_name(self):
        config = TranscribeConfig(
            runtime={"provider": "parakeet", "num_threads": 4},
            fallback_runtimes=[{"provider": "local", "model": "tiny"}],
        )
        assert isinstance(config.runtime, ParakeetSTTRuntime)
        assert config.runtime.num_threads == 4
        assert isinstance(config.fallback_runtimes[0], LocalSTTRuntime)

    def test_rejects_unknown_model(self):
        with pytest.raises(ValidationError):
            ParakeetSTTRuntime(model="parakeet-tdt-0.6b-v1")

    def test_rejects_zero_threads(self):
        with pytest.raises(ValidationError):
            ParakeetSTTRuntime(num_threads=0)

    @pytest.mark.parametrize(
        "cpu_count, expected", [(32, 8), (16, 8), (4, 2), (1, 1), (None, 1)]
    )
    def test_default_threads(self, monkeypatch, cpu_count, expected):
        monkeypatch.setattr(transcribe_mod.os, "cpu_count", lambda: cpu_count)
        assert transcribe_mod._default_parakeet_threads() == expected


class TestLoadAudio:
    """Recordings are read as mono at a rate onnx-asr accepts, plus 0.5 s silence."""

    def test_supported_rate_kept_and_silence_appended(self, tmp_path):
        tone = 0.5 * np.sin(np.linspace(0, 100, 48_000)).astype(np.float32)
        path = write_wav(tmp_path / "a.wav", tone, 48_000)

        audio, rate = transcribe_mod._load_audio_for_parakeet(path)

        assert rate == 48_000
        assert audio.dtype == np.float32
        assert len(audio) == 48_000 + 24_000
        np.testing.assert_allclose(audio[:48_000], tone, atol=1e-3)
        assert not audio[48_000:].any()

    def test_stereo_mixed_to_mono(self, tmp_path):
        stereo = np.stack(
            [np.full(16_000, 0.5, np.float32), np.full(16_000, -0.25, np.float32)],
            axis=1,
        )
        path = write_wav(tmp_path / "s.wav", stereo, 16_000)

        audio, rate = transcribe_mod._load_audio_for_parakeet(path)

        assert rate == 16_000
        assert audio.ndim == 1
        np.testing.assert_allclose(audio[:16_000], 0.125, atol=1e-3)

    def test_high_rate_pooled_down(self, tmp_path):
        path = write_wav(tmp_path / "h.wav", np.zeros(96_000, np.float32), 96_000)

        audio, rate = transcribe_mod._load_audio_for_parakeet(path)

        assert rate == 48_000
        assert len(audio) == 48_000 + 24_000

    def test_unsupported_rate_resampled_to_16k(self, tmp_path):
        path = write_wav(tmp_path / "o.wav", np.zeros(12_345, np.float32), 12_345)

        audio, rate = transcribe_mod._load_audio_for_parakeet(path)

        assert rate == 16_000
        assert len(audio) == 16_000 + 8_000


class TestParakeetStage:
    def _cfg(self, **runtime):
        return {"runtime": {"provider": "parakeet", "num_threads": 2, **runtime}}

    def test_transcribes_with_preloaded_model(self, tmp_path):
        fake = FakeParakeet()
        path = write_wav(tmp_path / "r.wav", np.zeros(16_000, np.float32), 16_000)

        with patch.object(
            transcribe_mod, "_create_parakeet_model", return_value=fake
        ) as create:
            stage = Transcribe(config=self._cfg())
            assert stage._model_ready.wait(timeout=10)
            assert stage._preload_error is None
            text = stage.execute(path, MagicMock())

        assert text == "hello world"
        model, threads, models_dir = create.call_args.args
        assert (model, threads) == ("parakeet-tdt-0.6b-v3", 2)
        assert models_dir.endswith("models")
        ((audio, sample_rate),) = fake.calls
        assert sample_rate == 16_000
        assert len(audio) == 16_000 + 8_000  # trailing silence added

    def test_keep_loaded_reuses_model(self):
        with patch.object(
            transcribe_mod,
            "_create_parakeet_model",
            side_effect=lambda *a: FakeParakeet(),
        ) as create:
            s1 = Transcribe(config=self._cfg(keep_loaded=True))
            assert s1._model_ready.wait(timeout=10)
            s2 = Transcribe(config=self._cfg(keep_loaded=True))
            assert s2._model_ready.wait(timeout=10)
            s1.cleanup()

        assert create.call_count == 1
        assert s2._preloaded_model is next(iter(transcribe_mod._MODEL_CACHE.values()))
        assert list(transcribe_mod._MODEL_CACHE) == [
            ("parakeet", "parakeet-tdt-0.6b-v3", 2)
        ]

    def test_not_kept_loaded_by_default(self):
        with patch.object(
            transcribe_mod, "_create_parakeet_model", return_value=FakeParakeet()
        ):
            stage = Transcribe(config=self._cfg())
            assert stage._model_ready.wait(timeout=10)
            stage.cleanup()

        assert stage._preloaded_model is None
        assert transcribe_mod._MODEL_CACHE == {}

    def test_falls_back_to_whisper_when_parakeet_fails(self, tmp_path):
        path = write_wav(tmp_path / "r.wav", np.zeros(16_000, np.float32), 16_000)
        whisper = MagicMock()
        whisper.transcribe.return_value = ([MagicMock(text=" from whisper")], None)
        cfg = {
            "runtime": {"provider": "parakeet"},
            "fallback_runtimes": [{"provider": "local", "model": "tiny"}],
        }

        with (
            patch.object(
                transcribe_mod,
                "_create_parakeet_model",
                side_effect=RuntimeError("no model"),
            ),
            patch.object(transcribe_mod, "_create_whisper_model", return_value=whisper),
        ):
            stage = Transcribe(config=cfg)
            assert stage._model_ready.wait(timeout=10)
            text = stage.execute(path, MagicMock())

        assert text == "from whisper"


class TestCreateParakeetModel:
    """The model is loaded from the local cache first and downloaded only if missing."""

    def test_downloads_only_when_not_cached(self, tmp_path):
        from huggingface_hub.errors import LocalEntryNotFoundError

        def fake_snapshot(repo_id, **kwargs):
            if kwargs["local_files_only"]:
                raise LocalEntryNotFoundError("not cached")
            return "/models/parakeet"

        with (
            patch(
                "huggingface_hub.snapshot_download", side_effect=fake_snapshot
            ) as snapshot,
            patch("onnx_asr.load_model", return_value="model") as load,
        ):
            model = transcribe_mod._create_parakeet_model(
                "parakeet-tdt-0.6b-v3", 3, str(tmp_path)
            )

        assert model == "model"
        assert [c.kwargs["local_files_only"] for c in snapshot.call_args_list] == [
            True,
            False,
        ]
        for c in snapshot.call_args_list:
            assert c.args == ("istupakov/parakeet-tdt-0.6b-v3-onnx",)
            assert c.kwargs["cache_dir"] == str(tmp_path)
            assert c.kwargs["ignore_patterns"] == ["*int8*"]
        (load_call,) = load.call_args_list
        assert load_call.args == ("nemo-parakeet-tdt-0.6b-v3", "/models/parakeet")
        assert load_call.kwargs["providers"] == ["CPUExecutionProvider"]
        assert load_call.kwargs["sess_options"].intra_op_num_threads == 3

    def test_cached_model_loads_without_network(self, tmp_path):
        with (
            patch(
                "huggingface_hub.snapshot_download", return_value="/models/parakeet"
            ) as snapshot,
            patch("onnx_asr.load_model", return_value="model"),
        ):
            transcribe_mod._create_parakeet_model(
                "parakeet-tdt-0.6b-v3", 3, str(tmp_path)
            )

        assert [c.kwargs["local_files_only"] for c in snapshot.call_args_list] == [True]
