"""Subtitle translation through any OpenAI-compatible chat API.

Each batch is sent as JSON with cue ids. The model must return exactly the same
ids; otherwise the batch is retried and finally split in half. The output reuses
the source cue timing, so timestamps never move.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable

from .srt import Cue

log = logging.getLogger(__name__)

LANGUAGE_NAMES = {
    "en": "English",
    "ja": "Japanese",
    "ko": "Korean",
    "zh": "Chinese",
    "und": "the original language",
}

ChatFn = Callable[[list[dict]], str]
ProgressFn = Callable[[int, int], None]


class TranslationError(RuntimeError):
    pass


class FatalTranslationError(TranslationError):
    """Errors that retrying or splitting cannot fix (bad API key, unknown model, ...)."""


class BatchMismatch(ValueError):
    pass


SYSTEM_PROMPT = """You are a professional subtitle translator.
Translate subtitle lines from {source} into natural, fluent Simplified Chinese (zh-CN).

Rules:
- The input is JSON: {{"lines": [{{"id": <int>, "text": <string>}}, ...]}}.
- Reply with JSON only, in this exact shape: {{"translations": [{{"id": <int>, "text": <string>}}, ...]}}.
- Return exactly one translation for every input id, using the same ids. Never merge, split, skip or add lines.
- Each line is a separate subtitle on screen; translate it on its own, but use the surrounding lines to understand the meaning.
- Keep names, titles and forms of address consistent with the earlier translations given as context.
- Keep it concise and spoken, like real Chinese subtitles. No notes, no romanization, no quotes around lines.
- If a line is only music, a sound or a symbol (for example "\u266a" or "[Applause]"), translate the sound or keep the symbol.
{extra}"""


def language_name(code: str | None) -> str:
    if not code:
        return LANGUAGE_NAMES["und"]
    return LANGUAGE_NAMES.get(code.lower().split("-")[0], code)


def build_messages(
    batch: list[tuple[int, str]],
    source_lang: str | None,
    title: str,
    context: list[tuple[str, str]],
    extra_instructions: str = "",
) -> list[dict]:
    extra = f"- Additional instructions: {extra_instructions.strip()}\n" if extra_instructions.strip() else ""
    system = SYSTEM_PROMPT.format(source=language_name(source_lang), extra=extra)
    parts = []
    if title:
        parts.append(f"Video title: {title}")
    if context:
        ctx = "\n".join(f"{src} => {dst}" for src, dst in context)
        parts.append("Previous lines and their translations (context only, do not translate again):\n" + ctx)
    payload = {"lines": [{"id": i, "text": t} for i, t in batch]}
    parts.append("Translate these lines. Reply in JSON.\n" + json.dumps(payload, ensure_ascii=False))
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def extract_json(content: str):
    text = (content or "").strip()
    text = _FENCE_RE.sub("", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Try the outermost JSON value: whichever bracket opens first.
    pairs = sorted((("{", "}"), ("[", "]")), key=lambda p: (text.find(p[0]) == -1, text.find(p[0])))
    for opener, closer in pairs:
        start, end = text.find(opener), text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    raise BatchMismatch("Response is not valid JSON")


def parse_translations(content: str, expected_ids: list[int]) -> dict[int, str]:
    data = extract_json(content)
    items = None
    if isinstance(data, dict):
        for key in ("translations", "lines", "items", "result", "data"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
        if items is None and data and all(str(k).strip().lstrip("-").isdigit() for k in data):
            items = [{"id": k, "text": v} for k, v in data.items()]
    elif isinstance(data, list):
        items = data
    if items is None:
        raise BatchMismatch("Response has no translations list")

    result: dict[int, str] = {}
    for item in items:
        if not isinstance(item, dict) or "id" not in item:
            raise BatchMismatch(f"Bad item: {item!r}")
        try:
            cue_id = int(str(item["id"]).strip())
        except ValueError as exc:
            raise BatchMismatch(f"Bad id: {item['id']!r}") from exc
        text = item.get("text", item.get("translation"))
        if not isinstance(text, str):
            raise BatchMismatch(f"Missing text for id {cue_id}")
        if cue_id in result:
            raise BatchMismatch(f"Duplicate id {cue_id}")
        result[cue_id] = text.strip()

    expected = set(expected_ids)
    got = set(result)
    if got != expected:
        missing = sorted(expected - got)
        extra = sorted(got - expected)
        raise BatchMismatch(
            f"Id mismatch: expected {len(expected)}, got {len(got)}; missing={missing[:10]} extra={extra[:10]}"
        )
    return result


def openai_chat_fn(cfg) -> ChatFn:
    """Create a chat function backed by the openai SDK."""
    import openai

    api_key = cfg.api_key
    if not api_key:
        raise FatalTranslationError(f"API key is not set: put {cfg.api_key_env}=... in .env")
    client = openai.OpenAI(
        base_url=cfg.base_url,
        api_key=api_key,
        timeout=float(cfg.timeout),
        max_retries=2,
    )
    fatal = (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError)

    def chat(messages: list[dict]) -> str:
        kwargs = dict(model=cfg.model, messages=messages, temperature=float(cfg.temperature))
        if cfg.json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            response = client.chat.completions.create(**kwargs)
        except fatal as exc:
            raise FatalTranslationError(f"Translation API rejected the request: {exc}") from exc
        choice = response.choices[0]
        if getattr(choice, "finish_reason", None) == "length":
            raise BatchMismatch("Response was cut off (finish_reason=length)")
        return choice.message.content or ""

    return chat


def split_groups(batches: list, n: int) -> list[list]:
    """Split batches into at most n contiguous groups of nearly equal size."""
    n = max(1, min(n, len(batches)))
    base, extra = divmod(len(batches), n)
    groups, start = [], 0
    for g in range(n):
        end = start + base + (1 if g < extra else 0)
        groups.append(batches[start:end])
        start = end
    return [g for g in groups if g]


class Translator:
    def __init__(self, cfg, chat_fn: ChatFn | None = None, sleep: Callable[[float], None] = time.sleep):
        self.cfg = cfg
        self._chat_fn = chat_fn
        self._sleep = sleep

    @property
    def chat(self) -> ChatFn:
        if self._chat_fn is None:
            self._chat_fn = openai_chat_fn(self.cfg)
        return self._chat_fn

    def _translate_once(self, batch, source_lang, title, context) -> dict[int, str]:
        messages = build_messages(batch, source_lang, title, context, self.cfg.extra_instructions)
        content = self.chat(messages)
        return parse_translations(content, [i for i, _ in batch])

    def _translate_with_retry(self, batch, source_lang, title, context) -> dict[int, str]:
        attempts = max(1, int(self.cfg.max_retries))
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._translate_once(batch, source_lang, title, context)
            except FatalTranslationError:
                raise
            except Exception as exc:  # mismatch, network, rate limit, ...
                last_exc = exc
                log.warning(
                    "Batch of %d (ids %d-%d) attempt %d/%d failed: %s",
                    len(batch), batch[0][0], batch[-1][0], attempt, attempts, exc,
                )
                if attempt < attempts:
                    self._sleep(min(2 ** attempt, 30))
        raise TranslationError(f"Batch failed after {attempts} attempts: {last_exc}") from last_exc

    def _translate_batch(self, batch, source_lang, title, context) -> dict[int, str]:
        try:
            return self._translate_with_retry(batch, source_lang, title, context)
        except FatalTranslationError:
            raise
        except TranslationError:
            if len(batch) == 1:
                raise
            mid = len(batch) // 2
            log.warning("Splitting batch of %d into %d + %d", len(batch), mid, len(batch) - mid)
            left = self._translate_batch(batch[:mid], source_lang, title, context)
            ctx_n = max(0, int(self.cfg.context_lines))
            ctx2 = (context + [(t, left[i]) for i, t in batch[:mid]])[-ctx_n:] if ctx_n else []
            right = self._translate_batch(batch[mid:], source_lang, title, ctx2)
            return {**left, **right}

    def translate_cues(
        self,
        cues: list[Cue],
        source_lang: str | None = None,
        title: str = "",
        progress: ProgressFn | None = None,
    ) -> list[Cue]:
        """Return new cues with translated text and the exact source timing.

        Batches are split into `concurrency` contiguous groups translated in parallel.
        Inside a group batches run in order, so each batch still gets the previous
        translations as context; only the first batch of a group starts without it.
        """
        items = [(n, cue.text.replace("\n", " ").strip()) for n, cue in enumerate(cues, start=1)]
        size = max(1, int(self.cfg.batch_size))
        batches = [items[i : i + size] for i in range(0, len(items), size)]
        groups = split_groups(batches, max(1, int(getattr(self.cfg, "concurrency", 1) or 1)))
        translated: dict[int, str] = {}
        lock = threading.Lock()
        failed = threading.Event()
        done = [0]

        def run_group(group: list[list[tuple[int, str]]]) -> None:
            ctx_n = max(0, int(self.cfg.context_lines))
            history: list[tuple[str, str]] = []
            for batch in group:
                if failed.is_set():
                    return
                context = history[-ctx_n:] if ctx_n else []
                result = self._translate_batch(batch, source_lang, title, context)
                history.extend((src, result[i]) for i, src in batch)
                with lock:
                    translated.update(result)
                    done[0] += len(batch)
                    if progress:
                        progress(done[0], len(items))

        if len(groups) <= 1:
            for group in groups:
                run_group(group)
        else:
            log.info("Translating %d lines in %d batches, %d in parallel", len(items), len(batches), len(groups))
            with ThreadPoolExecutor(max_workers=len(groups), thread_name_prefix="translate") as pool:
                futures = [pool.submit(run_group, g) for g in groups]
                first_error: BaseException | None = None
                for future in as_completed(futures):
                    exc = future.exception()
                    if exc is not None and first_error is None:
                        first_error = exc
                        failed.set()  # other groups stop after their current batch
            if first_error is not None:
                raise first_error
        out: list[Cue] = []
        for n, cue in enumerate(cues, start=1):
            text = translated.get(n, "").strip() or cue.text
            out.append(Cue(start=cue.start, end=cue.end, text=text, index=n))
        return out

    def translate_text(self, text: str, source_lang: str | None = "en") -> str:
        cue = Cue(start=0.0, end=1.0, text=text)
        return self.translate_cues([cue], source_lang=source_lang)[0].text
