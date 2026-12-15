"""faster-whisper wrapper: lazy model load, CUDA DLL setup, CUDA -> CPU fallback."""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .segmenter import SegmentOptions, Word, segment_words
from .srt import Cue

log = logging.getLogger(__name__)

_DLL_HANDLES: list = []  # keep add_dll_directory handles alive
_dll_setup_done = False

CUDA_ERROR_MARKERS = ("cuda", "cublas", "cudnn", "cufft", "out of memory", "device", "gpu")


def nvidia_dll_dirs() -> list[Path]:
    """Return the bin folders of the pip-installed nvidia-* wheels (cuBLAS, cuDNN, ...)."""
    dirs: list[Path] = []
    try:
        spec = importlib.util.find_spec("nvidia")
    except (ImportError, ValueError):
        spec = None
    if spec is None or not spec.submodule_search_locations:
        return dirs
    for root in spec.submodule_search_locations:
        root_path = Path(root)
        for sub in ("cublas", "cudnn", "cuda_nvrtc", "cuda_runtime"):
            for name in ("bin", "lib"):
                candidate = root_path / sub / name
                if candidate.is_dir() and any(candidate.glob("*.dll")) and candidate not in dirs:
                    dirs.append(candidate)
    return dirs


def setup_cuda_dlls() -> list[Path]:
    """Make cuBLAS/cuDNN DLLs from pip wheels loadable. Must run before importing faster_whisper."""
    global _dll_setup_done
    dirs = nvidia_dll_dirs()
    if _dll_setup_done or sys.platform != "win32":
        _dll_setup_done = True
        return dirs
    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    for d in dirs:
        try:
            _DLL_HANDLES.append(os.add_dll_directory(str(d)))
        except (OSError, AttributeError) as exc:
            log.warning("add_dll_directory failed for %s: %s", d, exc)
        # CTranslate2 also resolves some DLLs through the regular search path.
        if str(d) not in path_parts:
            path_parts.insert(0, str(d))
    os.environ["PATH"] = os.pathsep.join(path_parts)
    if dirs:
        log.debug("CUDA DLL directories: %s", ", ".join(map(str, dirs)))
    else:
        log.info("No pip nvidia DLL directories found; CUDA may be unavailable")
    _dll_setup_done = True
    return dirs


def is_cuda_error(exc: BaseException) -> bool:
    message = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in message for marker in CUDA_ERROR_MARKERS)


@dataclass
class TranscriptionResult:
    language: str
    cues: list[Cue]
    device: str
    duration: float = 0.0


ProgressFn = Callable[[float], None]

# Lower than faster-whisper's default 0.5 so quiet dialogue is kept.
# Batched and single-stream transcription share the same VAD behavior.
VAD_PARAMETERS = {
    "threshold": 0.15,
    "neg_threshold": 0.05,
    "min_speech_duration_ms": 100,
    "min_silence_duration_ms": 300,
    "speech_pad_ms": 400,
}


class Transcriber:
    def __init__(self, whisper_cfg, segment_cfg, model_factory=None, batched_factory=None):
        self.cfg = whisper_cfg
        self.seg_opts = SegmentOptions.from_config(segment_cfg)
        self._model_factory = model_factory  # injected in tests
        self._batched_factory = batched_factory  # injected in tests
        self._pipeline = None
        self._pipeline_model = None
        self._model = None
        self.device: str | None = None
        self.compute_type: str | None = None
        self._lock = threading.Lock()

    # ----- model loading -------------------------------------------------
    def _factory(self):
        if self._model_factory is not None:
            return self._model_factory
        setup_cuda_dlls()
        from faster_whisper import WhisperModel  # noqa: WPS433 (lazy import on purpose)

        return WhisperModel

    @staticmethod
    def _cuda_device_count() -> int:
        try:
            setup_cuda_dlls()
            import ctranslate2

            return int(ctranslate2.get_cuda_device_count())
        except Exception as exc:  # pragma: no cover - depends on machine
            log.warning("Could not query CUDA devices: %s", exc)
            return 0

    def _candidates(self) -> list[tuple[str, str]]:
        device = (self.cfg.device or "auto").lower()
        compute = self.cfg.compute_type or "float16"
        cpu = ("cpu", "int8")
        if device == "cpu":
            return [("cpu", compute if compute in ("int8", "float32", "int8_float32") else "int8")]
        if device == "cuda":
            return [("cuda", compute), cpu]
        # auto
        if self._model_factory is None and self._cuda_device_count() == 0:
            log.warning("No CUDA device found; using CPU")
            return [cpu]
        return [("cuda", compute), cpu]

    def _load(self, candidates: list[tuple[str, str]]):
        factory = self._factory()
        last_exc: BaseException | None = None
        for device, compute in candidates:
            try:
                log.info("Loading Whisper %s on %s (%s)", self.cfg.model, device, compute)
                model = factory(self.cfg.model, device=device, compute_type=compute)
                self._model, self.device, self.compute_type = model, device, compute
                return model
            except Exception as exc:
                last_exc = exc
                log.warning("Loading Whisper on %s (%s) failed: %s", device, compute, exc)
        raise RuntimeError(f"Could not load Whisper model {self.cfg.model}: {last_exc}") from last_exc

    def load(self):
        with self._lock:
            if self._model is None:
                self._load(self._candidates())
            return self._model

    def _fallback_to_cpu(self) -> None:
        log.warning("Falling back to CPU after a GPU error")
        self._model = None
        self._load([("cpu", "int8")])

    # ----- transcription -------------------------------------------------
    def use_batched(self) -> bool:
        """Batched inference: GPU only, and it needs VAD to cut the audio into chunks."""
        return int(getattr(self.cfg, "batch_size", 0) or 0) > 0 and self.device == "cuda" and bool(self.cfg.vad)

    def _batched_pipeline(self, model):
        if self._pipeline is None or self._pipeline_model is not model:
            factory = self._batched_factory
            if factory is None:
                from faster_whisper import BatchedInferencePipeline

                factory = BatchedInferencePipeline
            self._pipeline = factory(model=model)
            self._pipeline_model = model
        return self._pipeline

    def _run(self, path: Path, progress: ProgressFn | None, batched: bool = False) -> TranscriptionResult:
        model = self.load()
        vad_filter = bool(self.cfg.vad)
        kwargs = dict(
            language=self.cfg.language or None,
            beam_size=int(self.cfg.beam_size),
            vad_filter=vad_filter,
            word_timestamps=True,
            condition_on_previous_text=False,
        )
        if vad_filter:
            kwargs["vad_parameters"] = dict(VAD_PARAMETERS)
        if batched:
            log.info("Batched transcription (batch_size=%d)", int(self.cfg.batch_size))
            segments, info = self._batched_pipeline(model).transcribe(
                str(path), batch_size=int(self.cfg.batch_size), **kwargs
            )
        else:
            segments, info = model.transcribe(str(path), **kwargs)
        total = float(getattr(info, "duration", 0.0) or 0.0)
        words: list[Word] = []
        for seg in segments:  # lazy generator: GPU errors surface here
            seg_words = getattr(seg, "words", None) or []
            if seg_words:
                words.extend(Word(w.start, w.end, w.word) for w in seg_words)
            elif getattr(seg, "text", "").strip():
                words.append(Word(seg.start, seg.end, " " + seg.text.strip()))
            if progress and total > 0:
                progress(min(float(seg.end) / total, 1.0))
        cues = segment_words(words, self.seg_opts)
        language = getattr(info, "language", None) or self.cfg.language or "und"
        return TranscriptionResult(language=language, cues=cues, device=self.device or "?", duration=total)

    def transcribe(self, path: Path | str, progress: ProgressFn | None = None) -> TranscriptionResult:
        path = Path(path)
        self.load()
        batched = self.use_batched()
        try:
            return self._run(path, progress, batched)
        except Exception as exc:
            if not (self.device == "cuda" and is_cuda_error(exc)):
                raise
            if batched:
                # Usually out of memory with large batches: stay on the GPU, one chunk at a time.
                log.warning("Batched GPU transcription failed (%s); retrying without batching", exc)
                try:
                    return self._run(path, progress, False)
                except Exception as exc2:
                    if not (self.device == "cuda" and is_cuda_error(exc2)):
                        raise
                    exc = exc2
            log.error("GPU transcription failed (%s); retrying on CPU", exc)
            self._fallback_to_cpu()
            return self._run(path, progress, False)
