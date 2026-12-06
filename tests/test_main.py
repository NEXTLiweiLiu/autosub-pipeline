import pytest

from autosub import __main__ as cli


def test_help_exits_cleanly(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    assert "--selftest" in capsys.readouterr().out


def test_config_error_returns_2(tmp_path, capsys):
    bad = tmp_path / "config.yaml"
    bad.write_text("whisper:\n  modle: x\n", encoding="utf-8")
    assert cli.main(["--config", str(bad), "--once"]) == 2
    assert "Config error" in capsys.readouterr().err


def test_once_runs_watcher(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(f"share_dir: '{(tmp_path / 'share').as_posix()}'\n", encoding="utf-8")
    calls = []

    class FakeWatcher:
        def __init__(self, cfg):
            from autosub.watcher import Status

            self.status = Status(cfg.status_file)
            self.cfg = cfg

        def prepare_dirs(self):
            self.cfg.work_dir.mkdir(parents=True, exist_ok=True)
            self.cfg.downloading_dir.mkdir(parents=True, exist_ok=True)

        def cleanup_downloads(self):
            calls.append("cleanup")

        def run_until_idle(self):
            calls.append("once")
            return 0

    monkeypatch.setattr("autosub.watcher.Watcher", FakeWatcher)
    assert cli.main(["--config", str(cfg_path), "--once"]) == 0
    assert calls == ["cleanup", "once"]
    assert "Stopped" in (tmp_path / "share" / "STATUS.txt").read_text(encoding="utf-8")
    # Release the log file handle so tmp_path can be cleaned up on Windows.
    import logging

    for handler in list(logging.getLogger().handlers):
        handler.close()
        logging.getLogger().removeHandler(handler)
