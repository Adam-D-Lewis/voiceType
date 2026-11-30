"""Tests for the Parakeet runtime of the Transcribe stage.

Model constructors are patched, so these run without downloading or loading
the real models.
"""

from typing import get_args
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

V2 = "parakeet-tdt-0.6b-v2"
UNIFIED = "parakeet-unified-en-0.6b"
V3 = "parakeet-tdt-0.6b-v3"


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
    """Stands in for a loaded model; records what it was asked to transcribe."""

    def __init__(self, text="  hello world "):
        self.text = text
        self.calls = []

    def transcribe(self, audio, vocabulary):
        self.calls.append((audio, vocabulary))
        return self.text


class TestParakeetConfig:
    def test_defaults(self):
        runtime = ParakeetSTTRuntime()
        assert runtime.provider == "parakeet"
        assert runtime.model == V2
        assert runtime.backend == "cpu"
        assert runtime.vocabulary == []
        assert runtime.num_threads is None
        assert runtime.keep_loaded is False

    def test_every_model_name_has_a_download(self):
        names = set(get_args(transcribe_mod.ParakeetModelName))
        assert names == set(transcribe_mod.PARAKEET_MODELS)

    def test_parsed_from_provider_name(self):
        config = TranscribeConfig(
            runtime={"provider": "parakeet", "num_threads": 4, "vocabulary": ["Hex"]},
            fallback_runtimes=[{"provider": "local", "model": "tiny"}],
        )
        assert isinstance(config.runtime, ParakeetSTTRuntime)
        assert config.runtime.num_threads == 4
        assert config.runtime.vocabulary == ["Hex"]
        assert isinstance(config.fallback_runtimes[0], LocalSTTRuntime)

    @pytest.mark.parametrize("model", [UNIFIED, V3])
    def test_other_models_selectable(self, model):
        assert ParakeetSTTRuntime(model=model).model == model

    @pytest.mark.parametrize("model", [V2, UNIFIED])
    def test_gguf_models_accept_vocabulary_and_vulkan(self, model):
        runtime = ParakeetSTTRuntime(model=model, vocabulary=["Hex"], backend="vulkan")
        assert runtime.vocabulary == ["Hex"]

    def test_rejects_unknown_model(self):
        with pytest.raises(ValidationError):
            ParakeetSTTRuntime(model="parakeet-tdt-0.6b-v1")

    def test_rejects_zero_threads(self):
        with pytest.raises(ValidationError):
            ParakeetSTTRuntime(num_threads=0)

    @pytest.mark.parametrize(
        "options", [{"vocabulary": ["Hex"]}, {"backend": "vulkan"}]
    )
    def test_unified_only_options_rejected_for_v3(self, options):
        with pytest.raises(ValidationError, match="not supported by"):
            ParakeetSTTRuntime(model=V3, **options)

    @pytest.mark.parametrize(
        "cpu_count, expected", [(32, 8), (16, 8), (4, 2), (1, 1), (None, 1)]
    )
    def test_default_threads(self, monkeypatch, cpu_count, expected):
        monkeypatch.setattr(transcribe_mod.os, "cpu_count", lambda: cpu_count)
        assert transcribe_mod._default_parakeet_threads() == expected


class TestLoadAudio:
    """Recordings are read as 16 kHz mono float32, plus 0.5 s of silence."""

    def test_16k_kept_and_silence_appended(self, tmp_path):
        tone = 0.5 * np.sin(np.linspace(0, 100, 16_000)).astype(np.float32)
        path = write_wav(tmp_path / "a.wav", tone, 16_000)

        audio = transcribe_mod._load_audio_for_parakeet(path)

        assert audio.dtype == np.float32
        assert audio.flags["C_CONTIGUOUS"]
        assert len(audio) == 16_000 + 8_000
        np.testing.assert_allclose(audio[:16_000], tone, atol=1e-3)
        assert not audio[16_000:].any()

    def test_stereo_mixed_to_mono(self, tmp_path):
        stereo = np.stack(
            [np.full(16_000, 0.5, np.float32), np.full(16_000, -0.25, np.float32)],
            axis=1,
        )
        path = write_wav(tmp_path / "s.wav", stereo, 16_000)

        audio = transcribe_mod._load_audio_for_parakeet(path)

        assert audio.ndim == 1
        np.testing.assert_allclose(audio[:16_000], 0.125, atol=1e-3)

    @pytest.mark.parametrize("rate", [48_000, 44_100, 96_000, 12_345])
    def test_resampled_to_16k(self, tmp_path, rate):
        level = np.full(rate, 0.25, np.float32)  # one second
        path = write_wav(tmp_path / "r.wav", level, rate)

        audio = transcribe_mod._load_audio_for_parakeet(path)

        assert audio.dtype == np.float32
        assert abs(len(audio) - (16_000 + 8_000)) <= 1
        np.testing.assert_allclose(audio[4_000:12_000], 0.25, atol=1e-2)


class TestParakeetStage:
    def _cfg(self, **runtime):
        return {"runtime": {"provider": "parakeet", "num_threads": 2, **runtime}}

    def test_transcribes_with_preloaded_model(self, tmp_path):
        fake = FakeParakeet()
        path = write_wav(tmp_path / "r.wav", np.zeros(48_000, np.float32), 48_000)

        with patch.object(
            transcribe_mod, "_create_parakeet_model", return_value=fake
        ) as create:
            stage = Transcribe(config=self._cfg(vocabulary=["Hex", "OpenCode"]))
            assert stage._model_ready.wait(timeout=10)
            assert stage._preload_error is None
            text = stage.execute(path, MagicMock())

        assert text == "hello world"
        model, threads, models_dir, backend = create.call_args.args
        assert (model, threads, backend) == (V2, 2, "cpu")
        assert models_dir.endswith("models")
        ((audio, vocabulary),) = fake.calls
        assert len(audio) == 16_000 + 8_000  # resampled, trailing silence added
        assert vocabulary == ["Hex", "OpenCode"]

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
        assert list(transcribe_mod._MODEL_CACHE) == [("parakeet", V2, 2, "cpu")]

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


def not_cached_then(path):
    """A fake Hub download: missing from the local cache, then downloaded."""
    from huggingface_hub.errors import LocalEntryNotFoundError

    def download(*args, **kwargs):
        if kwargs["local_files_only"]:
            raise LocalEntryNotFoundError("not cached")
        return path

    return download


class TestCreateGgufModel:
    """Parakeet v2 and Unified load a pinned GGUF file through transcribe-cpp."""

    @pytest.mark.parametrize("model_name", [V2, UNIFIED])
    def test_downloads_pinned_file_only_when_not_cached(self, tmp_path, model_name):
        loaded = MagicMock()
        loaded.session.return_value.run.return_value = MagicMock(text="hi")
        with (
            patch(
                "huggingface_hub.hf_hub_download",
                side_effect=not_cached_then("/models/model.gguf"),
            ) as download,
            patch("transcribe_cpp.Model", return_value=loaded) as model_cls,
            patch("transcribe_cpp.set_log_callback"),
        ):
            model = transcribe_mod._create_parakeet_model(
                model_name, 3, str(tmp_path), "cpu"
            )
            text = model.transcribe(np.zeros(16_000, np.float32), ["Hex"])

        spec = transcribe_mod.PARAKEET_MODELS[model_name]
        assert [c.kwargs["local_files_only"] for c in download.call_args_list] == [
            True,
            False,
        ]
        for c in download.call_args_list:
            assert c.args == (spec.repo_id, spec.filename)
            assert c.kwargs["revision"] == spec.revision
            assert c.kwargs["cache_dir"] == str(tmp_path)
        model_cls.assert_called_once_with("/models/model.gguf", backend="cpu")
        loaded.session.assert_called_once_with(n_threads=3)
        assert text == "hi"
        run = loaded.session.return_value.run
        assert run.call_args.kwargs["vocabulary"] == ["Hex"]

    def test_empty_vocabulary_passed_as_none(self, tmp_path):
        loaded = MagicMock()
        with (
            patch("huggingface_hub.hf_hub_download", return_value="/m.gguf"),
            patch("transcribe_cpp.Model", return_value=loaded),
            patch("transcribe_cpp.set_log_callback"),
        ):
            model = transcribe_mod._create_parakeet_model(
                UNIFIED, 3, str(tmp_path), "vulkan"
            )
            model.transcribe(np.zeros(16_000, np.float32), [])

        assert loaded.session.return_value.run.call_args.kwargs["vocabulary"] is None


class TestCreateV3Model:
    """Parakeet v3 loads the full-precision ONNX export through onnx-asr."""

    def test_downloads_only_when_not_cached(self, tmp_path):
        onnx_model = MagicMock()
        onnx_model.recognize.return_value = "hi"
        with (
            patch(
                "huggingface_hub.snapshot_download",
                side_effect=not_cached_then("/models/parakeet"),
            ) as snapshot,
            patch("onnx_asr.load_model", return_value=onnx_model) as load,
        ):
            model = transcribe_mod._create_parakeet_model(V3, 3, str(tmp_path), "cpu")
            text = model.transcribe(np.zeros(16_000, np.float32), [])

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
        assert text == "hi"
        assert onnx_model.recognize.call_args.kwargs["sample_rate"] == 16_000

    def test_cached_model_loads_without_network(self, tmp_path):
        with (
            patch(
                "huggingface_hub.snapshot_download", return_value="/models/parakeet"
            ) as snapshot,
            patch("onnx_asr.load_model"),
        ):
            transcribe_mod._create_parakeet_model(V3, 3, str(tmp_path), "cpu")

        assert [c.kwargs["local_files_only"] for c in snapshot.call_args_list] == [True]
