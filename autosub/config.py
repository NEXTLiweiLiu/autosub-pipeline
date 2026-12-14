"""Configuration: built-in defaults, overridden by config.yaml, plus .env loading."""

from __future__ import annotations

import copy
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULTS: dict[str, Any] = {
    "share_dir": "D:/Subs",
    "poll_interval": 5,
    "settle_seconds": 15,
    "subtitle_suffix": ".zh.srt",
    "keep_source_srt": True,
    "organize_into_folders": True,
    "download": {
        "source_sub_langs": ["en", "ja", "ko"],
        "min_duration": 0,
        "cookies_from_browser": None,
        "concurrent_fragments": 4,
        "webpage_fallback": True,
        "webpage_headless": True,
        "webpage_threads": 8,
    },
    "whisper": {
        "model": "large-v3",
        "device": "auto",
        "compute_type": "float16",
        "language": None,
        "beam_size": 5,
        "vad": True,
        "batch_size": 8,
    },
    "segment": {
        "max_duration": 7.0,
        "pause_split": 0.8,
        "max_chars_spaced": 84,
        "max_chars_cjk": 32,
        "min_display": 0.8,
    },
    "translator": {
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
        "batch_size": 30,
        "context_lines": 6,
        "extra_instructions": "",
        "json_mode": True,
        "temperature": 0.3,
        "timeout": 120,
        "max_retries": 3,
        "concurrency": 4,
    },
    "server": {
        "enabled": True,
        "host": "0.0.0.0",
        "port": 8765,
        "token_env": "AUTOSUB_TOKEN",
    },
}


class ConfigError(ValueError):
    pass


def deep_merge(base: dict, override: dict) -> dict:
    """Return a new dict: override merged recursively into base."""
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def load_dotenv(path: Path, override: bool = False) -> dict[str, str]:
    """Minimal .env parser. Existing environment variables win unless override=True."""
    loaded: dict[str, str] = {}
    if not path.is_file():
        return loaded
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if not key:
            continue
        loaded[key] = value
        if override or key not in os.environ:
            os.environ[key] = value
    return loaded


def refresh_windows_path() -> list[str]:
    """Append PATH entries from the registry that this process does not have yet.

    Tools installed by winget after the parent process started (ffmpeg, deno) are
    otherwise invisible until the next logon. Returns the entries that were added.
    """
    if sys.platform != "win32":
        return []
    import winreg

    keys = [
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, r"Environment"),
    ]
    current = os.environ.get("PATH", "").split(os.pathsep)
    known = {os.path.normcase(p.rstrip("\\/")) for p in current if p}
    added: list[str] = []
    for hive, sub in keys:
        try:
            with winreg.OpenKey(hive, sub) as key:
                value, _ = winreg.QueryValueEx(key, "Path")
        except OSError:
            continue
        for entry in os.path.expandvars(value).split(os.pathsep):
            norm = os.path.normcase(entry.rstrip("\\/"))
            if entry and norm not in known:
                known.add(norm)
                added.append(entry)
    if added:
        os.environ["PATH"] = os.pathsep.join([p for p in current if p] + added)
    return added


@dataclass
class DownloadConfig:
    source_sub_langs: list[str]
    min_duration: float
    cookies_from_browser: str | None
    concurrent_fragments: int
    webpage_fallback: bool
    webpage_headless: bool
    webpage_threads: int


@dataclass
class WhisperConfig:
    model: str
    device: str
    compute_type: str
    language: str | None
    beam_size: int
    vad: bool
    batch_size: int


@dataclass
class SegmentConfig:
    max_duration: float
    pause_split: float
    max_chars_spaced: int
    max_chars_cjk: int
    min_display: float


@dataclass
class TranslatorConfig:
    base_url: str
    model: str
    api_key_env: str
    batch_size: int
    context_lines: int
    extra_instructions: str
    json_mode: bool
    temperature: float
    timeout: float
    max_retries: int
    concurrency: int

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "")


@dataclass
class ServerConfig:
    enabled: bool
    host: str
    port: int
    token_env: str

    @property
    def token(self) -> str:
        return os.environ.get(self.token_env, "")


@dataclass
class Config:
    share_dir: Path
    poll_interval: float
    settle_seconds: float
    subtitle_suffix: str
    keep_source_srt: bool
    organize_into_folders: bool
    download: DownloadConfig
    whisper: WhisperConfig
    segment: SegmentConfig
    translator: TranslatorConfig
    server: ServerConfig
    raw: dict = field(default_factory=dict, repr=False)

    # Derived paths inside the share folder
    @property
    def links_dir(self) -> Path:
        return self.share_dir / "links"

    @property
    def links_done_dir(self) -> Path:
        return self.links_dir / "done"

    @property
    def links_failed_dir(self) -> Path:
        return self.links_dir / "failed"

    @property
    def work_dir(self) -> Path:
        return self.share_dir / "_autosub"

    @property
    def downloading_dir(self) -> Path:
        return self.work_dir / "downloading"

    @property
    def log_file(self) -> Path:
        return self.work_dir / "autosub.log"

    @property
    def status_file(self) -> Path:
        return self.share_dir / "STATUS.txt"


def _section(cls, data: dict, name: str):
    names = set(cls.__dataclass_fields__)
    unknown = set(data) - names
    if unknown:
        raise ConfigError(f"Unknown key(s) in '{name}': {', '.join(sorted(unknown))}")
    return cls(**{k: data[k] for k in names})


def from_dict(data: dict) -> Config:
    merged = deep_merge(DEFAULTS, data or {})
    top_unknown = set(merged) - set(DEFAULTS)
    if top_unknown:
        raise ConfigError(f"Unknown top-level key(s): {', '.join(sorted(top_unknown))}")
    if not merged.get("share_dir"):
        raise ConfigError("share_dir must be set")
    if not merged["subtitle_suffix"].endswith(".srt"):
        raise ConfigError("subtitle_suffix must end with .srt")
    return Config(
        share_dir=Path(os.path.expandvars(os.path.expanduser(str(merged["share_dir"])))),
        poll_interval=float(merged["poll_interval"]),
        settle_seconds=float(merged["settle_seconds"]),
        subtitle_suffix=str(merged["subtitle_suffix"]),
        keep_source_srt=bool(merged["keep_source_srt"]),
        organize_into_folders=bool(merged["organize_into_folders"]),
        download=_section(DownloadConfig, merged["download"], "download"),
        whisper=_section(WhisperConfig, merged["whisper"], "whisper"),
        segment=_section(SegmentConfig, merged["segment"], "segment"),
        translator=_section(TranslatorConfig, merged["translator"], "translator"),
        server=_section(ServerConfig, merged["server"], "server"),
        raw=merged,
    )


def load_config(config_path: Path | str | None = None, env_path: Path | str | None = None) -> Config:
    """Load .env (next to config.yaml, or project root) and config.yaml over the defaults."""
    if config_path is None:
        config_path = PROJECT_ROOT / "config.yaml"
    config_path = Path(config_path)
    if env_path is None:
        candidates = [config_path.parent / ".env", PROJECT_ROOT / ".env"]
    else:
        candidates = [Path(env_path)]
    for candidate in candidates:
        if candidate.is_file():
            load_dotenv(candidate)
            break
    data: dict = {}
    if config_path.is_file():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8-sig"))
        if loaded is not None and not isinstance(loaded, dict):
            raise ConfigError(f"{config_path} must contain a mapping")
        data = loaded or {}
    return from_dict(data)
