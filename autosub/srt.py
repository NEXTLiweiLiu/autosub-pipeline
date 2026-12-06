"""SRT parsing and writing."""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Cue:
    start: float  # seconds
    end: float  # seconds
    text: str
    index: int = 0


_TIME_RE = re.compile(
    r"(?P<h>\d+):(?P<m>\d{1,2}):(?P<s>\d{1,2})(?:[,.](?P<ms>\d{1,3}))?"
)
_ARROW_RE = re.compile(r"^\s*(\S+)\s*-->\s*(\S+)")


def parse_timestamp(value: str) -> float:
    match = _TIME_RE.fullmatch(value.strip())
    if not match:
        raise ValueError(f"Invalid SRT timestamp: {value!r}")
    ms = (match.group("ms") or "0").ljust(3, "0")
    return (
        int(match.group("h")) * 3600
        + int(match.group("m")) * 60
        + int(match.group("s"))
        + int(ms) / 1000.0
    )


def format_timestamp(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def parse_srt(text: str) -> list[Cue]:
    """Parse SRT text. Tolerates BOM, CRLF, missing index lines and '.' millis."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues: list[Cue] = []
    for block in re.split(r"\n\s*\n", text):
        lines = [ln for ln in block.split("\n")]
        while lines and not lines[0].strip():
            lines.pop(0)
        if not lines:
            continue
        arrow_at = next((i for i, ln in enumerate(lines[:3]) if "-->" in ln), None)
        if arrow_at is None:
            continue
        match = _ARROW_RE.match(lines[arrow_at])
        if not match:
            continue
        try:
            start = parse_timestamp(match.group(1))
            end = parse_timestamp(match.group(2))
        except ValueError:
            continue
        body = "\n".join(ln.rstrip() for ln in lines[arrow_at + 1:]).strip("\n")
        if not body.strip():
            continue
        cues.append(Cue(start=start, end=end, text=body, index=len(cues) + 1))
    return cues


def format_srt(cues: list[Cue]) -> str:
    parts = []
    for number, cue in enumerate(cues, start=1):
        text = cue.text.strip() or " "
        parts.append(
            f"{number}\n{format_timestamp(cue.start)} --> {format_timestamp(cue.end)}\n{text}\n"
        )
    return "\n".join(parts)


def read_srt(path: Path | str) -> list[Cue]:
    raw = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            return parse_srt(raw.decode(encoding))
        except UnicodeDecodeError:
            continue
    return parse_srt(raw.decode("utf-8", errors="replace"))


def atomic_write_text(path: Path | str, content: str, encoding: str = "utf-8") -> None:
    """Write to a temp file in the same folder, then os.replace it into place."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_srt(path: Path | str, cues: list[Cue]) -> None:
    # UTF-8 with BOM: VLC for iPad reads BOM-less .srt files as Windows-1252,
    # which turns Chinese into mojibake. Every reader here uses utf-8-sig.
    atomic_write_text(path, format_srt(cues), encoding="utf-8-sig")
