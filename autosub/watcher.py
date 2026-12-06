"""Main loop: process queued links and new videos in the share folder.

Per video:  site/cached source subtitles  ->  else Whisper  ->  translate  ->  <stem>.zh.srt
Failures produce <stem>.failed.txt (delete it to retry). Links end up in
links/done or links/failed (with the error appended).
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .downloader import VIDEO_EXTS, Downloader, DownloadFailed, video_folder_name
from .srt import atomic_write_text, read_srt, write_srt
from .transcriber import Transcriber
from .translator import Translator

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
LANG_TAG_RE = re.compile(r"^[a-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})?$")
LINK_MIN_AGE = 2.0  # seconds; a links/*.txt file must be at least this old
EMPTY_FILE_GRACE = 60.0  # seconds an empty video file may stay empty before it is ignored


def fmt_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


class InstanceLock:
    """Exclusive lock file so only one autosub runs per share folder."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover - not the target platform
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        self._fh.close()
        self._fh = None


@dataclass
class _Seen:
    size: int
    mtime: float
    since: float  # monotonic time when this (size, mtime) was first observed


class Status:
    """Writes STATUS.txt (current job + recent results)."""

    def __init__(self, path: Path, history: int = 15):
        self.path = path
        self.current = "Idle"
        self.queue_info = ""
        self.recent: deque[str] = deque(maxlen=history)
        self._lock = threading.Lock()

    def set(self, current: str) -> None:
        with self._lock:
            self.current = current
            self._write()

    def result(self, ok: bool, text: str) -> None:
        with self._lock:
            tag = "OK    " if ok else "FAILED"
            self.recent.appendleft(f"{datetime.now():%Y-%m-%d %H:%M}  {tag}  {text}")
            self._write()

    def set_queue(self, info: str) -> None:
        with self._lock:
            if info != self.queue_info:
                self.queue_info = info
                self._write()

    def _write(self) -> None:
        lines = [
            f"autosub status - updated {datetime.now():%Y-%m-%d %H:%M:%S}",
            "",
            f"Now: {self.current}",
        ]
        if self.queue_info:
            lines.append(f"Queue: {self.queue_info}")
        lines += ["", "Recent:"]
        lines += [f"  {r}" for r in self.recent] or ["  (nothing yet)"]
        try:
            atomic_write_text(self.path, "\r\n".join(lines) + "\r\n")
        except OSError as exc:
            log.warning("Could not write %s: %s", self.path, exc)


class Watcher:
    def __init__(
        self,
        cfg,
        transcriber: Transcriber | None = None,
        translator: Translator | None = None,
        downloader: Downloader | None = None,
        clock=time.monotonic,
    ):
        self.cfg = cfg
        self.transcriber = transcriber or Transcriber(cfg.whisper, cfg.segment)
        self.translator = translator or Translator(cfg.translator)
        self.downloader = downloader or Downloader(cfg)
        self.status = Status(cfg.status_file)
        self.wake = threading.Event()
        self.stop_event = threading.Event()
        self._seen: dict[Path, _Seen] = {}
        self._clock = clock

    # ----- setup -----------------------------------------------------------
    def prepare_dirs(self) -> None:
        for d in (
            self.cfg.share_dir,
            self.cfg.links_dir,
            self.cfg.links_done_dir,
            self.cfg.links_failed_dir,
            self.cfg.work_dir,
            self.cfg.downloading_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    def cleanup_downloads(self) -> None:
        """Remove leftovers of downloads interrupted by a crash or shutdown."""
        for child in self.cfg.downloading_dir.iterdir():
            log.info("Removing stale download folder %s", child.name)
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)

    # ----- paths -----------------------------------------------------------
    def subtitle_path(self, video: Path) -> Path:
        return video.with_name(video.stem + self.cfg.subtitle_suffix)

    def failed_path(self, video: Path) -> Path:
        return video.with_name(video.stem + ".failed.txt")

    def find_source_srt(self, video: Path) -> tuple[Path, str] | None:
        """Find a cached original-language subtitle <stem>.<lang>.srt."""
        output_name = self.subtitle_path(video).name.lower()
        found: dict[str, Path] = {}
        prefix = video.stem + "."
        for p in video.parent.glob(f"{glob_escape(video.stem)}.*.srt"):
            if p.name.lower() == output_name or not p.name.startswith(prefix):
                continue
            tag = p.name[len(prefix):-len(".srt")]
            if LANG_TAG_RE.match(tag) and not tag.lower().startswith("zh"):
                found[tag.lower()] = p
        if not found:
            return None
        for lang in self.cfg.download.source_sub_langs:
            for tag, p in found.items():
                if tag == lang.lower() or tag.startswith(lang.lower() + "-"):
                    return p, lang.lower()
        tag, p = sorted(found.items())[0]
        return p, tag.split("-")[0].split("_")[0]

    # ----- scanning --------------------------------------------------------
    def is_candidate(self, path: Path) -> bool:
        if not path.is_file() or path.suffix.lower() not in VIDEO_EXTS:
            return False
        if path.name.startswith((".", "~")):
            return False
        return not self.subtitle_path(path).exists() and not self.failed_path(path).exists()

    def is_settled(self, path: Path) -> bool:
        """True once size and mtime have not changed for settle_seconds."""
        try:
            st = path.stat()
        except OSError:
            self._seen.pop(path, None)
            return False
        now = self._clock()
        seen = self._seen.get(path)
        if seen is None or seen.size != st.st_size or seen.mtime != st.st_mtime:
            self._seen[path] = _Seen(st.st_size, st.st_mtime, now)
            return self.cfg.settle_seconds <= 0 and st.st_size > 0
        return st.st_size > 0 and now - seen.since >= self.cfg.settle_seconds

    def pending_videos(self) -> tuple[list[Path], int]:
        """Return (settled candidates, number still settling)."""
        ready, settling = [], 0
        try:
            entries = sorted(self.cfg.share_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError as exc:
            log.error("Cannot list %s: %s", self.cfg.share_dir, exc)
            return [], 0
        live = set()
        for path in entries:
            if not self.is_candidate(path):
                continue
            try:
                st = path.stat()
                if st.st_size == 0 and time.time() - st.st_mtime > EMPTY_FILE_GRACE:
                    continue  # an abandoned empty file, not a copy in progress
            except OSError:
                continue
            live.add(path)
            if self.is_settled(path):
                ready.append(path)
            else:
                settling += 1
        for stale in set(self._seen) - live:
            self._seen.pop(stale, None)
        return ready, settling

    def pending_links(self) -> list[Path]:
        now = time.time()
        links = []
        for p in sorted(self.cfg.links_dir.glob("*.txt")):
            try:
                if now - p.stat().st_mtime >= LINK_MIN_AGE:
                    links.append(p)
            except OSError:
                continue
        return links

    # ----- jobs ------------------------------------------------------------
    def process_video(self, video: Path, title: str | None = None) -> bool:
        name = video.name
        title = title or re.sub(r"\s*\[[^\]]+\]$", "", video.stem)
        started = time.monotonic()
        try:
            source = self.find_source_srt(video)
            if source:
                src_path, lang = source
                cues = read_srt(src_path)
                origin = f"source subtitles {src_path.name}"
                log.info("Using source subtitles %s (%d cues)", src_path.name, len(cues))
                if not cues:
                    raise RuntimeError(f"{src_path.name} contains no cues; delete it to re-transcribe")
            else:
                self.status.set(f"Transcribing: {name}")
                log.info("Transcribing %s", name)

                def on_progress(frac: float) -> None:
                    self.status.set(f"Transcribing ({frac:.0%}): {name}")

                result = self.transcriber.transcribe(video, progress=on_progress)
                cues, lang = result.cues, (result.language or "und").lower()
                origin = f"whisper {lang} on {result.device}"
                log.info("Transcribed %s: %d cues, language=%s", name, len(cues), lang)
                if not cues:
                    raise RuntimeError("No speech was detected")
                if lang.startswith("zh"):
                    # Already Chinese: the transcription is the subtitle.
                    write_srt(self.subtitle_path(video), cues)
                    self._done(video, cues, origin, started)
                    return True
                if self.cfg.keep_source_srt:
                    write_srt(video.with_name(f"{video.stem}.{lang}.srt"), cues)

            self.status.set(f"Translating: {name}")

            def on_translate(done: int, total: int) -> None:
                self.status.set(f"Translating ({done}/{total}): {name}")

            translated = self.translator.translate_cues(cues, source_lang=lang, title=title, progress=on_translate)
            if len(translated) != len(cues):
                raise RuntimeError(f"Translation returned {len(translated)} cues for {len(cues)}")
            write_srt(self.subtitle_path(video), translated)
            self._done(video, translated, origin, started)
            return True
        except Exception as exc:
            log.exception("Failed to process %s", name)
            self._write_failed(video, exc)
            self.status.result(False, f"{name} - {short(exc)}")
            return False

    def _done(self, video: Path, cues, origin: str, started: float) -> None:
        took = fmt_duration(time.monotonic() - started)
        out = self.subtitle_path(video).name
        log.info("Wrote %s (%d cues, %s, %s)", out, len(cues), origin, took)
        moved = self.organize(video)
        where = f" -> {moved.parent.name}/" if moved else ""
        self.status.result(True, f"{out} ({len(cues)} cues, {origin}, {took}){where}")

    def _write_failed(self, video: Path, exc: BaseException) -> None:
        text = (
            f"autosub failed to process: {video.name}\n"
            f"Time: {datetime.now():%Y-%m-%d %H:%M:%S}\n"
            f"Error: {short(exc)}\n\n"
            "Delete this file to retry.\n\n"
            "Details:\n"
            + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        )
        try:
            atomic_write_text(self.failed_path(video), text.replace("\n", "\r\n"))
        except OSError as write_exc:
            log.error("Could not write failure file for %s: %s", video.name, write_exc)

    def process_link_file(self, link_file: Path) -> bool:
        try:
            content = link_file.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            log.warning("Cannot read %s: %s", link_file.name, exc)
            return False
        urls = list(dict.fromkeys(m.rstrip(").,;!?") for m in URL_RE.findall(content)))
        if not urls:
            self._finish_link(link_file, ["No http(s) URL found in this file"])
            self.status.result(False, f"links/{link_file.name} - no URL found")
            return False

        errors: list[str] = []
        downloaded = []
        for url in urls:
            self.status.set(f"Downloading: {url}")
            log.info("Downloading %s", url)
            try:
                result = self.downloader.download(url, status=self.status.set)
            except Exception as exc:
                if not isinstance(exc, DownloadFailed):
                    log.exception("Unexpected download error for %s", url)
                else:
                    log.error("Download failed for %s: %s", url, exc)
                errors.append(f"{url}\n  {short(exc)}")
                self.status.result(False, f"download {url} - {short(exc)}")
                continue
            log.info("Downloaded %s -> %s", url, result.video_path.name)
            downloaded.append(result)

        # Move the link file before the long transcription so it is not picked up twice.
        self._finish_link(link_file, errors)
        for result in downloaded:
            video = result.video_path
            if self.subtitle_path(video).exists():
                self.status.result(True, f"{video.name} already has subtitles")
                continue
            self.failed_path(video).unlink(missing_ok=True)
            self.process_video(video, title=result.title)
        return not errors

    def _finish_link(self, link_file: Path, errors: list[str]) -> None:
        target_dir = self.cfg.links_failed_dir if errors else self.cfg.links_done_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / link_file.name
        n = 1
        while target.exists():
            target = target_dir / f"{link_file.stem}-{n}{link_file.suffix}"
            n += 1
        try:
            shutil.move(str(link_file), str(target))
            if errors:
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write(f"\n# Failed at {datetime.now():%Y-%m-%d %H:%M:%S}\n")
                    for err in errors:
                        fh.write("# " + err.replace("\n", "\n# ") + "\n")
        except OSError as exc:
            log.error("Could not move %s: %s", link_file.name, exc)

    # ----- folders ---------------------------------------------------------
    def related_subtitles(self, video: Path) -> list[Path]:
        """Subtitle files next to the video that belong to it: <stem>.zh.srt and <stem>.<lang>.srt."""
        prefix = video.stem + "."
        output = self.subtitle_path(video).name
        found = []
        for p in video.parent.glob(f"{glob_escape(video.stem)}.*.srt"):
            if not p.name.startswith(prefix):
                continue
            tag = p.name[len(prefix):-len(".srt")]
            if p.name == output or LANG_TAG_RE.match(tag):
                found.append(p)
        return sorted(found)

    def folder_for(self, video: Path) -> Path:
        """<share>/<video name>/, or "<name> (2)" if that folder already holds a different file of this name."""
        name = video_folder_name(video.stem)
        folder, n = self.cfg.share_dir / name, 2
        while folder.exists() and (not folder.is_dir() or (folder / video.name).exists()):
            folder = self.cfg.share_dir / f"{name} ({n})"
            n += 1
        return folder

    def organize(self, video: Path) -> Path | None:
        """Move a finished video and its subtitles into their own folder. Returns the new video path.

        The video moves first: if it is open (e.g. being played over SMB) nothing moves
        and the next pass tries again, so subtitles are never separated from a video
        that would then be transcribed again.
        """
        if not self.cfg.organize_into_folders or video.parent != self.cfg.share_dir:
            return None
        if not video.is_file() or not self.subtitle_path(video).exists() or self.failed_path(video).exists():
            return None
        subs = self.related_subtitles(video)
        folder = self.folder_for(video)
        try:
            folder.mkdir(exist_ok=True)
            os.replace(video, folder / video.name)
        except OSError as exc:
            log.info("Cannot move %s into its folder yet (%s); will retry", video.name, exc)
            return None
        for sub in subs:
            try:
                os.replace(sub, folder / sub.name)
            except OSError as exc:
                log.warning("Could not move %s (%s); will retry", sub.name, exc)
        log.info("Moved %s and %d subtitle file(s) into %s", video.name, len(subs), folder.name)
        return folder / video.name

    def organize_pending(self) -> None:
        """Move finished videos still in the share root, and subtitles left behind by a failed move."""
        if not self.cfg.organize_into_folders:
            return
        try:
            entries = sorted(self.cfg.share_dir.iterdir())
        except OSError:
            return
        for path in entries:
            if path.is_file() and path.suffix.lower() in VIDEO_EXTS and not path.name.startswith((".", "~")):
                self.organize(path)
        for sub in self.cfg.share_dir.glob("*.srt"):
            stem, _, tag = sub.name[: -len(".srt")].rpartition(".")
            if not stem or not (LANG_TAG_RE.match(tag) or sub.name.endswith(self.cfg.subtitle_suffix)):
                continue
            if any((self.cfg.share_dir / (stem + ext)).exists() for ext in VIDEO_EXTS):
                continue  # its video is still in the root
            folder = self.cfg.share_dir / video_folder_name(stem)
            if folder.is_dir() and any(
                p.stem == stem and p.suffix.lower() in VIDEO_EXTS for p in folder.iterdir()
            ):
                try:
                    os.replace(sub, folder / sub.name)
                    log.info("Moved leftover %s into %s", sub.name, folder.name)
                except OSError as exc:
                    log.warning("Could not move %s (%s)", sub.name, exc)

    # ----- loop ------------------------------------------------------------
    def update_queue_info(self) -> None:
        try:
            n_links = len(list(self.cfg.links_dir.glob("*.txt")))
        except OSError:
            n_links = 0
        self.status.set_queue(f"{n_links} link(s) waiting" if n_links else "")

    def run_once(self) -> tuple[int, int]:
        """One pass. Returns (jobs processed, videos still settling)."""
        jobs = 0
        self.organize_pending()
        for link in self.pending_links():
            if self.stop_event.is_set():
                return jobs, 0
            self.update_queue_info()
            self.process_link_file(link)
            jobs += 1
        ready, settling = self.pending_videos()
        for video in ready:
            if self.stop_event.is_set():
                break
            if not self.is_candidate(video):
                continue
            self.update_queue_info()
            self.process_video(video)
            jobs += 1
        if jobs:
            self.status.set("Idle")
        self.update_queue_info()
        return jobs, settling

    def run_until_idle(self) -> int:
        """Used by --once: keep going until nothing is queued or settling."""
        total = 0
        while not self.stop_event.is_set():
            jobs, settling = self.run_once()
            total += jobs
            waiting_links = bool(list(self.cfg.links_dir.glob("*.txt")))
            if not jobs and not settling and not waiting_links:
                break
            if not jobs:
                self.stop_event.wait(min(1.0, max(self.cfg.poll_interval, 0.1)))
        return total

    def run_forever(self) -> None:
        self.status.set("Idle")
        log.info("Watching %s (poll every %ss)", self.cfg.share_dir, self.cfg.poll_interval)
        while not self.stop_event.is_set():
            try:
                self.run_once()
            except Exception:
                log.exception("Unexpected error in main loop")
                self.status.set("Error in main loop, see _autosub/autosub.log")
            self.wake.wait(self.cfg.poll_interval)
            self.wake.clear()


def glob_escape(text: str) -> str:
    """Escape glob metacharacters ([ ] * ?) - video names often contain [id]."""
    return re.sub(r"([\[\]*?])", r"[\1]", text)


def short(exc: BaseException, limit: int = 300) -> str:
    msg = " ".join(str(exc).split()) or type(exc).__name__
    return msg if len(msg) <= limit else msg[: limit - 3] + "..."
