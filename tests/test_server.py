import json
import urllib.error
import urllib.parse
import urllib.request

import pytest

from autosub.server import extract_url, parse_progress, start_server


@pytest.fixture
def server(make_cfg):
    cfg = make_cfg()
    queued = []
    httpd = start_server(cfg, on_queued=queued.append)
    assert httpd is not None
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield cfg, base, queued
    httpd.shutdown()
    httpd.server_close()


def call(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def call_no_redirect(url, data=None, headers=None):
    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8"), dict(err.headers)


def post_json(base, body):
    return call(base + "/add", json.dumps(body).encode(), {"Content-Type": "application/json"})


def link_files(cfg):
    return sorted(cfg.links_dir.glob("*.txt")) if cfg.links_dir.exists() else []


def test_post_json_queues_link(server):
    cfg, base, queued = server
    status, body = post_json(base, {"url": "https://youtu.be/abc", "token": "secret-token"})
    assert status == 200
    assert body == "Queued: https://youtu.be/abc"
    files = link_files(cfg)
    assert len(files) == 1
    assert files[0].read_text(encoding="utf-8").strip() == "https://youtu.be/abc"
    assert queued == ["https://youtu.be/abc"]


def test_share_sheet_text_is_cleaned(server):
    cfg, base, _ = server
    status, body = post_json(base, {"url": "Watch this! https://example.com/v?id=1.", "token": "secret-token"})
    assert status == 200 and body == "Queued: https://example.com/v?id=1"


def test_bad_token_rejected(server):
    cfg, base, queued = server
    status, body = post_json(base, {"url": "https://youtu.be/abc", "token": "wrong"})
    assert status == 401 and "invalid token" in body
    status, _ = post_json(base, {"url": "https://youtu.be/abc"})
    assert status == 401
    assert link_files(cfg) == [] and queued == []


def test_missing_or_invalid_url(server):
    cfg, base, _ = server
    status, body = post_json(base, {"url": "not a link", "token": "secret-token"})
    assert status == 400
    status, body = call(base + "/add", b"{broken", {"Content-Type": "application/json"})
    assert status == 400
    status, body = call(base + "/add", b"[1]", {"Content-Type": "application/json"})
    assert status == 400
    assert link_files(cfg) == []


def test_get_add(server):
    cfg, base, _ = server
    query = urllib.parse.urlencode({"url": "https://www.bilibili.com/video/BV1", "token": "secret-token"})
    status, body = call(f"{base}/add?{query}")
    assert status == 200 and body.startswith("Queued: https://www.bilibili.com/video/BV1")
    status, _ = call(f"{base}/add?url=https://x.y&token=nope")
    assert status == 401


def test_form_post_redirects_to_status_page(server):
    cfg, base, _ = server
    data = urllib.parse.urlencode({"url": "https://youtu.be/form", "token": "secret-token"}).encode()
    status, body, headers = call_no_redirect(
        base + "/add", data, {"Content-Type": "application/x-www-form-urlencoded"}
    )
    assert status == 303
    assert headers.get("Location") == "/"
    assert body == ""
    assert len(link_files(cfg)) == 1
    status, body = call(base + "/")
    assert status == 200 and "https://youtu.be/form" not in body


def test_form_error_page_does_not_auto_refresh_add(server):
    cfg, base, _ = server
    data = urllib.parse.urlencode({"url": "https://youtu.be/form", "token": "wrong"}).encode()
    status, body, _ = call_no_redirect(
        base + "/add", data, {"Content-Type": "application/x-www-form-urlencoded"}
    )
    assert status == 401
    assert 'http-equiv="refresh"' not in body
    assert link_files(cfg) == []


def test_status_page_escapes_content(server):
    cfg, base, _ = server
    cfg.share_dir.mkdir(parents=True, exist_ok=True)
    cfg.status_file.write_text("Now: <script>x</script>", encoding="utf-8")
    status, body = call(base + "/")
    assert status == 200
    assert "&lt;script&gt;" in body and "<script>x" not in body
    assert '<form method="post" action="/add">' in body
    assert 'name="token"' in body
    status, body = call(base + "/status")
    assert status == 200 and body.startswith("Now:")
    status, _ = call(base + "/nope")
    assert status == 404


@pytest.mark.parametrize(
    "text, stage, percent, busy",
    [
        ("Now: Idle", "idle", None, False),
        ("Now: Downloading: Video", "downloading", None, True),
        ("Now: Downloading (50%): Video", "downloading", 50, True),
        ("Now: Transcribing (42%): video.mp4", "transcribing", 42, True),
        ("Now: Translating (3/12): video.mp4", "translating", 25, True),
        ("Now: Error in main loop", "error", None, False),
    ],
)
def test_parse_progress(text, stage, percent, busy):
    data = parse_progress(text)
    assert data["status"] == text
    assert data["stage"] == stage
    assert data["percent"] == percent
    assert data["busy"] is busy


def test_status_page_has_live_progress_bar(server):
    cfg, base, _ = server
    cfg.share_dir.mkdir(parents=True, exist_ok=True)
    cfg.status_file.write_text("Now: Transcribing (42%): video.mp4\n", encoding="utf-8")
    status, body = call(base + "/")
    assert status == 200
    assert 'id="progress-bar"' in body
    assert "width:42%" in body
    assert "Transcribing 42%" in body
    assert "/status.json" in body
    status, body = call(base + "/status.json")
    assert status == 200
    data = json.loads(body)
    assert data["stage"] == "transcribing" and data["percent"] == 42


def test_server_without_token_accepts_tokenless_requests(make_cfg, monkeypatch):
    monkeypatch.delenv("TEST_TOKEN")
    cfg = make_cfg()
    queued = []
    httpd = start_server(cfg, on_queued=queued.append)
    assert httpd is not None
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        status, body = post_json(base, {"url": "https://youtu.be/no-token"})
        assert status == 200 and body == "Queued: https://youtu.be/no-token"
        assert queued == ["https://youtu.be/no-token"]
        data = urllib.parse.urlencode({"url": "https://youtu.be/form-no-token"}).encode()
        status, _, headers = call_no_redirect(
            base + "/add", data, {"Content-Type": "application/x-www-form-urlencoded"}
        )
        assert status == 303 and headers.get("Location") == "/"
        status, body = call(base + "/")
        assert status == 200 and 'name="token"' not in body
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_server_disabled(make_cfg):
    assert start_server(make_cfg(server={"enabled": False})) is None


def test_extract_url():
    assert extract_url(["", "see https://a.b/c"]) == "https://a.b/c"
    assert extract_url("x (https://a.b/c).") == "https://a.b/c"
    assert extract_url("ftp://a.b") is None
    assert extract_url(None) is None


def test_browser_open_of_add_explains(server):
    cfg, base, queued = server
    status, body = call(base + "/add")
    assert status == 400
    assert "for the iPad Shortcut" in body and "Status page" in body
    assert link_files(cfg) == [] and queued == []
