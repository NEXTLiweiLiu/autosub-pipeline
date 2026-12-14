"""yt-dlp downloader.

* Downloads into a private temp folder, then moves the finished video into the
  share folder, so a half-written file is never visible.
* When a page has several videos (e.g. an ad plus the main video), the longest
  entry is chosen.
* Only uploaded (human) subtitles are used; auto-generated captions never are.
"""

from __future__ import annotations

import logging
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from . import netresolve, webvideo
from .srt import read_srt, write_srt

log = logging.getLogger(__name__)

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".ts", ".flv", ".wmv", ".mpg", ".mpeg"}
SUB_EXTS = {".srt", ".vtt", ".ass", ".ssa"}
MAX_PLAYLIST_ITEMS = 50
WEBPAGE_FALLBACK_SKIP_HOSTS = (
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "bilibili.com",
    "b23.tv",
)

_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>|\{\\[^}]*\}")


def video_folder_name(stem: str) -> str:
    """Folder name for a finished video (Windows drops trailing dots and spaces)."""
    return stem.strip().rstrip(". ") or "video"


class DownloadFailed(RuntimeError):
    pass


class DownloadRejected(DownloadFailed):
    pass


@dataclass
class DownloadResult:
    video_path: Path
    title: str
    source_sub_path: Path | None = None
    source_sub_lang: str | None = None
    duration: float | None = None


class _YdlLogger:
    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            return
        log.debug("yt-dlp: %s", msg)

    def info(self, msg: str) -> None:
        log.debug("yt-dlp: %s", msg)

    def warning(self, msg: str) -> None:
        log.warning("yt-dlp: %s", msg)

    def error(self, msg: str) -> None:
        log.error("yt-dlp: %s", msg)


def iter_entries(info: dict | None) -> Iterable[dict]:
    """Flatten playlists / multi-video pages into video entries."""
    if not info:
        return
    entries = info.get("entries")
    if entries is None:
        yield info
        return
    for entry in entries:
        if entry:
            yield from iter_entries(entry)


def pick_longest(info: dict) -> dict:
    entries = list(iter_entries(info))
    if not entries:
        raise DownloadFailed("No video found on this page")
    if len(entries) > 1:
        log.info(
            "Page has %d videos; durations: %s",
            len(entries),
            ", ".join(str(e.get("duration")) for e in entries),
        )
    return max(entries, key=lambda e: float(e.get("duration") or 0))


def choose_sub_lang(entry: dict, preferred: list[str]) -> tuple[str, str] | None:
    """Return (site_key, base_lang) of the best human subtitle track, or None.

    Only entry['subtitles'] is consulted; entry['automatic_captions'] is ignored on purpose.
    """
    subs = entry.get("subtitles") or {}
    keys = [k for k in subs if k and k.lower() not in ("live_chat", "danmaku", "rechat", "comments")]
    for want in preferred:
        want_l = want.lower()
        exact = [k for k in keys if k.lower() == want_l]
        prefixed = sorted(k for k in keys if k.lower().startswith((want_l + "-", want_l + "_")))
        for key in exact + prefixed:
            return key, want_l
    return None


def clean_sub_text(text: str) -> str:
    text = _TAG_RE.sub("", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    lines = [ln.strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)


class Downloader:
    def __init__(self, cfg, ydl_factory: Callable[[dict], Any] | None = None):
        self.cfg = cfg
        self._ydl_factory = ydl_factory

    def _factory(self):
        if self._ydl_factory is not None:
            return self._ydl_factory
        import yt_dlp

        return yt_dlp.YoutubeDL

    def _download_error_types(self) -> tuple[type, ...]:
        try:
            import yt_dlp

            return (yt_dlp.utils.DownloadError, yt_dlp.utils.ExtractorError)
        except Exception:  # pragma: no cover
            return ()

    def base_opts(self) -> dict:
        dl = self.cfg.download
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": False,
            "noprogress": True,
            "logger": _YdlLogger(),
            "noplaylist": True,
            "playlistend": MAX_PLAYLIST_ITEMS,
            "windowsfilenames": True,
            "writeautomaticsub": False,
            "retries": 5,
            "fragment_retries": 10,
            "socket_timeout": 30,
        }
        if dl.cookies_from_browser:
            opts["cookiesfrombrowser"] = (str(dl.cookies_from_browser),)
        return opts

    def download_opts(self, job_dir: Path, sub_key: str | None, progress_hook=None) -> dict:
        opts = self.base_opts()
        opts.update(
            {
                "outtmpl": {"default": str(job_dir / "%(title).150B [%(id)s].%(ext)s")},
                "format": "bv*+ba/b",
                "merge_output_format": "mp4",
                "concurrent_fragment_downloads": max(1, int(self.cfg.download.concurrent_fragments)),
                "writesubtitles": bool(sub_key),
                "writeautomaticsub": False,
                "subtitleslangs": [sub_key] if sub_key else [],
                "subtitlesformat": "srt/vtt/best",
                "postprocessors": [{"key": "FFmpegSubtitlesConvertor", "format": "srt"}] if sub_key else [],
                "overwrites": True,
                "continuedl": False,
                "progress_hooks": [progress_hook] if progress_hook else [],
            }
        )
        return opts

    def probe(self, url: str) -> dict:
        factory = self._factory()
        with factory(self.base_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
        if not info:
            raise DownloadFailed("yt-dlp returned no information")
        return info

    def download(self, url: str, status: Callable[[str], None] | None = None) -> DownloadResult:
        errors = self._download_error_types()
        catch_types = (DownloadFailed,) + tuple(errors)
        if self._should_use_webpage_fallback(url):
            pinned_ip = netresolve.pinned_ip_for_url(url)
            if pinned_ip:
                log.info(
                    "System DNS for %s appears unusable; using DoH address %s",
                    urlsplit(url).hostname,
                    pinned_ip,
                )
                try:
                    return self._download_webpage(url, status)
                except DownloadRejected:
                    raise
                except webvideo.WebVideoError as web_exc:
                    raise DownloadFailed(f"webpage fallback failed: {web_exc}") from web_exc
        try:
            return self._download(url, status)
        except catch_types as exc:
            if isinstance(exc, DownloadRejected):
                raise
            if isinstance(exc, DownloadFailed):
                primary = exc
                cause = None
            else:
                primary = DownloadFailed(_short_error(exc))
                cause = exc
            if not self._should_use_webpage_fallback(url):
                if cause is not None:
                    raise primary from cause
                raise
            log.warning("yt-dlp failed for %s: %s; trying webpage fallback", url, primary)
            try:
                return self._download_webpage(url, status)
            except webvideo.WebVideoError as web_exc:
                raise DownloadFailed(f"{primary}; webpage fallback failed: {web_exc}") from web_exc

    def _should_use_webpage_fallback(self, url: str) -> bool:
        if not self.cfg.download.webpage_fallback:
            return False
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        return not any(host == blocked or host.endswith("." + blocked) for blocked in WEBPAGE_FALLBACK_SKIP_HOSTS)

    def _download_webpage(self, url: str, status: Callable[[str], None] | None) -> DownloadResult:
        dl = self.cfg.download
        status and status(f"Reading page: {url}")
        video = webvideo.find_video(url, headless=bool(dl.webpage_headless))
        min_duration = float(dl.min_duration or 0)
        if min_duration and video.duration is not None and video.duration < min_duration:
            raise DownloadRejected(
                f"Video is {video.duration:.0f}s, shorter than download.min_duration={dl.min_duration}s: {video.title}"
            )
        log.info("Webpage fallback selected '%s' (%s)", video.title, video.url)
        self.cfg.downloading_dir.mkdir(parents=True, exist_ok=True)
        job_dir = self.cfg.downloading_dir / uuid.uuid4().hex[:12]
        job_dir.mkdir(parents=True)
        try:
            status and status(f"Downloading: {video.title}")
            webvideo.download_video(
                video,
                job_dir,
                threads=max(1, int(dl.webpage_threads)),
                status=status,
            )
            return self._collect(job_dir, video.title, None, None)
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)

    def _download(self, url: str, status: Callable[[str], None] | None) -> DownloadResult:
        dl = self.cfg.download
        status and status(f"Reading page: {url}")
        info = self.probe(url)
        entry = pick_longest(info)
        title = entry.get("title") or entry.get("id") or "video"
        duration = entry.get("duration")
        if dl.min_duration and duration is not None and float(duration) < float(dl.min_duration):
            raise DownloadRejected(
                f"Video is {float(duration):.0f}s, shorter than download.min_duration={dl.min_duration}s: {title}"
            )
        sub = choose_sub_lang(entry, list(dl.source_sub_langs))
        sub_key, sub_lang = sub if sub else (None, None)
        log.info(
            "Selected '%s' (%s s); site subtitles: %s",
            title, duration, sub_key or "none (will transcribe)",
        )

        self.cfg.downloading_dir.mkdir(parents=True, exist_ok=True)
        job_dir = self.cfg.downloading_dir / uuid.uuid4().hex[:12]
        job_dir.mkdir(parents=True)
        try:
            status and status(f"Downloading: {title}")
            factory = self._factory()
            last_pct = -1

            def on_progress(data: dict) -> None:
                nonlocal last_pct
                if not status or data.get("status") != "downloading":
                    return
                total = data.get("total_bytes") or data.get("total_bytes_estimate")
                done = data.get("downloaded_bytes") or 0
                if not total:
                    return
                pct = max(0, min(100, int(done * 100 / total)))
                if pct != last_pct:
                    last_pct = pct
                    status(f"Downloading ({pct}%): {title}")

            with factory(self.download_opts(job_dir, sub_key, on_progress)) as ydl:
                ydl.process_ie_result(dict(entry), download=True)
            return self._collect(job_dir, title, sub_lang, duration)
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)

    def _collect(self, job_dir: Path, title: str, sub_lang: str | None, duration) -> DownloadResult:
        files = [p for p in job_dir.iterdir() if p.is_file() and not p.name.endswith((".part", ".ytdl", ".tmp"))]
        videos = [p for p in files if p.suffix.lower() in VIDEO_EXTS]
        if not videos:
            names = ", ".join(p.name for p in files) or "nothing"
            raise DownloadFailed(f"Download finished but no video file was produced (found: {names})")
        video = max(videos, key=lambda p: p.stat().st_size)
        stem = video.stem
        share = self.cfg.share_dir
        share.mkdir(parents=True, exist_ok=True)

        sub_path: Path | None = None
        existing_sub = share / f"{stem}.{sub_lang}.srt" if sub_lang else None
        if existing_sub is not None and existing_sub.exists():
            # Re-sent link: keep the source subtitles that are already there.
            log.info("Keeping existing %s", existing_sub.name)
            sub_path = existing_sub
        elif sub_lang:
            subs = [p for p in files if p.suffix.lower() == ".srt"]
            if subs:
                cues = read_srt(subs[0])
                for cue in cues:
                    cue.text = clean_sub_text(cue.text)
                cues = [c for c in cues if c.text]
                if cues:
                    sub_path = share / f"{stem}.{sub_lang}.srt"
                    write_srt(sub_path, cues)
                    log.info("Saved site subtitles: %s (%d cues)", sub_path.name, len(cues))
            if sub_path is None:
                log.warning("Site subtitles were expected but could not be used; will transcribe")
                sub_lang = None

        target = share / video.name
        in_folder = share / video_folder_name(stem) / video.name
        if in_folder.exists() and not target.exists():
            # Re-sent link for a video that was already finished and moved into its folder.
            log.warning("%s already exists in %s; keeping the existing file", video.name, in_folder.parent.name)
            target = in_folder
        elif target.exists():
            log.warning("%s already exists in the share folder; keeping the existing file", target.name)
        else:
            shutil.move(str(video), str(target))
        return DownloadResult(
            video_path=target,
            title=title,
            source_sub_path=sub_path,
            source_sub_lang=sub_lang,
            duration=float(duration) if duration is not None else None,
        )


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _short_error(exc: BaseException) -> str:
    msg = _ANSI_RE.sub("", str(exc)).strip()
    if msg.startswith("ERROR: "):
        msg = msg[len("ERROR: "):]
    return msg or type(exc).__name__
