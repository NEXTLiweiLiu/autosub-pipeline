import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autosub.config import from_dict  # noqa: E402


@pytest.fixture
def make_cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_API_KEY", "sk-test")
    monkeypatch.setenv("TEST_TOKEN", "secret-token")

    def _make(**overrides):
        data = {
            "share_dir": str(tmp_path / "share"),
            "settle_seconds": 0,
            "organize_into_folders": False,
            "poll_interval": 0.05,
            "translator": {"api_key_env": "TEST_API_KEY", "batch_size": 3, "max_retries": 2, "concurrency": 1},
            "whisper": {"batch_size": 0},
            "server": {"token_env": "TEST_TOKEN", "port": 0, "host": "127.0.0.1"},
        }
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(data.get(key), dict):
                data[key] = {**data[key], **value}
            else:
                data[key] = value
        return from_dict(data)

    return _make
