"""Fallback downloader for pages yt-dlp cannot handle.

Opens the page in Playwright Chromium, collects direct video URLs from
<video> elements, network requests and the page HTML, picks the best
candidate, then downloads it with parallel HTTP range requests. Large files
are split across threads when the server supports them.
"""

from __future__ import annotations

import concurrent.futures
import html as html_lib
import http.client
import logging
import re
import shutil
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from . import netresolve

log = logging.getLogger(__name__)

AD_WORDS = frozenset(
    {"ad", "ads", "banner", "promo", "trailer", "preview", "teaser", "commercial", "preroll"}
)
AD_DOMAINS = ("doubleclick", "googlesyndication", "adservice", "exoclick", "juicyads", "trafficjunky")
STOP_WORDS = frozenset(
    {
        "with", "and", "the", "for", "from", "that", "this", "her", "his", "its",
        "are", "was", "but", "not", "you", "all", "can", "had", "has", "have",
        "one", "our", "out", "day", "get", "may", "new", "now", "old", "see",
        "two", "way", "who", "boy", "did", "she", "use", "your", "video",
        "sex", "porn", "movie",
    }
)

VIDEO_EXTS = (".mp4", ".webm", ".m4v", ".mov", ".mkv", ".avi")
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_HTML_URL_RE = re.compile(r'https?://[^\s"\'<>\\]+', re.IGNORECASE)


class WebVideoError(RuntimeError):
    pass


@dataclass
class PageVideo:
    url: str
    page_url: str
    filename: str
    title: str
    user_agent: str = ""
    cookies: str = ""
    duration: float | None = None


def is_http_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


def slug_from_url(page_url: str) -> str:
    path = urlsplit(page_url).path.rstrip("/")
    slug = unquote(path.rsplit("/", 1)[-1]).lower() if path else ""
    slug = re.sub(r"^video-", "", slug)
    slug = re.sub(r"\.(?:html?|php|aspx?)$", "", slug)
    return re.sub(r"-(?:19|20)\d{2}$", "", slug)


def page_keywords(page_url: str) -> list[str]:
    return [
        word
        for word in re.split(r"[-_]+", slug_from_url(page_url))
        if len(word) > 2 and word not in STOP_WORDS
    ]


def is_ad_url(url: str) -> bool:
    lower = url.lower()
    parts = re.split(r"[/._-]+", lower)
    if any(word in parts for word in AD_WORDS):
        return True
    return any(domain in lower for domain in AD_DOMAINS)


def score_candidate(url: str, keywords: Sequence[str], video_srcs: Sequence[str] = ()) -> int:
    if not is_http_url(url):
        return -10_000
    filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1]).lower()
    score = 0
    for keyword in keywords:
        if keyword in filename:
            score += 10
    if len(keywords) >= 2 and all(keyword in filename for keyword in keywords[:3]):
        score += 20
    if url in video_srcs:
        score += 5
    if is_ad_url(url):
        score -= 100
    return score


def pick_candidate(
    candidates: Iterable[str],
    page_url: str,
    video_srcs: Sequence[str] = (),
) -> str | None:
    unique: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        url = (candidate or "").strip()
        if not is_http_url(url) or url in seen:
            continue
        seen.add(url)
        unique.append(url)
    if not unique:
        return None
    keywords = page_keywords(page_url)
    scored = sorted(
        ((score_candidate(url, keywords, video_srcs), url) for url in unique),
        key=lambda item: item[0],
        reverse=True,
    )
    if log.isEnabledFor(logging.DEBUG):
        log.debug("Webpage candidates: %s", scored[:10])
    return scored[0][1]


def html_video_urls(markup: str) -> list[str]:
    text = html_lib.unescape(markup).replace("\\/", "/")
    found: list[str] = []
    for match in _HTML_URL_RE.finditer(text):
        url = match.group(0).rstrip(").,;!?\u3002\uff0c")
        if ".mp4" in urlsplit(url).path.lower():
            found.append(url)
    return found


def sanitize_filename(name: str, default_ext: str = ".mp4") -> str:
    name = unquote(name or "").strip()
    name = _INVALID_FILENAME_RE.sub("_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "video"
    suffix = Path(name).suffix
    lower_suffix = suffix.lower()
    if lower_suffix not in VIDEO_EXTS:
        if suffix and suffix[1:].isalnum() and len(suffix) <= 6:
            stem = name[: -len(suffix)]
        else:
            stem = name
        suffix = default_ext
    else:
        stem = name[: -len(suffix)]
        suffix = lower_suffix
    stem = stem.rstrip(" .") or "video"
    if stem.upper() in _RESERVED_NAMES:
        stem = "_" + stem
    return stem[: 150 - len(suffix)].rstrip(" .") + suffix


def filename_for_target(target_url: str, page_url: str, page_title: str) -> str:
    url_name = unquote(urlsplit(target_url).path.rsplit("/", 1)[-1])
    if url_name and Path(url_name).suffix.lower() in VIDEO_EXTS:
        return sanitize_filename(url_name)
    fallback = page_title.strip() or slug_from_url(page_url) or "video"
    return sanitize_filename(fallback + ".mp4")


def duration_for_target(video_elements: Iterable[dict], target_url: str) -> float | None:
    matched: list[float] = []
    durations: list[float] = []
    for video in video_elements:
        try:
            duration = float(video.get("duration") or 0)
        except (TypeError, ValueError):
            continue
        if duration <= 0:
            continue
        durations.append(duration)
        sources = [video.get("src") or "", *(video.get("sources") or [])]
        if target_url in sources:
            matched.append(duration)
    if matched:
        return max(matched)
    return max(durations) if durations else None


def _header_value(value: str) -> str:
    return (value or "").replace("\r", "").replace("\n", "")


def find_video(
    page_url: str,
    *,
    headless: bool = True,
    initial_wait_ms: int = 3000,
    play_wait_ms: int = 5000,
    nav_timeout_ms: int = 30000,
) -> PageVideo:
    if not is_http_url(page_url):
        raise WebVideoError(f"Not an http(s) page URL: {page_url}")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise WebVideoError(
            "Playwright is not installed. Run: .venv\\Scripts\\python -m pip install playwright"
        ) from exc

    network_urls: list[str] = []
    proxy = netresolve.proxy_for_url(page_url)
    pinned_ip = None if proxy else netresolve.pinned_ip_for_url(page_url)
    try:
        with sync_playwright() as playwright:
            launch_args = ["--mute-audio"]
            launch_kwargs: dict = {"headless": headless, "args": launch_args}
            if proxy:
                launch_kwargs["proxy"] = {"server": proxy}
            elif pinned_ip:
                host = (urlsplit(page_url).hostname or "").rstrip(".").lower()
                if host:
                    launch_args.append(f"--host-resolver-rules=MAP {host} {pinned_ip}")
            try:
                browser = playwright.chromium.launch(**launch_kwargs)
            except Exception as exc:
                message = str(exc)
                if "Executable doesn't exist" in message or "playwright install" in message.lower():
                    raise WebVideoError(
                        "Playwright Chromium is not installed. Run: .venv\\Scripts\\python -m playwright install chromium"
                    ) from exc
                raise WebVideoError(f"Could not start Chromium: {message}") from exc
            try:
                context = browser.new_context()
                page = context.new_page()

                def on_request(request) -> None:
                    url = request.url
                    if ".mp4" in url.lower() or request.resource_type == "media":
                        network_urls.append(url)

                page.on("request", on_request)
                page.goto(page_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                page.wait_for_timeout(max(0, initial_wait_ms))
                try:
                    page.evaluate(
                        """() => {
                            const v = document.querySelector('video');
                            if (v) {
                                v.muted = true;
                                v.play().catch(() => {});
                            }
                        }"""
                    )
                except Exception:
                    pass
                page.wait_for_timeout(max(0, play_wait_ms))

                video_elements = page.evaluate(
                    """() => {
                        const out = [];
                        document.querySelectorAll('video').forEach(v => {
                            const src = v.currentSrc || v.src || '';
                            const sources = [];
                            v.querySelectorAll('source').forEach(s => sources.push(s.src || ''));
                            out.push({ src: src, sources: sources, duration: Number.isFinite(v.duration) ? v.duration : 0 });
                        });
                        return out;
                    }"""
                )
                markup = page.content()
                page_title = (page.title() or "").strip()

                candidates: list[str] = []
                video_srcs: list[str] = []
                for video in video_elements or []:
                    src = video.get("src") or ""
                    if src:
                        video_srcs.append(src)
                        candidates.append(src)
                    for source in video.get("sources") or []:
                        if source:
                            candidates.append(source)
                candidates.extend(network_urls)
                candidates.extend(html_video_urls(markup))
                target = pick_candidate(candidates, page_url, video_srcs)
                if not target:
                    raise WebVideoError("No downloadable video URL found on the page")
                duration = duration_for_target(video_elements or [], target)

                user_agent = page.evaluate("navigator.userAgent") or ""
                try:
                    cookies = context.cookies([target])
                except Exception:
                    cookies = context.cookies()
                cookie_str = "; ".join(
                    f"{cookie.get('name')}={cookie.get('value')}"
                    for cookie in cookies
                    if cookie.get("name")
                )
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except WebVideoError:
        raise
    except Exception as exc:
        raise WebVideoError(f"Could not read page {page_url}: {exc}") from exc

    filename = filename_for_target(target, page_url, page_title)
    title = page_title or Path(filename).stem or "video"
    log.info("Webpage video selected: %s (title: %s)", target, title)
    return PageVideo(
        url=target,
        page_url=page_url,
        filename=filename,
        title=title,
        user_agent=_header_value(user_agent),
        cookies=_header_value(cookie_str),
        duration=duration,
    )


class _Progress:
    def __init__(self, status: Callable[[str], None] | None, title: str, total: int | None):
        self.status = status
        self.title = title
        self.total = total
        self.last_pct = -1

    def reset(self, total: int | None = None) -> None:
        if total is not None:
            self.total = total
        self.last_pct = -1

    def update(self, done: int) -> None:
        if not self.status or not self.total or self.total <= 0:
            return
        pct = max(0, min(100, int(done * 100 / self.total)))
        if pct != self.last_pct:
            self.last_pct = pct
            self.status(f"Downloading ({pct}%): {self.title}")

    def finish(self) -> None:
        if self.total:
            self.update(self.total)


def _encoded_url(url: str) -> str:
    parts = urlsplit(url)
    path = quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="=&%:@!$'()*+,;/?-._~")
    return urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def _header_int(value: str | None) -> int | None:
    if not value:
        return None
    try:
        number = int(str(value).split(",")[0].strip())
    except ValueError:
        return None
    return number if number > 0 else None


def _request_headers(video: PageVideo, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Accept": "*/*"}
    if video.user_agent:
        headers["User-Agent"] = _header_value(video.user_agent)
    if video.page_url:
        headers["Referer"] = _header_value(video.page_url)
    if video.cookies:
        headers["Cookie"] = _header_value(video.cookies)
    if extra:
        headers.update(extra)
    return headers


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPS handler that connects to a DoH-verified IP when system DNS fails."""

    def __init__(self, pinned_ips: dict[str, str] | None = None):
        super().__init__()
        self._ips = {host.lower(): ip for host, ip in (pinned_ips or {}).items()}

    def https_open(self, req):
        parts = urlsplit("//" + (req.host or ""))
        host = (parts.hostname or "").rstrip(".").lower()
        port = parts.port or 443
        ip = self._ips.get(host)
        if not ip:
            ip = netresolve.pinned_ip_for_host(host, port)
            if ip:
                self._ips[host] = ip
        if not ip:
            return super().https_open(req)

        class PinnedHTTPSConnection(http.client.HTTPSConnection):
            def connect(self):
                if self._tunnel_host:
                    return super().connect()
                self.sock = socket.create_connection(
                    (ip, self.port), self.timeout, self.source_address
                )
                self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)

        return self.do_open(PinnedHTTPSConnection, req, context=self._context)


def _opener_for_url(url: str, pinned_ips: dict[str, str] | None = None):
    if netresolve.proxy_for_url(url):
        return urllib.request.build_opener()
    return urllib.request.build_opener(_PinnedHTTPSHandler(pinned_ips))


def _probe_size(opener, video: PageVideo, headers: dict[str, str]) -> int | None:
    encoded = _encoded_url(video.url)
    try:
        request = urllib.request.Request(encoded, headers=headers, method="HEAD")
        with opener.open(request, timeout=30) as response:
            size = _header_int(response.headers.get("Content-Length"))
            if size:
                return size
    except urllib.error.HTTPError as exc:
        exc.close()
    except Exception:
        pass
    try:
        range_headers = dict(headers)
        range_headers["Range"] = "bytes=0-0"
        request = urllib.request.Request(encoded, headers=range_headers)
        with opener.open(request, timeout=30) as response:
            match = re.search(r"/(\d+)\s*$", response.headers.get("Content-Range") or "")
            if match:
                return int(match.group(1))
            if getattr(response, "status", 200) == 200:
                return _header_int(response.headers.get("Content-Length"))
    except urllib.error.HTTPError as exc:
        exc.close()
    except Exception:
        pass
    return None


class _RangeUnsupported(Exception):
    pass


def _fetch_part(
    url: str,
    headers: dict[str, str],
    start: int,
    end: int,
    part_path: Path,
    pinned_ips: dict[str, str],
) -> None:
    expected = end - start + 1
    last_error: Exception | None = None
    for attempt in range(3):
        part_path.unlink(missing_ok=True)
        opener = _opener_for_url(url, dict(pinned_ips))
        part_headers = dict(headers)
        part_headers["Range"] = f"bytes={start}-{end}"
        try:
            request = urllib.request.Request(_encoded_url(url), headers=part_headers)
            with opener.open(request, timeout=60) as response:
                status = getattr(response, "status", 200)
                if status != 206:
                    raise _RangeUnsupported(f"server returned HTTP {status} for a range request")
                length = _header_int(response.headers.get("Content-Length"))
                if length is not None and length != expected:
                    raise _RangeUnsupported(
                        f"range response has Content-Length {length}, expected {expected}"
                    )
                with open(part_path, "wb") as output:
                    while True:
                        chunk = response.read(128 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
            actual = part_path.stat().st_size if part_path.exists() else 0
            if actual != expected:
                raise _RangeUnsupported(f"range response has {actual} bytes, expected {expected}")
            return
        except _RangeUnsupported:
            part_path.unlink(missing_ok=True)
            raise
        except urllib.error.HTTPError as exc:
            part_path.unlink(missing_ok=True)
            last_error = exc
            retryable = exc.code >= 500 or exc.code in (408, 429)
            code = exc.code
            exc.close()
            if not retryable:
                raise _RangeUnsupported(f"range request failed with HTTP {code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            part_path.unlink(missing_ok=True)
            last_error = exc
        if attempt < 2:
            time.sleep(0.5 * (attempt + 1))
    raise WebVideoError(f"Range request failed: {last_error}")


def _download_multipart(
    video: PageVideo,
    dest: Path,
    headers: dict[str, str],
    total: int,
    threads: int,
    progress: _Progress,
    pinned_ips: dict[str, str],
) -> bool:
    n = min(threads, max(1, total // (512 * 1024)))
    if n <= 1:
        return False
    chunk = total // n
    parts: list[tuple[Path, int, int, int]] = []
    for index in range(n):
        start = index * chunk
        end = total - 1 if index == n - 1 else start + chunk - 1
        parts.append((dest.with_name(f"{dest.name}.part{index}"), start, end, end - start + 1))
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=n, thread_name_prefix="autosub-dl")
    futures: list[concurrent.futures.Future] = []
    try:
        for part_path, start, end, _expected in parts:
            futures.append(
                executor.submit(
                    _fetch_part, video.url, headers, start, end, part_path, dict(pinned_ips)
                )
            )
        while True:
            downloaded = sum(
                part_path.stat().st_size
                for part_path, _start, _end, _expected in parts
                if part_path.exists()
            )
            progress.update(downloaded)
            _done, not_done = concurrent.futures.wait(futures, timeout=0.25)
            if not not_done:
                break
        for future in futures:
            future.result()
        for part_path, _start, _end, expected in parts:
            if not part_path.exists() or part_path.stat().st_size != expected:
                log.warning("Range part size mismatch for %s", part_path.name)
                return False
        with open(dest, "wb") as output:
            for part_path, _start, _end, _expected in parts:
                with open(part_path, "rb") as source:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
        if dest.stat().st_size != total:
            log.warning("Merged file size mismatch: expected %d, got %d", total, dest.stat().st_size)
            dest.unlink(missing_ok=True)
            return False
        return True
    except Exception as exc:
        log.warning("Multi-part download failed: %s", exc)
        dest.unlink(missing_ok=True)
        return False
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
        for part_path, _start, _end, _expected in parts:
            part_path.unlink(missing_ok=True)


def _download_single(
    video: PageVideo,
    dest: Path,
    headers: dict[str, str],
    progress: _Progress,
    pinned_ips: dict[str, str],
) -> None:
    url = _encoded_url(video.url)
    last_error: Exception | None = None
    for attempt in range(3):
        dest.unlink(missing_ok=True)
        opener = _opener_for_url(video.url, dict(pinned_ips))
        try:
            request = urllib.request.Request(url, headers=headers)
            with opener.open(request, timeout=60) as response:
                length = _header_int(response.headers.get("Content-Length"))
                if length and not progress.total:
                    progress.reset(length)
                downloaded = 0
                with open(dest, "wb") as output:
                    while True:
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                        downloaded += len(chunk)
                        progress.update(downloaded)
            if not dest.exists() or dest.stat().st_size == 0:
                raise WebVideoError("Download produced an empty file")
            if progress.total and dest.stat().st_size != progress.total:
                log.warning(
                    "Downloaded size differs from Content-Length (%d vs %d); keeping file",
                    dest.stat().st_size,
                    progress.total,
                )
            return
        except WebVideoError:
            dest.unlink(missing_ok=True)
            raise
        except urllib.error.HTTPError as exc:
            dest.unlink(missing_ok=True)
            last_error = exc
            code = exc.code
            exc.close()
            if not (code >= 500 or code in (408, 429)):
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            dest.unlink(missing_ok=True)
            last_error = exc
        if attempt < 2:
            time.sleep(0.5 * (attempt + 1))
    raise WebVideoError(f"Download failed: {last_error}")


def download_video(
    video: PageVideo,
    dest_dir: Path,
    *,
    threads: int = 8,
    status: Callable[[str], None] | None = None,
) -> Path:
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / sanitize_filename(video.filename)
    headers = _request_headers(video)
    pinned_ips: dict[str, str] = {}
    parts = urlsplit(video.url)
    host = (parts.hostname or "").rstrip(".").lower()
    if host and parts.scheme.lower() == "https" and not netresolve.proxy_for_url(video.url):
        ip = netresolve.pinned_ip_for_host(host, parts.port or 443)
        if ip:
            pinned_ips[host] = ip
    opener = _opener_for_url(video.url, dict(pinned_ips))
    total = _probe_size(opener, video, headers)
    progress = _Progress(status, video.title, total)
    threads = max(1, min(int(threads), 16))
    if total and total >= 2 * 1024 * 1024 and threads > 1:
        if _download_multipart(video, dest, headers, total, threads, progress, pinned_ips):
            progress.finish()
            return dest
        progress.reset()
        log.warning("Multi-part download failed for %s; using a single stream", video.filename)
    _download_single(video, dest, headers, progress, pinned_ips)
    progress.finish()
    return dest
