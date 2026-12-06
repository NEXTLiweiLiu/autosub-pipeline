"""Small HTTP server: status page, link submission form and /add endpoint.

Submitted links are written as .txt files into links/, so the folder watcher is
the single job queue no matter how a link arrives.
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import re
import secrets
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from .srt import atomic_write_text

log = logging.getLogger(__name__)

MAX_BODY = 64 * 1024
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def extract_url(value) -> str | None:
    """Find the first http(s) URL in a string (share sheets often add extra text)."""
    if isinstance(value, list):
        for item in value:
            found = extract_url(item)
            if found:
                return found
        return None
    if not isinstance(value, str):
        return None
    match = _URL_RE.search(value)
    if not match:
        return None
    return match.group(0).rstrip(").,;!?\u3002\uff0c")


def queue_link(links_dir: Path, url: str) -> Path:
    links_dir.mkdir(parents=True, exist_ok=True)
    name = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}.txt"
    path = links_dir / name
    atomic_write_text(path, url + "\n")
    return path


def _list_names(folder: Path, pattern: str, limit: int) -> list[str]:
    if not folder.is_dir():
        return []
    files = sorted(folder.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    return [p.name for p in files[:limit]]


def render_status_page(cfg, message: str = "") -> str:
    try:
        status = cfg.status_file.read_text(encoding="utf-8")
    except OSError:
        status = "(no status yet)"
    pending = _list_names(cfg.links_dir, "*.txt", 20)
    failed = _list_names(cfg.links_failed_dir, "*.txt", 10)
    failed_videos = _list_names(cfg.share_dir, "*.failed.txt", 10)

    def ul(items: list[str]) -> str:
        if not items:
            return "<p class=muted>none</p>"
        return "<ul>" + "".join(f"<li>{html.escape(i)}</li>" for i in items) + "</ul>"

    msg_html = f"<p class=msg>{html.escape(message)}</p>" if message else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="30">
<title>autosub</title>
<style>
body{{font-family:-apple-system,system-ui,sans-serif;max-width:760px;margin:1.5em auto;padding:0 1em;color:#222}}
pre{{background:#f4f4f4;padding:1em;border-radius:8px;white-space:pre-wrap;word-break:break-word}}
input{{font-size:1em;padding:.5em;width:100%;box-sizing:border-box;margin:.3em 0}}
button{{font-size:1em;padding:.6em 1.4em;border-radius:6px;border:0;background:#0a66d8;color:#fff}}
.muted{{color:#888}} .msg{{background:#e8f4e8;padding:.6em;border-radius:6px}}
</style></head><body>
<h1>autosub</h1>
{msg_html}
<h2>Add a link</h2>
<form method="post" action="/add">
<input name="url" type="url" placeholder="https://..." required>
<input name="token" type="password" placeholder="token" autocomplete="current-password" required>
<button type="submit">Queue</button>
</form>
<h2>Status</h2>
<pre>{html.escape(status)}</pre>
<h2>Pending links</h2>{ul(pending)}
<h2>Failed links</h2>{ul(failed)}
<h2>Failed videos</h2>{ul(failed_videos)}
</body></html>"""


class AutosubHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, address, cfg, on_queued: Callable[[str], None] | None = None):
        self.cfg = cfg
        self.on_queued = on_queued
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server: AutosubHTTPServer
    server_version = "autosub"

    # ----- helpers -------------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # never log query strings (token)
        log.debug("HTTP %s %s", self.address_string(), fmt % args)

    def log_request(self, code="-", size="-") -> None:
        path = urlsplit(self.path).path
        log.info("HTTP %s %s %s -> %s", self.client_address[0], self.command, path, code)

    def _send(self, code: int, body: str, content_type: str = "text/plain; charset=utf-8") -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _check_token(self, token) -> bool:
        expected = self.server.cfg.server.token
        if not expected or not isinstance(token, str):
            return False
        return hmac.compare_digest(token.strip().encode("utf-8"), expected.encode("utf-8"))

    def _handle_add(self, url_value, token, as_html: bool) -> None:
        if not self._check_token(token):
            log.warning("Rejected /add from %s: invalid token", self.client_address[0])
            self._reply(401, "Error: invalid token", as_html)
            return
        url = extract_url(url_value)
        if not url:
            self._reply(400, "Error: no http(s) URL found in the request", as_html)
            return
        path = queue_link(self.server.cfg.links_dir, url)
        log.info("Queued %s as %s", url, path.name)
        if self.server.on_queued:
            try:
                self.server.on_queued(url)
            except Exception:  # pragma: no cover
                log.exception("on_queued callback failed")
        self._reply(200, f"Queued: {url}", as_html)

    def _reply(self, code: int, text: str, as_html: bool) -> None:
        if as_html:
            self._send(code, render_status_page(self.server.cfg, text), "text/html; charset=utf-8")
        else:
            self._send(code, text)

    # ----- routes --------------------------------------------------------
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        if parts.path in ("/", "/index.html"):
            self._send(200, render_status_page(self.server.cfg), "text/html; charset=utf-8")
        elif parts.path == "/add":
            query = parse_qs(parts.query)
            if "url" not in query and "token" not in query:
                # Someone opened the Shortcut URL in a browser: explain instead of "invalid token".
                host = self.headers.get("Host") or f"<pc-ip>:{self.server.cfg.server.port}"
                self._send(
                    400,
                    "This address is for the iPad Shortcut, not for a browser.\n"
                    "The Shortcut must send a POST with JSON: {\"url\": \"...\", \"token\": \"...\"}.\n"
                    "To use it: share a video -> \"Send to PC\".\n\n"
                    f"Status page and link form: http://{host}/\n",
                )
                return
            self._handle_add(
                query.get("url", [None])[0], query.get("token", [None])[0], as_html=False
            )
        elif parts.path == "/status":
            try:
                text = self.server.cfg.status_file.read_text(encoding="utf-8")
            except OSError:
                text = "(no status yet)"
            self._send(200, text)
        else:
            self._send(404, "Not found")

    def do_POST(self) -> None:
        parts = urlsplit(self.path)
        if parts.path != "/add":
            self._send(404, "Not found")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY:
            self._send(413, "Error: request too large")
            return
        raw = self.rfile.read(length) if length > 0 else b""
        body = raw.decode("utf-8", errors="replace")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()

        if ctype == "application/x-www-form-urlencoded":
            form = parse_qs(body)
            self._handle_add(form.get("url", [None])[0], form.get("token", [None])[0], as_html=True)
            return
        try:
            data = json.loads(body) if body.strip() else {}
        except json.JSONDecodeError:
            self._send(400, "Error: body must be JSON like {\"url\": \"...\", \"token\": \"...\"}")
            return
        if not isinstance(data, dict):
            self._send(400, "Error: JSON body must be an object")
            return
        self._handle_add(data.get("url"), data.get("token"), as_html=False)


def start_server(cfg, on_queued: Callable[[str], None] | None = None) -> AutosubHTTPServer | None:
    """Start the server in a daemon thread. Returns None if disabled or misconfigured."""
    if not cfg.server.enabled:
        log.info("HTTP server disabled in config")
        return None
    if not cfg.server.token:
        log.error(
            "HTTP server not started: %s is empty. Set it in .env to enable the iPad Shortcut.",
            cfg.server.token_env,
        )
        return None
    try:
        httpd = AutosubHTTPServer((cfg.server.host, int(cfg.server.port)), cfg, on_queued)
    except OSError as exc:
        log.error("HTTP server could not bind port %s: %s", cfg.server.port, exc)
        return None
    thread = threading.Thread(target=httpd.serve_forever, name="autosub-http", daemon=True)
    thread.start()
    log.info("HTTP server listening on %s:%s", cfg.server.host, httpd.server_address[1])
    return httpd
