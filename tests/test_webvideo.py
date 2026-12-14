import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from autosub import webvideo


def test_page_keywords_from_url():
    assert webvideo.page_keywords("https://example.com/video-Big-Blue-Ocean-2024/") == [
        "big",
        "blue",
        "ocean",
    ]
    assert webvideo.page_keywords("https://example.com/video-with-the/") == []
    assert webvideo.page_keywords("https://example.com/title_The_Old_Sea.html") == ["title", "sea"]


def test_ad_url_detection():
    assert webvideo.is_ad_url("https://cdn.example.com/ads/banner-1.mp4")
    assert webvideo.is_ad_url("https://doubleclick.net/video.mp4")
    assert not webvideo.is_ad_url("https://cdn.example.com/files/ocean-sunset.mp4")


def test_pick_candidate_prefers_keywords_and_current_src():
    page_url = "https://example.com/video-ocean-sunset-2024/"
    ad = "https://cdn.example.com/ads/ocean-sunset.mp4"
    main = "https://cdn.example.com/files/ocean-sunset-1080p.mp4"
    other = "https://cdn.example.com/files/random.mp4"
    assert webvideo.pick_candidate([ad, other, main, "blob:https://example.com/1"], page_url, [main]) == main
    assert webvideo.pick_candidate(["blob:https://example.com/1"], page_url) is None


def test_html_video_urls_unescapes_and_filters():
    markup = (
        '<video src="https://cdn.example.com/a.mp4?x=1&amp;y=2"></video>'
        r'<script>var u="https:\/\/cdn.example.com\/b.mp4";</script>'
        '<a href="https://cdn.example.com/page.html">x</a>'
    )
    assert webvideo.html_video_urls(markup) == [
        "https://cdn.example.com/a.mp4?x=1&y=2",
        "https://cdn.example.com/b.mp4",
    ]


def test_sanitize_filename():
    assert webvideo.sanitize_filename("clip") == "clip.mp4"
    assert webvideo.sanitize_filename("bad/name:?.mp4") == "bad_name__.mp4"
    assert webvideo.sanitize_filename("CON.mp4") == "_CON.mp4"
    assert webvideo.sanitize_filename("  ...  ") == "video.mp4"
    assert webvideo.sanitize_filename("clip.webm") == "clip.webm"
    long_name = webvideo.sanitize_filename("x" * 200 + ".mp4")
    assert len(long_name) <= 150 and long_name.endswith(".mp4")


def test_header_int():
    assert webvideo._header_int("12345") == 12345
    assert webvideo._header_int(" 4096 ") == 4096
    assert webvideo._header_int("0") is None
    assert webvideo._header_int("bad") is None
    assert webvideo._header_int(None) is None


def test_encoded_url_quotes_spaces():
    assert (
        webvideo._encoded_url("https://cdn.example.com/files/My Clip (2013).mp4?token=a b")
        == "https://cdn.example.com/files/My%20Clip%20(2013).mp4?token=a%20b"
    )


def test_progress_updates_only_on_percentage_change():
    seen = []
    progress = webvideo._Progress(seen.append, "Ocean Sunset", 1000)
    progress.update(100)
    progress.update(105)
    progress.update(500)
    progress.finish()
    assert seen == [
        "Downloading (10%): Ocean Sunset",
        "Downloading (50%): Ocean Sunset",
        "Downloading (100%): Ocean Sunset",
    ]


def test_filename_for_target():
    assert (
        webvideo.filename_for_target(
            "https://cdn.example.com/files/My%20Clip.mp4?token=1",
            "https://example.com/video-x-2024",
            "Title",
        )
        == "My Clip.mp4"
    )
    assert (
        webvideo.filename_for_target(
            "https://cdn.example.com/stream/123",
            "https://example.com/video-ocean-sunset-2024",
            "Ocean Sunset",
        )
        == "Ocean Sunset.mp4"
    )


def test_duration_for_target():
    elements = [
        {"src": "https://cdn.example.com/ads/a.mp4", "sources": [], "duration": 15},
        {"src": "https://cdn.example.com/files/main.mp4", "sources": [], "duration": 1200},
    ]
    assert webvideo.duration_for_target(elements, "https://cdn.example.com/files/main.mp4") == 1200
    assert webvideo.duration_for_target(elements, "https://cdn.example.com/unknown.mp4") == 1200
    assert webvideo.duration_for_target([{"duration": None}], "x") is None


def _serve(payload: bytes, support_range: bool, page_html: str | None = None):
    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()

        def do_GET(self):
            path = urlsplit(self.path).path
            if page_html is not None and not path.endswith(".mp4"):
                body = page_html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            data = payload
            header = self.headers.get("Range")
            if support_range and header and header.startswith("bytes="):
                start_s, _, end_s = header[len("bytes=") :].partition("-")
                start = int(start_s)
                end = int(end_s) if end_s else len(data) - 1
                chunk = data[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.mark.parametrize("support_range", [True, False])
def test_download_video_http(tmp_path, support_range):
    payload = (b"0123456789abcdef" * (2 * 1024 * 1024 // 16)) + b"tail"
    server, base = _serve(payload, support_range)
    try:
        seen = []
        video = webvideo.PageVideo(
            url=base + "/video.mp4",
            page_url="https://example.com/video-ocean-sunset-2024",
            filename="Ocean Sunset.mp4",
            title="Ocean Sunset",
            user_agent="test-agent",
            cookies="a=b",
        )
        dest = webvideo.download_video(video, tmp_path, threads=4, status=seen.append)
        assert dest == tmp_path / "Ocean Sunset.mp4"
        assert dest.read_bytes() == payload
        assert not list(tmp_path.glob("*.part*"))
        assert seen and seen[-1] == "Downloading (100%): Ocean Sunset"
    finally:
        server.shutdown()
        server.server_close()


def test_find_video_with_playwright():
    pytest.importorskip("playwright")
    page_html = (
        '<html><head><title>Ocean Sunset</title></head><body>'
        '<video preload="none" src="/files/Ocean-Sunset-1080p.mp4"></video>'
        "</body></html>"
    )
    server, base = _serve(b"", True, page_html)
    try:
        page_url = base + "/video-ocean-sunset-2024/"
        try:
            video = webvideo.find_video(
                page_url,
                headless=True,
                initial_wait_ms=0,
                play_wait_ms=0,
                nav_timeout_ms=10000,
            )
        except webvideo.WebVideoError as exc:
            if "not installed" in str(exc).lower():
                pytest.skip(str(exc))
            raise
        assert video.url == base + "/files/Ocean-Sunset-1080p.mp4"
        assert video.filename == "Ocean-Sunset-1080p.mp4"
        assert video.title == "Ocean Sunset"
    finally:
        server.shutdown()
        server.server_close()
