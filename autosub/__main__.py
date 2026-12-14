"""Command line entry point: python -m autosub [--config PATH] [--once | --selftest]."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import shutil
import signal
import sys
import warnings
from pathlib import Path

# Quieter Hugging Face output (model download on Windows without symlink rights).
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
warnings.filterwarnings("ignore", module=r"huggingface_hub(\..*)?$")

from . import __version__
from .config import PROJECT_ROOT, Config, ConfigError, load_config, refresh_windows_path

log = logging.getLogger("autosub")

# Under pythonw.exe there is no console: sys.stdout/stderr are None, and libraries
# that write progress bars (tqdm during the model download) would crash.
HAS_CONSOLE = sys.stderr is not None
if sys.stdout is None or sys.stderr is None:
    _devnull = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = sys.stdout or _devnull
    sys.stderr = sys.stderr or _devnull


def setup_logging(cfg: Config, verbose: bool = False) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    try:
        cfg.work_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            cfg.log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except OSError as exc:
        print(f"Warning: cannot open log file {cfg.log_file}: {exc}", file=sys.stderr)
    if HAS_CONSOLE:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(fmt)
        root.addHandler(console)
    for noisy in ("httpx", "httpx2", "httpcore", "openai", "urllib3", "faster_whisper"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("huggingface_hub").setLevel(logging.ERROR)


def _console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def selftest(cfg: Config) -> int:
    from .transcriber import Transcriber, is_cuda_error, nvidia_dll_dirs
    from .translator import Translator

    ok = True
    print(f"autosub {__version__} self test")
    print(f"Share folder: {cfg.share_dir}")

    # 1. Share folder writable
    try:
        cfg.work_dir.mkdir(parents=True, exist_ok=True)
        probe = cfg.work_dir / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        print(f"[OK] Share folder is writable: {cfg.share_dir}")
    except OSError as exc:
        ok = False
        print(f"[FAIL] Share folder is not writable: {exc}")

    # 2. ffmpeg
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        print(f"[OK] ffmpeg: {ffmpeg}")
    else:
        ok = False
        print("[FAIL] ffmpeg not found on PATH (run scripts\\setup.ps1, then open a new terminal)")
    deno = shutil.which("deno")
    if deno:
        print(f"[OK] deno (JavaScript runtime for YouTube): {deno}")
    else:
        print("[WARN] deno not found: YouTube downloads may miss formats (run scripts\\setup.ps1)")

    # 3. Token
    if cfg.server.enabled:
        if cfg.server.token:
            print(f"[OK] {cfg.server.token_env} is set; HTTP server will listen on port {cfg.server.port}")
        else:
            print(
                f"[WARN] {cfg.server.token_env} is empty; HTTP server will run without authentication "
                f"on port {cfg.server.port}"
            )

    # 4. Whisper
    dll_dirs = nvidia_dll_dirs()
    print(f"     CUDA DLL folders: {', '.join(map(str, dll_dirs)) or 'none found'}")
    transcriber = Transcriber(cfg.whisper, cfg.segment)
    try:
        model = transcriber.load()
        print(f"     Model loaded on {transcriber.device} ({transcriber.compute_type}); running a test inference...")
        try:
            _test_inference(model, cfg.work_dir)
        except Exception as exc:
            if transcriber.device == "cuda" and is_cuda_error(exc):
                print(f"[WARN] GPU inference failed: {exc}")
                transcriber._fallback_to_cpu()
                _test_inference(transcriber.load(), cfg.work_dir)
            else:
                raise
        print(f"[OK] Whisper {cfg.whisper.model} loaded on {transcriber.device} ({transcriber.compute_type})")
        wants_gpu = (cfg.whisper.device or "auto").lower() != "cpu"
        if wants_gpu and transcriber.device != "cuda":
            print("[WARN] Running on CPU: transcription will be slow. See README troubleshooting.")
    except Exception as exc:
        ok = False
        print(f"[FAIL] Whisper: {exc}")

    # 5. Translation API
    sample = "Hello, how are you?"
    try:
        result = Translator(cfg.translator).translate_text(sample, source_lang="en")
        print(f'[OK] Translation API: "{sample}" -> "{result}"')
    except Exception as exc:
        ok = False
        print(f"[FAIL] Translation API ({cfg.translator.base_url}, {cfg.translator.model}): {exc}")

    print("All checks passed." if ok else "Some checks failed.")
    return 0 if ok else 1


def _test_inference(model, work_dir: Path) -> None:
    """Transcribe a short WAV file: exercises file decoding (PyAV) and GPU inference."""
    import wave

    import numpy as np

    rng = np.random.default_rng(0)
    samples = (rng.standard_normal(16000 * 2) * 300).astype(np.int16)
    path = work_dir / "selftest.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(samples.tobytes())
    try:
        segments, _ = model.transcribe(str(path), language="en", beam_size=1, vad_filter=False, word_timestamps=True)
        list(segments)
    finally:
        path.unlink(missing_ok=True)


def run(cfg: Config, once: bool) -> int:
    from .server import start_server
    from .watcher import InstanceLock, Watcher

    lock = InstanceLock(cfg.work_dir / "autosub.lock")
    if not lock.acquire():
        log.error("Another autosub instance is already running for %s", cfg.share_dir)
        return 2
    watcher = Watcher(cfg)
    httpd = None
    try:
        watcher.prepare_dirs()
        watcher.cleanup_downloads()
        log.info("autosub %s starting (share: %s)", __version__, cfg.share_dir)
        if once:
            count = watcher.run_until_idle()
            watcher.status.set("Idle")
            log.info("Done: %d job(s)", count)
            return 0
        httpd = start_server(cfg, on_queued=lambda _url: watcher.wake.set())

        def _stop(_signum=None, _frame=None):
            log.info("Stopping...")
            watcher.stop_event.set()
            watcher.wake.set()

        signal.signal(signal.SIGINT, _stop)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _stop)
        watcher.run_forever()
        return 0
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        watcher.status.set("Stopped")
        lock.release()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="autosub", description="Video -> Chinese subtitles pipeline")
    parser.add_argument("--config", default=str(PROJECT_ROOT / "config.yaml"), help="path to config.yaml")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="process everything pending, then exit")
    mode.add_argument("--selftest", action="store_true", help="check Whisper, GPU and translation API")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = parser.parse_args(argv)

    _console_utf8()
    refresh_windows_path()  # see tools installed after this process's parent started
    config_path = Path(args.config)
    if not config_path.is_file():
        print(f"Note: {config_path} not found, using defaults", file=sys.stderr or sys.stdout)
    try:
        cfg = load_config(config_path)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"Config error: {exc}", file=sys.stderr or sys.stdout)
        return 2
    setup_logging(cfg, args.verbose)
    if args.selftest:
        logging.getLogger().setLevel(logging.WARNING)
        return selftest(cfg)
    try:
        return run(cfg, once=args.once)
    except KeyboardInterrupt:
        return 130
    except Exception:
        log.exception("Fatal error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
