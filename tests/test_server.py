import json
import urllib.error
import urllib.parse
import urllib.request

import pytest

from autosub.server import extract_url, start_server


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


def test_form_post_returns_html(server):
    cfg, base, _ = server
    data = urllib.parse.urlencode({"url": "https://youtu.be/form", "token": "secret-token"}).encode()
    status, body = call(base + "/add", data, {"Content-Type": "application/x-www-form-urlencoded"})
    assert status == 200
    assert "<html" in body and "Queued: https://youtu.be/form" in body
    assert len(link_files(cfg)) == 1


def test_status_page_escapes_content(server):
    cfg, base, _ = server
    cfg.share_dir.mkdir(parents=True, exist_ok=True)
    cfg.status_file.write_text("Now: <script>x</script>", encoding="utf-8")
    status, body = call(base + "/")
    assert status == 200
    assert "&lt;script&gt;" in body and "<script>x" not in body
    assert '<form method="post" action="/add">' in body
    status, body = call(base + "/status")
    assert status == 200 and body.startswith("Now:")
    status, _ = call(base + "/nope")
    assert status == 404


def test_server_not_started_without_token(make_cfg, monkeypatch):
    cfg = make_cfg()
    monkeypatch.delenv("TEST_TOKEN")
    assert start_server(cfg) is None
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
