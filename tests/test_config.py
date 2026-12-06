import os
from pathlib import Path

import pytest

from autosub.config import DEFAULTS, ConfigError, deep_merge, from_dict, load_config, load_dotenv


def test_defaults_match_readme():
    cfg = from_dict({})
    assert cfg.share_dir == Path("D:/Subs")
    assert cfg.whisper.model == "large-v3"
    assert cfg.translator.batch_size == 30
    assert cfg.server.port == 8765
    assert cfg.download.source_sub_langs == ["en", "ja", "ko"]
    assert cfg.subtitle_suffix == ".zh.srt"


def test_deep_merge_keeps_unset_keys():
    merged = deep_merge(DEFAULTS, {"whisper": {"compute_type": "int8_float16"}})
    assert merged["whisper"]["compute_type"] == "int8_float16"
    assert merged["whisper"]["model"] == "large-v3"
    assert DEFAULTS["whisper"]["compute_type"] == "float16"  # not mutated


def test_unknown_keys_rejected():
    with pytest.raises(ConfigError):
        from_dict({"whisper": {"modle": "x"}})
    with pytest.raises(ConfigError):
        from_dict({"sharedir": "x"})


def test_load_config_and_env(tmp_path, monkeypatch):
    monkeypatch.delenv("MY_KEY", raising=False)
    monkeypatch.setenv("ALREADY_SET", "from-env")
    (tmp_path / "config.yaml").write_text(
        "share_dir: 'E:/Videos'\ntranslator:\n  api_key_env: MY_KEY\n  model: other\n", encoding="utf-8"
    )
    (tmp_path / ".env").write_text(
        "# comment\nMY_KEY=\"sk-abc\"\nALREADY_SET=from-file\nexport OTHER=1 # trailing\n\n", encoding="utf-8"
    )
    cfg = load_config(tmp_path / "config.yaml")
    assert cfg.share_dir == Path("E:/Videos")
    assert cfg.translator.model == "other"
    assert cfg.translator.base_url == "https://api.deepseek.com"
    assert cfg.translator.api_key == "sk-abc"
    assert os.environ["ALREADY_SET"] == "from-env"  # real env wins
    assert os.environ["OTHER"] == "1"
    monkeypatch.delenv("MY_KEY")
    monkeypatch.delenv("OTHER")


def test_missing_config_uses_defaults(tmp_path):
    cfg = load_config(tmp_path / "nope.yaml", env_path=tmp_path / "nope.env")
    assert cfg.poll_interval == 5


def test_empty_yaml(tmp_path):
    (tmp_path / "config.yaml").write_text("# only comments\n", encoding="utf-8")
    cfg = load_config(tmp_path / "config.yaml")
    assert cfg.whisper.vad is True


def test_load_dotenv_returns_values(tmp_path, monkeypatch):
    monkeypatch.delenv("X_TEST", raising=False)
    env = tmp_path / ".env"
    env.write_text("\ufeffX_TEST='quoted value'\nnot a line\n", encoding="utf-8")
    assert load_dotenv(env) == {"X_TEST": "quoted value"}
    monkeypatch.delenv("X_TEST")


def test_derived_paths(make_cfg, tmp_path):
    cfg = make_cfg()
    share = tmp_path / "share"
    assert cfg.links_done_dir == share / "links" / "done"
    assert cfg.downloading_dir == share / "_autosub" / "downloading"
    assert cfg.status_file == share / "STATUS.txt"
    assert cfg.log_file == share / "_autosub" / "autosub.log"


def test_refresh_windows_path_appends_missing(monkeypatch):
    import sys

    from autosub import config as config_mod

    if sys.platform != "win32":
        assert config_mod.refresh_windows_path() == []
        return
    monkeypatch.setenv("PATH", r"C:\only\this")
    added = config_mod.refresh_windows_path()
    parts = config_mod.os.environ["PATH"].split(config_mod.os.pathsep)
    assert parts[0] == r"C:\only\this"
    assert added and parts[1:] == added
    assert config_mod.refresh_windows_path() == []  # idempotent
