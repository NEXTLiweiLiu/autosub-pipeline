from pathlib import Path

import pytest

from autosub.downloader import (
    DownloadFailed,
    DownloadRejected,
    Downloader,
    choose_sub_lang,
    clean_sub_text,
    iter_entries,
    pick_longest,
)
from autosub.srt import read_srt

SRT = "1\n00:00:01,000 --> 00:00:02,000\n<i>Hello</i> there\n\n2\n00:00:03,000 --> 00:00:04,000\nBye\n"


class FakeYDL:
    """Mimics yt_dlp.YoutubeDL just enough for Downloader."""

    instances = []

    def __init__(self, info, write_sub=True, fail=None):
        self.info = info
        self.write_sub = write_sub
        self.fail = fail

    def factory(self, opts):
        outer = self

        class Inst:
            def __init__(self):
                self.opts = opts
                FakeYDL.instances.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def extract_info(self, url, download=False):
                assert download is False
                if outer.fail:
                    raise outer.fail
                return outer.info

            def process_ie_result(self, entry, download=True):
                self.processed = entry
                tmpl = self.opts["outtmpl"]["default"]
                folder = Path(tmpl).parent
                stem = f"{entry['title']} [{entry['id']}]"
                (folder / f"{stem}.mp4").write_bytes(b"video" * 100)
                (folder / f"{stem}.f137.mp4.part").write_bytes(b"x")
                if self.opts.get("writesubtitles") and outer.write_sub:
                    lang = self.opts["subtitleslangs"][0]
                    (folder / f"{stem}.{lang}.srt").write_text(SRT, encoding="utf-8")
                return entry

        return Inst()


@pytest.fixture(autouse=True)
def _reset():
    FakeYDL.instances = []


@pytest.fixture(autouse=True)
def _no_dns_pin(monkeypatch):
    from autosub import netresolve

    monkeypatch.setattr(netresolve, "pinned_ip_for_url", lambda _url: None)


def entry(id_, duration, subs=None, auto=None, title=None):
    return {
        "id": id_,
        "title": title or f"Video {id_}",
        "duration": duration,
        "subtitles": subs or {},
        "automatic_captions": auto or {},
    }


def test_pick_longest_flattens_nested():
    info = {"entries": [entry("ad", 15), {"entries": [entry("main", 1500), None]}, entry("nodur", None)]}
    assert [e["id"] for e in iter_entries(info)] == ["ad", "main", "nodur"]
    assert pick_longest(info)["id"] == "main"
    assert pick_longest(entry("single", None))["id"] == "single"
    with pytest.raises(DownloadFailed):
        pick_longest({"entries": []})


def test_choose_sub_lang_ignores_auto_captions():
    e = entry("x", 10, subs={"live_chat": [{}], "ja": [{}], "en-US": [{}]}, auto={"en": [{}]})
    assert choose_sub_lang(e, ["en", "ja"]) == ("en-US", "en")
    assert choose_sub_lang(e, ["ko", "ja"]) == ("ja", "ja")
    only_auto = entry("y", 10, auto={"en": [{}], "ja": [{}]})
    assert choose_sub_lang(only_auto, ["en", "ja", "ko"]) is None
    assert choose_sub_lang(entry("z", 10, subs={"en": [{}], "en-GB": [{}]}), ["en"]) == ("en", "en")


def test_clean_sub_text():
    assert clean_sub_text("<i>Hi</i> {\\an8}there\n\n &amp; more ") == "Hi there\n& more"


def test_download_with_site_subtitles(make_cfg):
    cfg = make_cfg()
    info = {"entries": [entry("ad1", 20), entry("main1", 900, subs={"en": [{"ext": "vtt"}]}, auto={"ja": [{}]})]}
    fake = FakeYDL(info)
    result = Downloader(cfg, ydl_factory=fake.factory).download("https://example.com/watch")
    assert result.video_path == cfg.share_dir / "Video main1 [main1].mp4"
    assert result.video_path.read_bytes() == b"video" * 100
    assert result.title == "Video main1"
    assert result.source_sub_lang == "en"
    assert result.source_sub_path == cfg.share_dir / "Video main1 [main1].en.srt"
    assert [c.text for c in read_srt(result.source_sub_path)] == ["Hello there", "Bye"]
    # Temp folder removed, nothing partial in the share
    assert list(cfg.downloading_dir.iterdir()) == []
    assert sorted(p.name for p in cfg.share_dir.iterdir() if p.is_file()) == [
        "Video main1 [main1].en.srt",
        "Video main1 [main1].mp4",
    ]
    download_opts = FakeYDL.instances[1].opts
    assert download_opts["writeautomaticsub"] is False
    assert download_opts["subtitleslangs"] == ["en"]
    assert FakeYDL.instances[1].processed["id"] == "main1"
    assert FakeYDL.instances[0].opts["writeautomaticsub"] is False


def test_download_without_subtitles(make_cfg):
    cfg = make_cfg()
    fake = FakeYDL(entry("v1", 300, auto={"en": [{}]}))
    result = Downloader(cfg, ydl_factory=fake.factory).download("https://example.com/v1")
    assert result.source_sub_path is None and result.source_sub_lang is None
    opts = FakeYDL.instances[1].opts
    assert opts["writesubtitles"] is False and opts["writeautomaticsub"] is False


def test_download_reports_progress(make_cfg):
    seen = []
    fake = FakeYDL(entry("p1", 60))
    base_factory = fake.factory

    def factory(opts):
        inst = base_factory(opts)
        process = inst.process_ie_result

        def process_with_progress(entry_data, download=True):
            for hook in opts.get("progress_hooks", []):
                hook({"status": "downloading", "downloaded_bytes": 25, "total_bytes": 100})
                hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100})
                hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100})
            return process(entry_data, download)

        inst.process_ie_result = process_with_progress
        return inst

    Downloader(cfg := make_cfg(), ydl_factory=factory).download("https://example.com/p1", status=seen.append)
    assert cfg.share_dir.exists()
    assert "Downloading (25%): Video p1" in seen
    assert seen.count("Downloading (50%): Video p1") == 1


def test_expected_subtitle_missing_falls_back(make_cfg):
    cfg = make_cfg()
    fake = FakeYDL(entry("v2", 300, subs={"ja": [{}]}), write_sub=False)
    result = Downloader(cfg, ydl_factory=fake.factory).download("https://example.com/v2")
    assert result.source_sub_path is None and result.source_sub_lang is None


def test_min_duration_rejects_short(make_cfg, monkeypatch):
    from autosub import webvideo

    cfg = make_cfg(download={"min_duration": 600})
    fake = FakeYDL({"entries": [entry("a", 30), entry("b", 120)]})
    monkeypatch.setattr(webvideo, "find_video", lambda *a, **k: pytest.fail("fallback should not run"))
    with pytest.raises(DownloadFailed, match="shorter than"):
        Downloader(cfg, ydl_factory=fake.factory).download("https://example.com/x")
    assert len(FakeYDL.instances) == 1  # never started downloading


def test_existing_target_is_kept(make_cfg):
    cfg = make_cfg()
    cfg.share_dir.mkdir(parents=True)
    existing = cfg.share_dir / "Video v3 [v3].mp4"
    existing.write_bytes(b"old")
    fake = FakeYDL(entry("v3", 100))
    old_sub = cfg.share_dir / "Video v3 [v3].en.srt"
    old_sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nmine\n", encoding="utf-8")
    fake.info["subtitles"] = {"en": [{}]}
    result = Downloader(cfg, ydl_factory=fake.factory).download("https://example.com/v3")
    assert result.video_path == existing
    assert existing.read_bytes() == b"old"
    assert result.source_sub_path == old_sub
    assert read_srt(old_sub)[0].text == "mine"  # not overwritten


def test_cookies_option(make_cfg):
    cfg = make_cfg(download={"cookies_from_browser": "edge"})
    assert Downloader(cfg).base_opts()["cookiesfrombrowser"] == ("edge",)
    assert "cookiesfrombrowser" not in Downloader(make_cfg()).base_opts()


def test_ytdlp_error_becomes_download_failed(make_cfg):
    yt_dlp = pytest.importorskip("yt_dlp")
    cfg = make_cfg()
    fake = FakeYDL({}, fail=yt_dlp.utils.DownloadError("ERROR: Unsupported URL: https://x"))
    with pytest.raises(DownloadFailed, match="^Unsupported URL"):
        Downloader(cfg, ydl_factory=fake.factory).download("https://x")


def test_concurrent_fragments_option(make_cfg, tmp_path):
    opts = Downloader(make_cfg(download={"concurrent_fragments": 6})).download_opts(tmp_path, None)
    assert opts["concurrent_fragment_downloads"] == 6
    assert Downloader(make_cfg()).download_opts(tmp_path, None)["concurrent_fragment_downloads"] == 4


def test_existing_video_in_its_folder_is_reused(make_cfg):
    cfg = make_cfg()
    folder = cfg.share_dir / "Video v5 [v5]"
    folder.mkdir(parents=True)
    (folder / "Video v5 [v5].mp4").write_bytes(b"done")
    fake = FakeYDL(entry("v5", 100))
    result = Downloader(cfg, ydl_factory=fake.factory).download("https://example.com/v5")
    assert result.video_path == folder / "Video v5 [v5].mp4"
    assert not (cfg.share_dir / "Video v5 [v5].mp4").exists()
    assert list(cfg.downloading_dir.iterdir()) == []


def test_video_folder_name():
    from autosub.downloader import video_folder_name

    assert video_folder_name("Movie [x]") == "Movie [x]"
    assert video_folder_name("Ends with dot. ") == "Ends with dot"
    assert video_folder_name("...") == "video"


def test_webpage_fallback_after_ytdlp_failure(make_cfg, monkeypatch):
    yt_dlp = pytest.importorskip("yt_dlp")
    from autosub import webvideo

    cfg = make_cfg()
    fake = FakeYDL({}, fail=yt_dlp.utils.DownloadError("ERROR: Unsupported URL: https://example.com/x"))
    page_video = webvideo.PageVideo(
        url="https://cdn.example.com/files/Test-Clip.mp4",
        page_url="https://example.com/video-test-clip-2024/",
        filename="Test-Clip.mp4",
        title="Test Clip",
    )
    calls = {}

    def find_video(url, *, headless=True):
        calls["find"] = (url, headless)
        return page_video

    def download_video(video, dest_dir, *, threads=8, status=None):
        calls["download"] = (video, Path(dest_dir), threads)
        status("Downloading (50%): Test Clip")
        path = Path(dest_dir) / video.filename
        path.write_bytes(b"video" * 100)
        return path

    monkeypatch.setattr(webvideo, "find_video", find_video)
    monkeypatch.setattr(webvideo, "download_video", download_video)
    seen = []
    result = Downloader(cfg, ydl_factory=fake.factory).download(
        "https://example.com/video-test-clip-2024/", status=seen.append
    )
    assert result.video_path == cfg.share_dir / "Test-Clip.mp4"
    assert result.title == "Test Clip"
    assert calls["find"] == ("https://example.com/video-test-clip-2024/", True)
    assert calls["download"][2] == 8
    assert "Downloading (50%): Test Clip" in seen
    assert list(cfg.downloading_dir.iterdir()) == []


def test_webpage_fallback_skipped_for_youtube(make_cfg, monkeypatch):
    yt_dlp = pytest.importorskip("yt_dlp")
    from autosub import webvideo

    fake = FakeYDL({}, fail=yt_dlp.utils.DownloadError("ERROR: Unsupported URL"))
    monkeypatch.setattr(webvideo, "find_video", lambda *a, **k: pytest.fail("fallback should be skipped"))
    with pytest.raises(DownloadFailed, match="Unsupported URL"):
        Downloader(make_cfg(), ydl_factory=fake.factory).download("https://www.youtube.com/watch?v=abc")


def test_webpage_fallback_disabled(make_cfg, monkeypatch):
    yt_dlp = pytest.importorskip("yt_dlp")
    from autosub import webvideo

    fake = FakeYDL({}, fail=yt_dlp.utils.DownloadError("ERROR: Unsupported URL"))
    monkeypatch.setattr(webvideo, "find_video", lambda *a, **k: pytest.fail("fallback is disabled"))
    with pytest.raises(DownloadFailed, match="Unsupported URL"):
        Downloader(make_cfg(download={"webpage_fallback": False}), ydl_factory=fake.factory).download(
            "https://example.com/video"
        )


def test_webpage_fallback_failure_mentions_both_errors(make_cfg, monkeypatch):
    yt_dlp = pytest.importorskip("yt_dlp")
    from autosub import webvideo

    fake = FakeYDL({}, fail=yt_dlp.utils.DownloadError("ERROR: Unsupported URL"))

    def fail(*_args, **_kwargs):
        raise webvideo.WebVideoError("No downloadable video URL found on the page")

    monkeypatch.setattr(webvideo, "find_video", fail)
    with pytest.raises(DownloadFailed) as info:
        Downloader(make_cfg(), ydl_factory=fake.factory).download("https://example.com/video")
    message = str(info.value)
    assert "Unsupported URL" in message
    assert "webpage fallback failed" in message
    assert "No downloadable video" in message


def test_webpage_fallback_respects_min_duration(make_cfg, monkeypatch):
    yt_dlp = pytest.importorskip("yt_dlp")
    from autosub import webvideo

    cfg = make_cfg(download={"min_duration": 600})
    fake = FakeYDL({}, fail=yt_dlp.utils.DownloadError("ERROR: Unsupported URL"))
    page_video = webvideo.PageVideo(
        url="https://cdn.example.com/files/short.mp4",
        page_url="https://example.com/video-short",
        filename="short.mp4",
        title="Short",
        duration=30,
    )
    monkeypatch.setattr(webvideo, "find_video", lambda *a, **k: page_video)
    monkeypatch.setattr(webvideo, "download_video", lambda *a, **k: pytest.fail("download should not start"))
    with pytest.raises(DownloadFailed, match="shorter than"):
        Downloader(cfg, ydl_factory=fake.factory).download("https://example.com/video-short")


def test_pinned_webpage_fallback_skips_ytdlp(make_cfg, monkeypatch):
    from autosub import netresolve, webvideo

    cfg = make_cfg()
    monkeypatch.setattr(netresolve, "pinned_ip_for_url", lambda _url: "172.67.129.196")
    fake = FakeYDL({}, fail=AssertionError("yt-dlp must not run"))
    page_video = webvideo.PageVideo(
        url="https://cdn.example.com/files/Pinned-Clip.mp4",
        page_url="https://example.com/video-pinned-clip",
        filename="Pinned-Clip.mp4",
        title="Pinned Clip",
    )
    monkeypatch.setattr(webvideo, "find_video", lambda *a, **k: page_video)

    def download_video(video, dest_dir, *, threads=8, status=None):
        path = Path(dest_dir) / video.filename
        path.write_bytes(b"video" * 100)
        return path

    monkeypatch.setattr(webvideo, "download_video", download_video)
    result = Downloader(cfg, ydl_factory=fake.factory).download("https://example.com/video-pinned-clip")
    assert result.video_path == cfg.share_dir / "Pinned-Clip.mp4"
    assert FakeYDL.instances == []
    assert list(cfg.downloading_dir.iterdir()) == []


def test_pinned_webpage_fallback_keeps_rejection(make_cfg, monkeypatch):
    from autosub import netresolve, webvideo

    cfg = make_cfg(download={"min_duration": 600})
    monkeypatch.setattr(netresolve, "pinned_ip_for_url", lambda _url: "172.67.129.196")
    page_video = webvideo.PageVideo(
        url="https://cdn.example.com/files/short.mp4",
        page_url="https://example.com/video-short",
        filename="short.mp4",
        title="Short",
        duration=30,
    )
    monkeypatch.setattr(webvideo, "find_video", lambda *a, **k: page_video)
    monkeypatch.setattr(webvideo, "download_video", lambda *a, **k: pytest.fail("download should not start"))
    with pytest.raises(DownloadRejected, match="shorter than"):
        Downloader(cfg, ydl_factory=FakeYDL({}).factory).download("https://example.com/video-short")
