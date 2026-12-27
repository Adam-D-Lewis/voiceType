"""Transcribe audio stage for pipeline execution.

This stage transcribes audio files to text using the configured STT provider
(local Whisper, local Parakeet, or LiteLLM API).
"""

import os
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Callable, Literal, Optional, Union

import numpy as np
import soundfile as sf
from loguru import logger
from pydantic import BaseModel, Field, model_validator
from pydub import AudioSegment
from pydub.exceptions import CouldntDecodeError, CouldntEncodeError

from voicetype.pipeline.context import PipelineContext
from voicetype.pipeline.stage_registry import STAGE_REGISTRY, PipelineStage
from voicetype.utils import get_app_data_dir


def get_bundled_model_path(model_name: str) -> Optional[Path]:
    """Get path to bundled Whisper model if it exists.

    Checks for a bundled model in the application's models directory.
    This is used when running from a PyInstaller bundle.

    Args:
        model_name: Name of the model (e.g., 'tiny', 'base', 'small')

    Returns:
        Path to the bundled model directory, or None if not found
    """
    # When running from PyInstaller bundle, sys._MEIPASS points to the temp dir
    if hasattr(sys, "_MEIPASS"):
        bundled_path = (
            Path(sys._MEIPASS) / "voicetype" / "models" / f"faster-whisper-{model_name}"
        )
        if bundled_path.exists():
            logger.debug(f"Found bundled model at {bundled_path}")
            return bundled_path

    # Also check relative to the voicetype package (for development)
    package_dir = Path(__file__).parent.parent.parent
    dev_path = package_dir / "models" / f"faster-whisper-{model_name}"
    if dev_path.exists():
        logger.debug(f"Found model at {dev_path}")
        return dev_path

    return None


class TranscriptionError(Exception):
    """Exception raised for transcription errors."""


def _cuda_synchronize():
    """Call cudaDeviceSynchronize to release leaked CUDA memory.

    CTranslate2 uses async CUDA operations during model loading. When the
    constructor fails (e.g. OOM), pending async ops hold partially-allocated
    memory. Synchronizing forces them to complete and clean up.
    """
    try:
        import ctypes

        libcudart = ctypes.CDLL("libcudart.so")
        libcudart.cudaDeviceSynchronize()
    except Exception:
        pass


# =============================================================================
# Resident model cache
# =============================================================================
#
# When a runtime is configured with ``keep_loaded=True`` the constructed model
# (a WhisperModel or a Parakeet model) is stored here, keyed by a tuple that
# starts with the engine name, and reused across pipeline runs instead of being
# reloaded (and freed) on every hotkey press. This avoids the multi-second
# reload that occurs when the GPU has idled into a low-power state. Access is
# guarded by a lock because the model is loaded from a background preload
# thread.
_MODEL_CACHE: dict[tuple, object] = {}
_MODEL_CACHE_LOCK = threading.Lock()


def _get_or_create_cached(key: tuple, create: Callable[[], object], keep_loaded: bool):
    """Return ``create()``, reusing a cached resident instance if enabled.

    When ``keep_loaded`` is False the model is constructed fresh on every call.
    When True, it is constructed once per ``key`` and reused for the lifetime of
    the process.
    """
    if not keep_loaded:
        return create()

    with _MODEL_CACHE_LOCK:
        model = _MODEL_CACHE.get(key)
        if model is None:
            model = create()
            _MODEL_CACHE[key] = model
        return model


def _create_whisper_model(
    model_path: str, device: str, compute_type: str, models_dir: str
):
    """Construct a faster-whisper WhisperModel, preferring the local cache.

    faster-whisper resolves a model given by name (e.g. "large-v3-turbo")
    through the HuggingFace Hub, which makes a network request on *every* load
    to validate the cached copy. If the Hub is slow or unreachable, that request
    blocks until it times out (~10s) before falling back to the local cache,
    adding a large, seemingly random delay to transcription. To avoid it we load
    with ``local_files_only=True`` first (no network when the model is already
    downloaded) and only reach the Hub if the model isn't present locally.
    """
    from faster_whisper import WhisperModel

    try:
        from huggingface_hub.errors import LocalEntryNotFoundError
    except ImportError:  # pragma: no cover - older huggingface_hub layout
        from huggingface_hub.utils import LocalEntryNotFoundError

    kwargs = dict(
        device=device,
        compute_type=compute_type,
        download_root=models_dir,
    )
    try:
        # Already downloaded: load straight from cache, no Hub round-trip.
        return WhisperModel(model_path, local_files_only=True, **kwargs)
    except LocalEntryNotFoundError:
        # Not cached locally (e.g. first run) -- allow the network download.
        logger.info(
            f"Model '{model_path}' not in local cache; "
            f"downloading from the HuggingFace Hub..."
        )
        return WhisperModel(model_path, local_files_only=False, **kwargs)


def _get_or_create_whisper_model(
    model_path: str,
    device: str,
    compute_type: str,
    models_dir: str,
    keep_loaded: bool,
):
    """Return a WhisperModel, reusing a cached resident instance if enabled.

    When ``keep_loaded`` is False the model is constructed fresh on every call
    (the historical behavior). When True, the model is loaded once per
    (model_path, device, compute_type) and reused for the lifetime of the
    process.
    """
    return _get_or_create_cached(
        ("whisper", model_path, device, compute_type),
        lambda: _create_whisper_model(model_path, device, compute_type, models_dir),
        keep_loaded,
    )


# =============================================================================
# Parakeet (NVIDIA Parakeet models, run on the CPU)
# =============================================================================
#
# Each model runs on the engine its best available build targets:
# - parakeet-tdt-0.6b-v2 and parakeet-unified-en-0.6b: transcribe-cpp (the
#   ggml engine Handy uses) with the GGUF builds Handy ships.
# - parakeet-tdt-0.6b-v3: onnx-asr (onnxruntime) with the full-precision ONNX
#   export.


@dataclass(frozen=True)
class _GgufModel:
    """A GGUF file for transcribe-cpp, pinned to a commit so it can't change."""

    repo_id: str
    filename: str
    revision: str


@dataclass(frozen=True)
class _OnnxAsrModel:
    """An ONNX export loaded by onnx-asr."""

    model_type: str
    repo_id: str


ParakeetModelName = Literal[
    "parakeet-tdt-0.6b-v2", "parakeet-unified-en-0.6b", "parakeet-tdt-0.6b-v3"
]

PARAKEET_MODELS: dict[str, Union[_GgufModel, _OnnxAsrModel]] = {
    "parakeet-tdt-0.6b-v2": _GgufModel(
        repo_id="handy-computer/parakeet-tdt-0.6b-v2-gguf",
        filename="parakeet-tdt-0.6b-v2-Q8_0.gguf",
        revision="07cee0616125a08ef619729bb47f40ef747e4bc4",
    ),
    "parakeet-unified-en-0.6b": _GgufModel(
        repo_id="handy-computer/parakeet-unified-en-0.6b-gguf",
        filename="parakeet-unified-en-0.6b-Q8_0.gguf",
        revision="7e948f21b7bdbac698d3318db9d350f1096f3b6c",
    ),
    "parakeet-tdt-0.6b-v3": _OnnxAsrModel(
        model_type="nemo-parakeet-tdt-0.6b-v3",
        repo_id="istupakov/parakeet-tdt-0.6b-v3-onnx",
    ),
}

_PARAKEET_SAMPLE_RATE = 16_000

# Parakeet v3 tends to add a stray word ("and", "but") to audio that stops
# right at the last word. This much appended silence prevents that.
_PARAKEET_TRAILING_SILENCE_S = 0.5


def _default_parakeet_threads() -> int:
    """About the number of physical cores (half the logical CPUs), capped at 8.

    onnxruntime's own default was 2-3x slower on short clips than 8 threads on
    a 16-core CPU, and threads beyond the physical cores only contend.
    """
    return max(1, min(8, (os.cpu_count() or 2) // 2))


class _OnnxAsrParakeet:
    """An onnx-asr model behind the common ``transcribe`` interface."""

    def __init__(self, model):
        self._model = model

    def transcribe(self, audio: np.ndarray, vocabulary: list[str]) -> str:
        return self._model.recognize(audio, sample_rate=_PARAKEET_SAMPLE_RATE)


class _TranscribeCppParakeet:
    """A transcribe-cpp model and session behind the common interface."""

    def __init__(self, model, session):
        self._model = model  # must outlive the session
        self._session = session

    def transcribe(self, audio: np.ndarray, vocabulary: list[str]) -> str:
        return self._session.run(audio, vocabulary=vocabulary or None).text


def _from_cache_or_hub(model: str, load: Callable[[bool], object]):
    """Call ``load(local_files_only)``: the local cache first, then the Hub.

    Like ``_create_whisper_model``, this avoids a Hub request when the model is
    already downloaded. The retry also completes an interrupted download.
    """
    try:
        return load(True)
    except FileNotFoundError:
        logger.info(
            f"Parakeet model '{model}' not in local cache; "
            f"downloading from the HuggingFace Hub (one time)..."
        )
        return load(False)


_transcribe_cpp_logs_routed = False


def _route_transcribe_cpp_logs(transcribe_cpp) -> None:
    """Send transcribe-cpp's native log lines to loguru (per-run detail at DEBUG)."""
    global _transcribe_cpp_logs_routed
    if _transcribe_cpp_logs_routed:
        return
    levels = {1: "DEBUG", 2: "WARNING", 3: "ERROR", 4: "TRACE"}
    transcribe_cpp.set_log_callback(
        lambda level, message: logger.log(
            levels.get(level, "DEBUG"), f"transcribe-cpp: {message.rstrip()}"
        )
    )
    _transcribe_cpp_logs_routed = True


def _create_parakeet_model(model: str, num_threads: int, models_dir: str, backend: str):
    """Load a Parakeet model, downloading it on first use."""
    spec = PARAKEET_MODELS[model]

    if isinstance(spec, _GgufModel):
        import transcribe_cpp
        from huggingface_hub import hf_hub_download

        _route_transcribe_cpp_logs(transcribe_cpp)

        def load(local_files_only: bool):
            path = hf_hub_download(
                spec.repo_id,
                spec.filename,
                revision=spec.revision,
                cache_dir=models_dir,
                local_files_only=local_files_only,
            )
            loaded = transcribe_cpp.Model(path, backend=backend)
            return _TranscribeCppParakeet(loaded, loaded.session(n_threads=num_threads))

        return _from_cache_or_hub(model, load)

    import onnx_asr
    import onnxruntime as rt
    from huggingface_hub import snapshot_download

    sess_options = rt.SessionOptions()
    sess_options.intra_op_num_threads = num_threads

    def load(local_files_only: bool):
        path = snapshot_download(
            spec.repo_id,
            cache_dir=models_dir,
            local_files_only=local_files_only,
            # The repo also has an int8 export, which returned empty text for
            # some clips in testing. Only the full-precision files are needed.
            ignore_patterns=["*int8*"],
        )
        return _OnnxAsrParakeet(
            onnx_asr.load_model(
                spec.model_type,
                path,
                sess_options=sess_options,
                providers=["CPUExecutionProvider"],
            )
        )

    return _from_cache_or_hub(model, load)


def _get_or_create_parakeet_model(
    model: str, num_threads: int, models_dir: str, backend: str, keep_loaded: bool
):
    """Return a Parakeet model, reusing a cached resident instance if enabled."""
    return _get_or_create_cached(
        ("parakeet", model, num_threads, backend),
        lambda: _create_parakeet_model(model, num_threads, models_dir, backend),
        keep_loaded,
    )


def _load_audio_for_parakeet(filename: str) -> np.ndarray:
    """Read a recording as 16 kHz mono float32, with trailing silence appended."""
    import soxr

    audio, sample_rate = sf.read(filename, dtype="float32", always_2d=True)
    audio = audio.mean(axis=1)
    if sample_rate != _PARAKEET_SAMPLE_RATE:
        audio = soxr.resample(audio, sample_rate, _PARAKEET_SAMPLE_RATE)
    silence = np.zeros(
        int(_PARAKEET_TRAILING_SILENCE_S * _PARAKEET_SAMPLE_RATE), np.float32
    )
    return np.ascontiguousarray(np.concatenate([audio, silence]), dtype=np.float32)


def clear_resident_models() -> None:
    """Evict all resident models from the cache and free their memory."""
    with _MODEL_CACHE_LOCK:
        had_models = bool(_MODEL_CACHE)
        _MODEL_CACHE.clear()
    if had_models:
        logger.info("Evicted resident model(s) from cache")
        import gc

        gc.collect()


# Runtime override for keep_loaded, controllable without a restart (e.g. from the
# tray menu). ``None`` means "follow each runtime's configured value"; once set to
# a bool it overrides the config for all local runtimes.
_keep_loaded_override: Optional[bool] = None
_keep_loaded_override_lock = threading.Lock()


def init_keep_loaded(enabled: bool) -> None:
    """Initialize the runtime keep_loaded state from config (no-op if already set)."""
    global _keep_loaded_override
    with _keep_loaded_override_lock:
        if _keep_loaded_override is None:
            _keep_loaded_override = enabled


def set_keep_loaded(enabled: bool) -> None:
    """Override keep_loaded at runtime. Disabling evicts any resident models."""
    global _keep_loaded_override
    with _keep_loaded_override_lock:
        _keep_loaded_override = enabled
    if not enabled:
        clear_resident_models()


def is_keep_loaded() -> bool:
    """Return the current effective keep_loaded state (False if uninitialized)."""
    with _keep_loaded_override_lock:
        return bool(_keep_loaded_override)


def _resolve_keep_loaded(config_value: bool) -> bool:
    """Resolve effective keep_loaded: the runtime override if set, else config."""
    with _keep_loaded_override_lock:
        if _keep_loaded_override is None:
            return config_value
        return _keep_loaded_override


# =============================================================================
# Runtime Models - Unified STT runtime configurations
# =============================================================================

FasterWhisperModels = Literal[
    "tiny", "base", "small", "medium", "large-v3", "large-v3-turbo"
]


class LocalSTTRuntime(BaseModel):
    """Configuration for local Whisper transcription runtime."""

    provider: Literal["local"] = "local"
    model: FasterWhisperModels = Field(
        default="tiny",
        description="Whisper model: tiny, base, small, medium, large-v3, large-v3-turbo",
    )
    device: Literal["cuda", "cpu"] = Field(
        default="cpu", description="Device for inference"
    )
    vocabulary: list[str] = Field(
        default_factory=list,
        description=(
            "Words and names the model should favor (e.g. product names). "
            "Passed to faster-whisper as hotwords, which go into Whisper's "
            "text prompt (about 220 tokens at most)."
        ),
    )
    keep_loaded: bool = Field(
        default=False,
        description=(
            "Keep the model resident in memory/VRAM between transcriptions instead "
            "of reloading it on every request. Eliminates per-request model load "
            "latency (which can be many seconds on a GPU that has idled into a "
            "low-power state) at the cost of holding the model's memory for the "
            "lifetime of the process."
        ),
    )


class ParakeetSTTRuntime(BaseModel):
    """Configuration for local Parakeet transcription (CPU by default)."""

    provider: Literal["parakeet"] = "parakeet"
    model: ParakeetModelName = Field(
        default="parakeet-tdt-0.6b-v2",
        description=(
            "Parakeet model: parakeet-tdt-0.6b-v2 (English, CC-BY-4.0), "
            "parakeet-unified-en-0.6b (English, NVIDIA Open Model License) or "
            "parakeet-tdt-0.6b-v3 (25 European languages, detected "
            "automatically, CC-BY-4.0)"
        ),
    )
    num_threads: Optional[int] = Field(
        default=None,
        ge=1,
        description=(
            "CPU threads for inference. Default: about the number of physical "
            "cores, capped at 8."
        ),
    )
    backend: Literal["cpu", "vulkan"] = Field(
        default="cpu",
        description=(
            "'cpu', or 'vulkan' to run on a GPU through its Vulkan driver. "
            "Not supported by parakeet-tdt-0.6b-v3."
        ),
    )
    vocabulary: list[str] = Field(
        default_factory=list,
        description=(
            "Words and names the model should favor, most important first "
            "(e.g. product names). Not supported by parakeet-tdt-0.6b-v3."
        ),
    )
    keep_loaded: bool = Field(
        default=False,
        description=(
            "Keep the model resident in memory between transcriptions instead "
            "of reloading it on every request (about 1.2 GB of RAM, or 2.8 GB "
            "for parakeet-tdt-0.6b-v3)."
        ),
    )

    @model_validator(mode="after")
    def _check_options_supported_by_model(self):
        if not isinstance(PARAKEET_MODELS[self.model], _GgufModel) and (
            self.vocabulary or self.backend != "cpu"
        ):
            raise ValueError(
                f"vocabulary and backend='vulkan' are not supported by "
                f"{self.model}; use parakeet-tdt-0.6b-v2 or "
                f"parakeet-unified-en-0.6b"
            )
        return self


class LiteLLMSTTRuntime(BaseModel):
    """Configuration for LiteLLM API transcription runtime."""

    provider: Literal["litellm"] = "litellm"
    model: str = Field(
        default="whisper-1",
        description="LiteLLM model identifier (e.g., whisper-1, azure/whisper)",
    )


# Discriminated union for runtime types
STTRuntime = Annotated[
    Union[LocalSTTRuntime, ParakeetSTTRuntime, LiteLLMSTTRuntime],
    Field(discriminator="provider"),
]

# Runtimes that run a model in this process (preloaded, optionally kept loaded).
_IN_PROCESS_RUNTIMES = (LocalSTTRuntime, ParakeetSTTRuntime)


# =============================================================================
# Stage Configuration
# =============================================================================


class TranscribeConfig(BaseModel):
    """Configuration for the Transcribe stage with fallback support."""

    # Primary runtime (required)
    runtime: STTRuntime = Field(
        default_factory=LocalSTTRuntime,
        description="Primary STT runtime configuration",
    )

    # Fallback runtimes (optional)
    fallback_runtimes: list[STTRuntime] = Field(
        default_factory=list,
        description="Fallback runtimes to try if primary fails",
    )

    # Shared settings
    language: str = Field(
        default="en",
        description=(
            "Language code for transcription (e.g., en, es, fr). The parakeet "
            "provider ignores this: Parakeet v2 and Unified are English-only "
            "and Parakeet v3 detects the language itself."
        ),
    )
    audio_format: str = Field(
        default="wav",
        description="Audio format for processing",
    )
    download_root: Optional[str] = Field(
        default=None,
        description="Directory for model downloads (local and parakeet providers)",
    )


@STAGE_REGISTRY.register
class Transcribe(PipelineStage[Optional[str], Optional[str]]):
    """Transcribe audio file to text.

    Transcribes the audio file to text using the configured STT runtime.
    Supports fallback runtimes - if the primary runtime fails, each fallback
    is tried in order until one succeeds.

    If input is None (e.g., recording was too short), returns None.

    Type signature: PipelineStage[Optional[str], Optional[str]]
    - Input: Optional[str] (filepath to audio file or None)
    - Output: Optional[str] (transcribed text or None)

    Config parameters:
    - runtime: Primary STT runtime (LocalSTTRuntime, ParakeetSTTRuntime or
      LiteLLMSTTRuntime)
    - fallback_runtimes: List of fallback runtimes to try if primary fails
    - language: Language code for transcription
    - audio_format: Audio format for processing
    - download_root: Directory for model downloads (local and parakeet providers)
    """

    required_resources = set()  # No exclusive resources needed

    def __init__(self, config: dict):
        """Initialize the transcribe stage.

        If the primary runtime runs a model in-process (Whisper or Parakeet),
        starts loading it in a background thread so it can complete during
        earlier pipeline stages (e.g. while the user is recording audio).

        Args:
            config: Stage-specific configuration dict

        Raises:
            ValueError: If config validation fails
        """
        self.cfg = TranscribeConfig(**config)
        # Keep audio_format accessible for compatibility
        self.audio_format = self.cfg.audio_format

        # Background model preload for local runtime
        self._preloaded_model = None
        self._model_ready = threading.Event()
        self._preload_error = None

        if isinstance(self.cfg.runtime, _IN_PROCESS_RUNTIMES):
            self._preload_thread = threading.Thread(
                target=self._preload_model,
                name="model-preload",
                daemon=True,
            )
            self._preload_thread.start()
        else:
            self._preload_thread = None
            self._model_ready.set()

    def _load_model(self, runtime: Union[LocalSTTRuntime, ParakeetSTTRuntime]):
        """Load (or fetch the resident copy of) an in-process runtime's model."""
        models_dir = self.cfg.download_root or str(get_app_data_dir() / "models")
        keep_loaded = _resolve_keep_loaded(runtime.keep_loaded)
        desc = self._get_runtime_description(runtime)
        if keep_loaded:
            logger.info(f"Loading resident model {desc} (kept between requests)...")
        else:
            logger.info(f"Loading model {desc}...")

        if isinstance(runtime, ParakeetSTTRuntime):
            return _get_or_create_parakeet_model(
                runtime.model,
                runtime.num_threads or _default_parakeet_threads(),
                models_dir,
                runtime.backend,
                keep_loaded,
            )

        bundled_path = get_bundled_model_path(runtime.model)
        model_path = str(bundled_path) if bundled_path else runtime.model
        compute_type = "float16" if runtime.device == "cuda" else "int8"
        try:
            return _get_or_create_whisper_model(
                model_path,
                runtime.device,
                compute_type,
                models_dir,
                keep_loaded,
            )
        except Exception:
            if runtime.device == "cuda":
                _cuda_synchronize()
            raise

    def _preload_model(self):
        """Load the primary runtime's model in a background thread."""
        try:
            self._preloaded_model = self._load_model(self.cfg.runtime)
            logger.info("Model preload complete")
        except Exception as e:
            logger.warning(f"Model preload failed: {e}")
            self._preload_error = e
        finally:
            self._model_ready.set()

    def _get_model(self, runtime: Union[LocalSTTRuntime, ParakeetSTTRuntime]):
        """Return the model for ``runtime``: preloaded if it is the primary."""
        if self._preload_thread is not None and runtime is self.cfg.runtime:
            if not self._model_ready.wait(timeout=5):
                raise RuntimeError("Model preload timed out after 5 seconds")
            if self._preload_error is None:
                logger.debug("Using preloaded model")
                return self._preloaded_model
            logger.warning("Preload failed, loading model inline")
        return self._load_model(runtime)

    def cleanup(self):
        """Release the preloaded model to free GPU/CPU memory.

        When the runtime is configured with ``keep_loaded=True`` the model is
        retained in the module-level cache for reuse on subsequent runs, so we
        only drop this stage's reference without freeing the underlying memory.
        """
        if self._preloaded_model is None:
            return

        runtime = self.cfg.runtime
        if isinstance(runtime, _IN_PROCESS_RUNTIMES) and _resolve_keep_loaded(
            runtime.keep_loaded
        ):
            # Model stays resident in _MODEL_CACHE; just drop our reference.
            self._preloaded_model = None
            return

        logger.debug("Releasing preloaded model")
        del self._preloaded_model
        self._preloaded_model = None

        # Force garbage collection so the model's native destructors
        # (CTranslate2, onnxruntime) run immediately, releasing CUDA/CPU memory.
        import gc

        gc.collect()

    def _get_runtime_description(self, runtime: STTRuntime) -> str:
        """Get a human-readable description of a runtime configuration."""
        if isinstance(runtime, LocalSTTRuntime):
            return f"local(model={runtime.model}, device={runtime.device})"
        elif isinstance(runtime, ParakeetSTTRuntime):
            threads = runtime.num_threads or _default_parakeet_threads()
            return (
                f"parakeet(model={runtime.model}, backend={runtime.backend}, "
                f"threads={threads})"
            )
        elif isinstance(runtime, LiteLLMSTTRuntime):
            return f"litellm(model={runtime.model})"
        else:
            return f"unknown({type(runtime).__name__})"

    def _transcribe_with_local_runtime(
        self,
        filename: str,
        runtime: LocalSTTRuntime,
        language: str = "en",
    ) -> str:
        """Transcribe audio using a local Whisper runtime.

        Args:
            filename: Path to audio file
            runtime: LocalSTTRuntime configuration to use
            language: Language code for transcription (default: "en")

        Returns:
            str: Transcribed text with leading/trailing whitespace removed

        Raises:
            Exception: Any error during transcription (to allow fallback handling)
        """
        whisper_model = self._get_model(runtime)

        # Transcribe the audio file
        segments, info = whisper_model.transcribe(
            filename,
            language=language,
            hotwords=", ".join(runtime.vocabulary) or None,
        )

        # Combine all segments into a single text
        transcribed_text = " ".join(segment.text for segment in segments)

        # transcribed_text seems to come back with a leading space, so we strip it
        return transcribed_text.strip()

    def _transcribe_with_parakeet_runtime(
        self,
        filename: str,
        runtime: ParakeetSTTRuntime,
    ) -> str:
        """Transcribe audio using a local Parakeet runtime.

        The stage's ``language`` setting is not used: Parakeet v2 and Unified
        are English-only, and Parakeet v3 detects the spoken language itself.

        Raises:
            Exception: Any error during transcription (to allow fallback handling)
        """
        model = self._get_model(runtime)
        audio = _load_audio_for_parakeet(filename)
        return model.transcribe(audio, runtime.vocabulary).strip()

    def _transcribe_with_litellm_runtime(
        self,
        filename: str,
        runtime: LiteLLMSTTRuntime,
        language: str = "en",
    ) -> str:
        """Transcribe audio using LiteLLM API runtime.

        Handles file size limits by converting large WAV files to MP3.

        Args:
            filename: Path to the audio file to transcribe
            runtime: LiteLLMSTTRuntime configuration to use
            language: Language code for transcription

        Returns:
            str: Transcribed text

        Raises:
            TranscriptionError: If API key not set or transcription fails
        """
        if not os.getenv("OPENAI_API_KEY"):
            raise TranscriptionError(
                "OPENAI_API_KEY environment variable not set. "
                "Please set it to use the litellm provider."
            )

        if not filename or not os.path.exists(filename):
            raise TranscriptionError(f"Audio file not found or invalid: {filename}")

        logger.debug(f"Transcribing {filename} with LiteLLM...")
        final_filename = filename
        use_audio_format = self.audio_format
        converted_file: Optional[str] = None

        # Check file size and convert if too large and format is wav
        file_size = Path(filename).stat().st_size
        if file_size > 24.9 * 1024 * 1024 and self.audio_format == "wav":
            logger.debug(
                f"Warning: {filename} ({file_size / (1024 * 1024):.1f} MB) "
                f"may be too large for some APIs, converting to mp3."
            )
            use_audio_format = "mp3"

        # Convert if necessary
        if use_audio_format != "wav":
            try:
                with tempfile.NamedTemporaryFile(
                    suffix=f".{use_audio_format}",
                    delete=False,
                ) as tmp_file:
                    converted_file = tmp_file.name
                logger.debug(f"Converting {filename} to {use_audio_format}...")
                audio = AudioSegment.from_wav(filename)
                audio.export(converted_file, format=use_audio_format)
                logger.debug(f"Conversion successful: {converted_file}")
                final_filename = converted_file
            except (CouldntDecodeError, CouldntEncodeError) as e:
                logger.debug(
                    f"Error converting audio to {use_audio_format}: {e}. "
                    f"Will attempt transcription with original WAV."
                )
                final_filename = filename
                converted_file = None
            except (OSError, FileNotFoundError) as e:
                logger.debug(
                    f"File system error during conversion: {e}. "
                    f"Will attempt transcription with original WAV."
                )
                final_filename = filename
                converted_file = None
            except Exception as e:
                logger.debug(
                    f"Unexpected error during audio conversion: {e}. "
                    f"Will attempt transcription with original WAV."
                )
                final_filename = filename
                converted_file = None

        # Transcribe
        try:
            with Path(final_filename).open("rb") as fh:
                import litellm

                transcript = litellm.transcription(
                    model=runtime.model,
                    file=fh,
                    language=language,
                )
                transcript_text = transcript.text
                logger.debug("Transcription successful.")
        except Exception as err:
            raise TranscriptionError(f"LiteLLM transcription failed: {err}") from err
        finally:
            # Cleanup converted file if we created one
            if converted_file:
                try:
                    Path(converted_file).unlink(missing_ok=True)
                    logger.debug(
                        f"Cleaned up temporary converted file: {converted_file}"
                    )
                except OSError as e:
                    logger.debug(
                        f"Warning: Could not remove temporary converted file {converted_file}: {e}"
                    )

        return transcript_text.strip() if transcript_text else ""

    def _transcribe_single_runtime(
        self,
        filename: str,
        runtime: STTRuntime,
    ) -> str:
        """Transcribe audio using a single runtime configuration.

        Dispatches to the appropriate runtime-specific method based on runtime type.

        Args:
            filename: Path to audio file
            runtime: STTRuntime configuration

        Returns:
            str: Transcribed text

        Raises:
            Exception: Any error during transcription
        """
        if isinstance(runtime, LocalSTTRuntime):
            return self._transcribe_with_local_runtime(
                filename=filename,
                runtime=runtime,
                language=self.cfg.language,
            )
        elif isinstance(runtime, ParakeetSTTRuntime):
            return self._transcribe_with_parakeet_runtime(
                filename=filename,
                runtime=runtime,
            )
        elif isinstance(runtime, LiteLLMSTTRuntime):
            return self._transcribe_with_litellm_runtime(
                filename=filename,
                runtime=runtime,
                language=self.cfg.language,
            )
        else:
            raise TranscriptionError(f"Unknown runtime type: {type(runtime).__name__}")

    def _transcribe_with_fallbacks(self, filename: str) -> str:
        """Transcribe audio with fallback support across all runtime types.

        Attempts transcription with the primary runtime first. If it fails, tries each
        fallback runtime in order until one succeeds.

        Args:
            filename: Path to audio file

        Returns:
            str: Transcribed text

        Raises:
            TranscriptionError: If all runtimes fail
        """
        all_runtimes = [self.cfg.runtime] + self.cfg.fallback_runtimes
        last_error: Optional[Exception] = None

        for i, runtime in enumerate(all_runtimes):
            runtime_desc = self._get_runtime_description(runtime)
            is_fallback = i > 0

            if is_fallback:
                logger.info(f"Trying fallback runtime {i}: {runtime_desc}")
            else:
                logger.info(f"Trying primary runtime: {runtime_desc}")

            try:
                result = self._transcribe_single_runtime(filename, runtime)
                if is_fallback:
                    logger.info(f"Fallback runtime {i} succeeded: {runtime_desc}")
                return result
            except Exception as e:
                last_error = e
                logger.warning(
                    f"Runtime failed ({runtime_desc}): {type(e).__name__}: {e}"
                )
                continue

        # All runtimes failed
        raise TranscriptionError(
            f"All {len(all_runtimes)} transcription runtime(s) failed. "
            f"Last error: {type(last_error).__name__}: {last_error}"
        )

    def execute(
        self, input_data: Optional[str], context: PipelineContext
    ) -> Optional[str]:
        """Execute transcription with fallback support.

        Attempts transcription with the primary runtime, falling back to
        configured fallback runtimes if the primary fails.

        Args:
            input_data: Filepath to audio file or None
            context: PipelineContext with config

        Returns:
            Transcribed text or None if no input
        """
        if input_data is None:
            logger.info("No audio to transcribe (input is None)")
            return None

        # Update icon to processing state
        context.icon_controller.set_icon("processing")
        logger.debug(f"Transcribing audio file: {input_data}")

        # Transcribe with fallback support
        text = self._transcribe_with_fallbacks(input_data)

        # Replace multiple spaces with single space
        text = " ".join(text.split())

        if text:
            logger.info(f"Transcription result: {text}")
        else:
            logger.warning("Transcription returned no text")

        return text
