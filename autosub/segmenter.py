"""Re-split Whisper word timestamps into sentence-level subtitle cues.

Rules:
  * A cue ends at sentence-final punctuation.
  * Silence longer than a hard gap always ends a cue, so nothing stays on screen
    while nobody is speaking.
  * A sentence that is too long (duration or characters) is split recursively at
    the best point: a pause longer than pause_split, then a comma, preferring
    balanced halves.
  * Each cue is shown for at least min_display seconds when the next cue allows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .srt import Cue


@dataclass
class Word:
    start: float
    end: float
    text: str  # raw Whisper token text, usually with a leading space for spaced languages


# Full-width / CJK punctuation is written as escapes to keep the source ASCII-only.
SENTENCE_END = set(".?!\u3002\uff1f\uff01\u2026\u203c\u2047\u2048\u2049")
CLOSING = set("\"')]\u201d\u2019\u300d\u300f\uff09\u3011\u300b\u3009")
COMMA_LIKE = set(",;:\uff0c\u3001\uff1b\uff1a\u2014\u2013")

# Lowercase tokens that end with '.' but do not end a sentence.
ABBREVIATIONS = {
    "mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.", "st.", "vs.", "etc.",
    "e.g.", "i.e.", "u.s.", "u.k.", "no.", "vol.", "inc.", "ltd.", "co.", "mt.",
    "approx.", "dept.", "fig.",
}

_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f]")
_SPACES_RE = re.compile(r"\s+")


@dataclass
class SegmentOptions:
    max_duration: float = 7.0
    pause_split: float = 0.8
    max_chars_spaced: int = 84
    max_chars_cjk: int = 32
    min_display: float = 0.8

    @property
    def hard_gap(self) -> float:
        """Silence that always ends a cue, even mid-sentence."""
        return max(2.0, self.pause_split * 2.5)

    @classmethod
    def from_config(cls, seg) -> "SegmentOptions":
        return cls(
            max_duration=float(seg.max_duration),
            pause_split=float(seg.pause_split),
            max_chars_spaced=int(seg.max_chars_spaced),
            max_chars_cjk=int(seg.max_chars_cjk),
            min_display=float(seg.min_display),
        )


def join_words(words: list[Word]) -> str:
    text = "".join(w.text for w in words)
    return _SPACES_RE.sub(" ", text).strip()


def is_cjk_text(text: str) -> bool:
    """True for Japanese/Chinese style text (no spaces between words)."""
    stripped = text.replace(" ", "")
    if not stripped:
        return False
    return len(_CJK_RE.findall(stripped)) / len(stripped) >= 0.3


def _core(token: str) -> str:
    token = token.strip()
    while token and token[-1] in CLOSING:
        token = token[:-1]
    return token


def ends_sentence(token: str) -> bool:
    core = _core(token)
    if not core or core[-1] not in SENTENCE_END:
        return False
    lower = core.lower()
    if lower in ABBREVIATIONS:
        return False
    # Single-letter initials such as "J." or "A.B."
    if re.fullmatch(r"(?:[A-Za-z]\.)+", core) and len(core) <= 4:
        return False
    return True


def ends_clause(token: str) -> bool:
    core = _core(token)
    return bool(core) and core[-1] in COMMA_LIKE


def _clean_words(words: list[Word]) -> list[Word]:
    cleaned: list[Word] = []
    last_end = 0.0
    for w in words:
        if not w.text or not w.text.strip():
            continue
        start = max(float(w.start), 0.0)
        end = max(float(w.end), start)
        # Keep words monotonic; Whisper occasionally emits slightly overlapping times.
        if start < last_end - 0.5:
            start = last_end
            end = max(end, start)
        cleaned.append(Word(start=start, end=end, text=w.text))
        last_end = max(last_end, end)
    return cleaned


def split_sentences(words: list[Word], opts: SegmentOptions) -> list[list[Word]]:
    groups: list[list[Word]] = []
    current: list[Word] = []
    sentence_done = False  # the last word ended a sentence; waiting for closing quotes
    for word in words:
        token = word.text.strip()
        is_closing = bool(token) and all(c in CLOSING for c in token)
        if current and (word.start - current[-1].end >= opts.hard_gap or (sentence_done and not is_closing)):
            groups.append(current)
            current = []
        current.append(word)
        if ends_sentence(word.text):
            sentence_done = True
        elif not is_closing:
            sentence_done = False
    if current:
        groups.append(current)
    return groups


def _too_long(words: list[Word], opts: SegmentOptions) -> bool:
    text = join_words(words)
    limit = opts.max_chars_cjk if is_cjk_text(text) else opts.max_chars_spaced
    duration = words[-1].end - words[0].start
    return len(text) > limit or duration > opts.max_duration


def _best_split(words: list[Word], opts: SegmentOptions) -> int:
    """Index i such that the chunk splits into words[:i] and words[i:]."""
    total = max(len(join_words(words)), 1)
    best_i, best_score = len(words) // 2, float("-inf")
    for i in range(1, len(words)):
        gap = words[i].start - words[i - 1].end
        left_len = len(join_words(words[:i]))
        balance = 1.0 - abs(2 * left_len - total) / total  # 1 = perfectly balanced
        pause = min(gap / opts.pause_split, 2.0) if gap >= opts.pause_split else 0.0
        comma = 1.0 if ends_clause(words[i - 1].text) else 0.0
        score = 2.0 * pause + 1.5 * comma + balance
        if score > best_score:
            best_i, best_score = i, score
    return best_i


def split_long(words: list[Word], opts: SegmentOptions) -> list[list[Word]]:
    if len(words) <= 1 or not _too_long(words, opts):
        return [words]
    i = _best_split(words, opts)
    return split_long(words[:i], opts) + split_long(words[i:], opts)


def apply_min_display(cues: list[Cue], min_display: float) -> list[Cue]:
    for i, cue in enumerate(cues):
        if cue.end - cue.start >= min_display:
            continue
        target = cue.start + min_display
        if i + 1 < len(cues):
            target = min(target, cues[i + 1].start)
        cue.end = max(cue.end, target)
    return cues


def segment_words(words: list[Word], opts: SegmentOptions | None = None) -> list[Cue]:
    opts = opts or SegmentOptions()
    words = _clean_words(words)
    cues: list[Cue] = []
    for sentence in split_sentences(words, opts):
        for chunk in split_long(sentence, opts):
            text = join_words(chunk)
            if not text:
                continue
            cues.append(Cue(start=chunk[0].start, end=chunk[-1].end, text=text))
    apply_min_display(cues, opts.min_display)
    for n, cue in enumerate(cues, start=1):
        cue.index = n
    return cues
