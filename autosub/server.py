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


def parse_progress(status: str) -> dict:
    current = "Idle"
    for line in status.splitlines():
        line = line.strip()
        if line.startswith("Now:"):
            current = line.split(":", 1)[1].strip() or "Idle"
            break

    def match(pattern: str):
        return re.match(pattern, current, re.IGNORECASE)

    stage, busy = "idle", False
    if match(r"^Reading page\b"):
        stage, busy = "reading", True
    elif match(r"^Downloading\b"):
        stage, busy = "downloading", True
    elif match(r"^Transcribing\b"):
        stage, busy = "transcribing", True
    elif match(r"^Translating\b"):
        stage, busy = "translating", True
    elif match(r"^Error\b"):
        stage = "error"

    percent = None
    hit = match(r"^(?:Transcribing|Downloading)\s*\((\d+)%\)")
    if hit:
        percent = max(0, min(100, int(hit.group(1))))
    else:
        hit = match(r"^Translating\s*\((\d+)/(\d+)\)")
        if hit and int(hit.group(2)) > 0:
            percent = max(0, min(100, round(int(hit.group(1)) * 100 / int(hit.group(2)))))

    return {
        "status": status,
        "current": current,
        "stage": stage,
        "percent": percent,
        "busy": busy,
    }


def render_status_page(cfg, message: str = "", refresh: bool = True) -> str:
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
    refresh_html = '<meta http-equiv="refresh" content="30">' if refresh else ""
    token_input = (
        '<input name="token" type="password" placeholder="token" autocomplete="current-password" required>'
        if cfg.server.token
        else ""
    )
    progress = parse_progress(status)
    if progress["percent"] is not None:
        bar_width = f'{progress["percent"]}%'
        bar_class = "progress-bar"
        bar_label = f'{progress["stage"].capitalize()} {progress["percent"]}%'
    elif progress["busy"]:
        bar_width = "100%"
        bar_class = "progress-bar indeterminate"
        bar_label = progress["stage"].capitalize()
    elif progress["stage"] == "error":
        bar_width = "100%"
        bar_class = "progress-bar error"
        bar_label = progress["current"]
    else:
        bar_width = "0%"
        bar_class = "progress-bar"
        bar_label = progress["current"]
    progress_css = """
.progress{height:18px;background:#e5e7eb;border-radius:999px;overflow:hidden;margin:1em 0 .4em}
.progress-bar{height:100%;width:0;background:linear-gradient(90deg,#0a66d8,#2f9e44);transition:width .35s ease}
.progress-bar.indeterminate{background:repeating-linear-gradient(45deg,#0a66d8,#0a66d8 10px,#4dabf7 10px,#4dabf7 20px);background-size:28px 28px;animation:progress-slide 1s linear infinite}
.progress-bar.error{background:#e03131}
.progress-label{font-size:.95em;margin-bottom:1em;color:#444}
@keyframes progress-slide{from{background-position:0 0}to{background-position:28px 0}}
"""
    progress_js = """
<script>
(function () {
  const statusEl = document.getElementById('status');
  const bar = document.getElementById('progress-bar');
  const label = document.getElementById('progress-label');
  const names = {idle: 'Idle', reading: 'Reading', downloading: 'Downloading', transcribing: 'Transcribing', translating: 'Translating', error: 'Error'};

  function render(data) {
    if (typeof data.status === 'string') statusEl.textContent = data.status;
    const stage = data.stage || 'idle';
    const percent = data.percent;
    bar.classList.remove('indeterminate', 'error');
    if (typeof percent === 'number') {
      bar.style.width = percent + '%';
      label.textContent = (names[stage] || stage) + ' ' + percent + '%';
    } else if (data.busy) {
      bar.style.width = '100%';
      bar.classList.add('indeterminate');
      label.textContent = names[stage] || stage;
    } else if (stage === 'error') {
      bar.style.width = '100%';
      bar.classList.add('error');
      label.textContent = data.current || 'Error';
    } else {
      bar.style.width = '0%';
      label.textContent = data.current || 'Idle';
    }
  }

  async function refresh() {
    try {
      const resp = await fetch('/status.json', {cache: 'no-store'});
      if (resp.ok) render(await resp.json());
    } catch (err) {}
  }

  refresh();
  setInterval(refresh, 1000);
})();
</script>
"""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{refresh_html}
<title>autosub</title>
<style>
body{{font-family:-apple-system,system-ui,sans-serif;max-width:760px;margin:1.5em auto;padding:0 1em;color:#222}}
pre{{background:#f4f4f4;padding:1em;border-radius:8px;white-space:pre-wrap;word-break:break-word}}
input{{font-size:1em;padding:.5em;width:100%;box-sizing:border-box;margin:.3em 0}}
button{{font-size:1em;padding:.6em 1.4em;border-radius:6px;border:0;background:#0a66d8;color:#fff}}
.muted{{color:#888}} .msg{{background:#e8f4e8;padding:.6em;border-radius:6px}}
{progress_css}
</style></head><body>
<h1>autosub</h1>
{msg_html}
<h2>Add a link</h2>
<form method="post" action="/add">
<input name="url" type="url" placeholder="https://..." required>
{token_input}
<button type="submit">Queue</button>
</form>
<h2>Status</h2>
<div class="progress"><div id="progress-bar" class="{bar_class}" style="width:{bar_width}"></div></div>
<div id="progress-label" class="progress-label">{html.escape(bar_label)}</div>
<pre id="status">{html.escape(status)}</pre>
<h2>Pending links</h2>{ul(pending)}
<h2>Failed links</h2>{ul(failed)}
<h2>Failed videos</h2>{ul(failed_videos)}
{progress_js}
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

    def _redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _check_token(self, token) -> bool:
        expected = self.server.cfg.server.token
        if not expected:
            return True
        if not isinstance(token, str):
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
        if as_html:
            self._redirect("/")
        else:
            self._reply(200, f"Queued: {url}", as_html)

    def _reply(self, code: int, text: str, as_html: bool) -> None:
        if as_html:
            self._send(
                code,
                render_status_page(self.server.cfg, text, refresh=False),
                "text/html; charset=utf-8",
            )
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
                example = (
                    '{"url": "...", "token": "..."}'
                    if self.server.cfg.server.token
                    else '{"url": "..."}'
                )
                self._send(
                    400,
                    "This address is for the iPad Shortcut, not for a browser.\n"
                    f"The Shortcut must send a POST with JSON: {example}.\n"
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
        elif parts.path == "/status.json":
            try:
                text = self.server.cfg.status_file.read_text(encoding="utf-8")
            except OSError:
                text = "(no status yet)"
            self._send(200, json.dumps(parse_progress(text)), "application/json; charset=utf-8")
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
            token_hint = ', "token": "..."' if self.server.cfg.server.token else ""
            self._send(400, f'Error: body must be JSON like {{"url": "..."{token_hint}}}')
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
        log.warning(
            "%s is empty; HTTP server will run without authentication on port %s",
            cfg.server.token_env,
            cfg.server.port,
        )
    try:
        httpd = AutosubHTTPServer((cfg.server.host, int(cfg.server.port)), cfg, on_queued)
    except OSError as exc:
        log.error("HTTP server could not bind port %s: %s", cfg.server.port, exc)
        return None
    thread = threading.Thread(target=httpd.serve_forever, name="autosub-http", daemon=True)
    thread.start()
    log.info("HTTP server listening on %s:%s", cfg.server.host, httpd.server_address[1])
    return httpd
