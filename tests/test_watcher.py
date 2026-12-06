import os
import time

import pytest

from autosub.downloader import DownloadFailed, DownloadResult
from autosub.srt import Cue, read_srt, write_srt
from autosub.transcriber import TranscriptionResult
from autosub.watcher import InstanceLock, Watcher, glob_escape


class FakeTranscriber:
    def __init__(self, language="ja", cues=None, error=None):
        self.calls = []
        self.language = language
        self.cues = cues if cues is not None else [Cue(1.0, 2.0, "konnichiwa"), Cue(3.0, 4.5, "sayounara")]
        self.error = error

    def transcribe(self, path, progress=None):
        self.calls.append(path)
        if self.error:
            raise self.error
        if progress:
            progress(0.5)
            progress(1.0)
        return TranscriptionResult(language=self.language, cues=[Cue(c.start, c.end, c.text) for c in self.cues], device="cuda")


class FakeTranslator:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def translate_cues(self, cues, source_lang=None, title="", progress=None):
        self.calls.append((len(cues), source_lang, title))
        if self.error:
            raise self.error
        if progress:
            progress(len(cues), len(cues))
        return [Cue(c.start, c.end, f"ZH:{c.text}", i) for i, c in enumerate(cues, 1)]


class FakeDownloader:
    def __init__(self, cfg, fail_urls=()):
        self.cfg = cfg
        self.calls = []
        self.fail_urls = set(fail_urls)

    def download(self, url, status=None):
        self.calls.append(url)
        if url in self.fail_urls:
            raise DownloadFailed("HTTP Error 404: Not Found")
        name = url.rstrip("/").rsplit("/", 1)[-1]
        video = self.cfg.share_dir / f"Clip {name} [{name}].mp4"
        video.write_bytes(b"data")
        return DownloadResult(video_path=video, title=f"Clip {name}")


def make_watcher(cfg, **kw):
    w = Watcher(
        cfg,
        transcriber=kw.get("transcriber") or FakeTranscriber(),
        translator=kw.get("translator") or FakeTranslator(),
        downloader=kw.get("downloader") or FakeDownloader(cfg),
        clock=kw.get("clock", time.monotonic),
    )
    w.prepare_dirs()
    return w


def add_video(cfg, name="Movie.mp4"):
    path = cfg.share_dir / name
    path.write_bytes(b"0" * 1000)
    return path


def age(path, seconds=10):
    t = time.time() - seconds
    os.utime(path, (t, t))


def test_video_is_transcribed_and_translated(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg)
    video = add_video(cfg, "Movie [abc].mp4")
    jobs, settling = w.run_once()
    assert (jobs, settling) == (1, 0)
    out = read_srt(cfg.share_dir / "Movie [abc].zh.srt")
    assert [(c.start, c.end, c.text) for c in out] == [(1.0, 2.0, "ZH:konnichiwa"), (3.0, 4.5, "ZH:sayounara")]
    src = read_srt(cfg.share_dir / "Movie [abc].ja.srt")
    assert [c.text for c in src] == ["konnichiwa", "sayounara"]
    assert w.translator.calls == [(2, "ja", "Movie")]
    status = cfg.status_file.read_text(encoding="utf-8")
    assert "OK" in status and "Movie [abc].zh.srt" in status
    # Second pass does nothing
    assert w.run_once() == (0, 0)
    assert len(w.transcriber.calls) == 1
    assert video.exists()  # videos are never deleted


def test_keep_source_srt_false(make_cfg):
    cfg = make_cfg(keep_source_srt=False)
    w = make_watcher(cfg)
    add_video(cfg)
    w.run_once()
    assert (cfg.share_dir / "Movie.zh.srt").exists()
    assert not (cfg.share_dir / "Movie.ja.srt").exists()


def test_cached_source_srt_skips_whisper(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg)
    add_video(cfg, "Show [x1].mkv")
    write_srt(cfg.share_dir / "Show [x1].ko.srt", [Cue(0.5, 1.0, "annyeong")])
    write_srt(cfg.share_dir / "Show [x1].en.srt", [Cue(0.5, 1.0, "hello")])
    w.run_once()
    assert w.transcriber.calls == []
    assert w.translator.calls == [(1, "en", "Show")]  # en preferred over ko by source_sub_langs
    assert read_srt(cfg.share_dir / "Show [x1].zh.srt")[0].text == "ZH:hello"


def test_failure_writes_failed_txt_and_retries_after_delete(make_cfg):
    cfg = make_cfg()
    translator = FakeTranslator(error=RuntimeError("API down"))
    w = make_watcher(cfg, translator=translator)
    add_video(cfg)
    w.run_once()
    failed = cfg.share_dir / "Movie.failed.txt"
    assert failed.exists()
    text = failed.read_text(encoding="utf-8")
    assert "API down" in text and "Delete this file to retry" in text
    assert not (cfg.share_dir / "Movie.zh.srt").exists()
    assert (cfg.share_dir / "Movie.ja.srt").exists()  # cache kept for the retry
    assert "FAILED" in cfg.status_file.read_text(encoding="utf-8")

    # Still failed: skipped
    w.run_once()
    assert len(translator.calls) == 1
    # Delete failed.txt -> retried, using the cached source (no new transcription)
    translator.error = None
    failed.unlink()
    w.run_once()
    assert (cfg.share_dir / "Movie.zh.srt").exists()
    assert len(w.transcriber.calls) == 1


def test_no_speech_is_a_failure(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg, transcriber=FakeTranscriber(cues=[]))
    add_video(cfg)
    w.run_once()
    assert "No speech" in (cfg.share_dir / "Movie.failed.txt").read_text(encoding="utf-8")


def test_chinese_video_skips_translation(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg, transcriber=FakeTranscriber(language="zh"))
    add_video(cfg)
    w.run_once()
    assert w.translator.calls == []
    assert read_srt(cfg.share_dir / "Movie.zh.srt")[0].text == "konnichiwa"


def test_settle_waits_for_stable_file(make_cfg):
    cfg = make_cfg(settle_seconds=15)
    now = [1000.0]
    w = make_watcher(cfg, clock=lambda: now[0])
    video = add_video(cfg)
    assert w.run_once() == (0, 1)
    now[0] += 10
    assert w.run_once() == (0, 1)
    # File grows: timer restarts
    with open(video, "ab") as fh:
        fh.write(b"more")
    now[0] += 10
    assert w.run_once() == (0, 1)
    now[0] += 16
    assert w.run_once() == (1, 0)
    assert (cfg.share_dir / "Movie.zh.srt").exists()


def test_empty_file_never_settles(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg)
    empty = cfg.share_dir / "empty.mp4"
    empty.write_bytes(b"")
    assert w.run_once() == (0, 1)  # may be a copy that just started
    age(empty, 120)
    assert w.run_once() == (0, 0)  # abandoned: ignored, so --once can finish


def test_ignores_non_videos_and_temp_files(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg)
    (cfg.share_dir / "notes.txt").write_text("x")
    (cfg.share_dir / "~tmp.mp4").write_bytes(b"x")
    (cfg.share_dir / ".hidden.mp4").write_bytes(b"x")
    assert w.run_once() == (0, 0)


def test_link_success_moves_to_done_and_processes(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg)
    link = cfg.links_dir / "20261206-120501.txt"
    link.write_text("https://example.com/v/one\n", encoding="utf-8")
    age(link)
    w.run_once()
    assert not link.exists()
    assert (cfg.links_done_dir / link.name).exists()
    assert w.downloader.calls == ["https://example.com/v/one"]
    assert (cfg.share_dir / "Clip one [one].zh.srt").exists()
    assert w.translator.calls[0][2] == "Clip one"


def test_link_failure_moves_to_failed_with_error(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg, downloader=None)
    w.downloader = FakeDownloader(cfg, fail_urls={"https://example.com/v/bad"})
    link = cfg.links_dir / "a.txt"
    link.write_text("https://example.com/v/bad", encoding="utf-8")
    age(link)
    w.run_once()
    failed = cfg.links_failed_dir / "a.txt"
    assert failed.exists()
    content = failed.read_text(encoding="utf-8")
    assert content.startswith("https://example.com/v/bad")
    assert "404" in content
    assert "FAILED" in cfg.status_file.read_text(encoding="utf-8")


def test_link_without_url_and_name_collision(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg)
    (cfg.links_failed_dir / "b.txt").write_text("older", encoding="utf-8")
    link = cfg.links_dir / "b.txt"
    link.write_text("hello", encoding="utf-8")
    age(link)
    w.run_once()
    assert (cfg.links_failed_dir / "b-1.txt").exists()
    assert "No http(s) URL" in (cfg.links_failed_dir / "b-1.txt").read_text(encoding="utf-8")


def test_fresh_link_file_waits(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg)
    link = cfg.links_dir / "c.txt"
    link.write_text("https://example.com/v/two", encoding="utf-8")
    w.run_once()
    assert link.exists() and w.downloader.calls == []


def test_run_until_idle_processes_everything(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg)
    add_video(cfg, "A.mp4")
    add_video(cfg, "B.webm")
    link = cfg.links_dir / "d.txt"
    link.write_text("https://example.com/v/three", encoding="utf-8")
    age(link)
    assert w.run_until_idle() == 3
    for name in ("A.zh.srt", "B.zh.srt", "Clip three [three].zh.srt"):
        assert (cfg.share_dir / name).exists()


def test_find_source_srt_with_brackets(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg)
    video = add_video(cfg, "Title [id] (x).mp4")
    write_srt(cfg.share_dir / "Title [id] (x).ja.srt", [Cue(0, 1, "a")])
    write_srt(cfg.share_dir / "Title [id] (x).zh.srt", [Cue(0, 1, "b")])
    write_srt(cfg.share_dir / "Title [id] (x).extra.notalang.srt", [Cue(0, 1, "c")])
    assert w.find_source_srt(video) == (cfg.share_dir / "Title [id] (x).ja.srt", "ja")
    assert glob_escape("a[b]*?") == "a[[]b[]][*][?]"


def test_instance_lock(tmp_path):
    first = InstanceLock(tmp_path / "x.lock")
    second = InstanceLock(tmp_path / "x.lock")
    assert first.acquire()
    assert not second.acquire()
    first.release()
    assert second.acquire()
    second.release()


def test_cleanup_downloads(make_cfg):
    cfg = make_cfg()
    w = make_watcher(cfg)
    stale = cfg.downloading_dir / "abc"
    stale.mkdir()
    (stale / "part.mp4.part").write_bytes(b"x")
    w.cleanup_downloads()
    assert list(cfg.downloading_dir.iterdir()) == []


# ----- organize_into_folders ---------------------------------------------------

def test_finished_video_moves_into_its_own_folder(make_cfg):
    cfg = make_cfg(organize_into_folders=True)
    w = make_watcher(cfg)
    add_video(cfg, "Movie [abc].mp4")
    (cfg.share_dir / "Other [x].mp4").write_bytes(b"1" * 10)  # unrelated, not finished yet
    w.run_once()
    folder = cfg.share_dir / "Movie [abc]"
    assert sorted(p.name for p in folder.iterdir()) == [
        "Movie [abc].ja.srt",
        "Movie [abc].mp4",
        "Movie [abc].zh.srt",
    ]
    assert not (cfg.share_dir / "Movie [abc].mp4").exists()
    assert "-> Movie [abc]/" in cfg.status_file.read_text(encoding="utf-8")
    # Next pass: nothing is reprocessed, the other video is processed and moved too
    w.run_once()
    assert len(w.transcriber.calls) == 2
    assert (cfg.share_dir / "Other [x]" / "Other [x].zh.srt").exists()


def test_failed_video_stays_in_root(make_cfg):
    cfg = make_cfg(organize_into_folders=True)
    w = make_watcher(cfg, translator=FakeTranslator(error=RuntimeError("API down")))
    add_video(cfg)
    w.run_once()
    assert (cfg.share_dir / "Movie.mp4").exists()
    assert (cfg.share_dir / "Movie.failed.txt").exists()
    assert not (cfg.share_dir / "Movie").exists()


def test_existing_finished_videos_are_organized(make_cfg):
    cfg = make_cfg(organize_into_folders=True)
    w = make_watcher(cfg)
    add_video(cfg, "Old.mkv")
    write_srt(cfg.share_dir / "Old.zh.srt", [Cue(0, 1, "x")])
    write_srt(cfg.share_dir / "Old.ko.srt", [Cue(0, 1, "y")])
    write_srt(cfg.share_dir / "Old.notes.srt", [Cue(0, 1, "z")])  # not a language tag: left alone
    w.run_once()
    assert w.transcriber.calls == []
    assert sorted(p.name for p in (cfg.share_dir / "Old").iterdir()) == ["Old.ko.srt", "Old.mkv", "Old.zh.srt"]
    assert (cfg.share_dir / "Old.notes.srt").exists()


def test_video_in_use_is_retried(make_cfg, monkeypatch):
    import autosub.watcher as watcher_mod

    cfg = make_cfg(organize_into_folders=True)
    w = make_watcher(cfg)
    add_video(cfg)
    real_replace = os.replace
    busy = {"on": True}

    def fake_replace(src, dst):
        if busy["on"] and str(src).endswith(".mp4"):
            raise PermissionError("file is being used by another process")
        return real_replace(src, dst)

    monkeypatch.setattr(watcher_mod.os, "replace", fake_replace)
    w.run_once()
    # Nothing separated: video and both subtitles still together in the root
    for name in ("Movie.mp4", "Movie.zh.srt", "Movie.ja.srt"):
        assert (cfg.share_dir / name).exists()
    busy["on"] = False
    w.run_once()
    assert (cfg.share_dir / "Movie" / "Movie.mp4").exists()
    assert (cfg.share_dir / "Movie" / "Movie.zh.srt").exists()
    assert len(w.transcriber.calls) == 1  # not transcribed again


def test_leftover_subtitle_follows_its_video(make_cfg):
    cfg = make_cfg(organize_into_folders=True)
    w = make_watcher(cfg)
    folder = cfg.share_dir / "Show"
    folder.mkdir()
    (folder / "Show.mp4").write_bytes(b"v")
    write_srt(folder / "Show.zh.srt", [Cue(0, 1, "a")])
    write_srt(cfg.share_dir / "Show.en.srt", [Cue(0, 1, "b")])
    w.run_once()
    assert (folder / "Show.en.srt").exists() and not (cfg.share_dir / "Show.en.srt").exists()


def test_name_collision_uses_numbered_folder(make_cfg):
    cfg = make_cfg(organize_into_folders=True)
    w = make_watcher(cfg)
    old = cfg.share_dir / "Movie"
    old.mkdir()
    (old / "Movie.mp4").write_bytes(b"older")
    add_video(cfg)
    w.run_once()
    assert (old / "Movie.mp4").read_bytes() == b"older"
    assert (cfg.share_dir / "Movie (2)" / "Movie.mp4").exists()
    assert (cfg.share_dir / "Movie (2)" / "Movie.zh.srt").exists()


def test_resent_link_finds_video_in_folder(make_cfg):
    cfg = make_cfg(organize_into_folders=True)
    w = make_watcher(cfg)
    link = cfg.links_dir / "e.txt"
    link.write_text("https://example.com/v/four", encoding="utf-8")
    age(link)
    w.run_once()
    folder = cfg.share_dir / "Clip four [four]"
    assert (folder / "Clip four [four].zh.srt").exists()
    assert len(w.transcriber.calls) == 1
