import json

import pytest

from autosub.srt import Cue
from autosub.translator import (
    BatchMismatch,
    FatalTranslationError,
    TranslationError,
    Translator,
    build_messages,
    openai_chat_fn,
    parse_translations,
)


def request_lines(messages):
    user = messages[-1]["content"]
    payload = user[user.index('{"lines"'):]
    return json.loads(payload)["lines"]


def reply(lines, transform=lambda t: "ZH:" + t):
    return json.dumps({"translations": [{"id": l["id"], "text": transform(l["text"])} for l in lines]})


class FakeChat:
    def __init__(self, behaviour=None):
        self.calls = []
        self.behaviour = behaviour or (lambda lines, n: reply(lines))

    def __call__(self, messages):
        self.calls.append(messages)
        return self.behaviour(request_lines(messages), len(self.calls))


def cues(n):
    return [Cue(start=i * 2.0, end=i * 2.0 + 1.5, text=f"line {i}") for i in range(1, n + 1)]


def test_translate_keeps_timing_and_order(make_cfg):
    cfg = make_cfg()
    chat = FakeChat()
    src = cues(7)
    out = Translator(cfg.translator, chat_fn=chat, sleep=lambda s: None).translate_cues(src, "en", "My Title")
    assert len(chat.calls) == 3  # batch_size=3
    assert [c.text for c in out] == [f"ZH:line {i}" for i in range(1, 8)]
    assert [(c.start, c.end) for c in out] == [(c.start, c.end) for c in src]
    assert [c.index for c in out] == list(range(1, 8))
    # Later batches carry context and the title
    second_user = chat.calls[1][-1]["content"]
    assert "My Title" in second_user
    assert "line 3 => ZH:line 3" in second_user
    assert "English" in chat.calls[0][0]["content"]


def test_retry_on_wrong_count(make_cfg):
    cfg = make_cfg()
    sleeps = []

    def behaviour(lines, n):
        if n == 1:
            return reply(lines[:-1])  # one translation missing
        return reply(lines)

    chat = FakeChat(behaviour)
    out = Translator(cfg.translator, chat_fn=chat, sleep=sleeps.append).translate_cues(cues(3), "ja")
    assert [c.text for c in out] == ["ZH:line 1", "ZH:line 2", "ZH:line 3"]
    assert len(chat.calls) == 2
    assert sleeps == [2]


def test_split_batch_when_it_keeps_failing(make_cfg):
    cfg = make_cfg(translator={"batch_size": 4, "max_retries": 2})

    def behaviour(lines, n):
        if len(lines) > 1:
            return reply(lines[1:])  # always drops a line for multi-line batches
        return reply(lines)

    chat = FakeChat(behaviour)
    out = Translator(cfg.translator, chat_fn=chat, sleep=lambda s: None).translate_cues(cues(4), "ko")
    assert [c.text for c in out] == [f"ZH:line {i}" for i in range(1, 5)]
    sizes = [len(request_lines(m)) for m in chat.calls]
    # 4 (x2 attempts) -> 2 (x2) -> 1, 1 -> 2 (x2) -> 1, 1
    assert sizes == [4, 4, 2, 2, 1, 1, 2, 2, 1, 1]


def test_single_cue_failure_raises(make_cfg):
    cfg = make_cfg()
    chat = FakeChat(lambda lines, n: "not json at all")
    with pytest.raises(TranslationError):
        Translator(cfg.translator, chat_fn=chat, sleep=lambda s: None).translate_cues(cues(1))
    assert len(chat.calls) == 2


def test_fatal_error_is_not_retried(make_cfg):
    cfg = make_cfg()
    calls = []

    def chat(messages):
        calls.append(1)
        raise FatalTranslationError("bad key")

    with pytest.raises(FatalTranslationError):
        Translator(cfg.translator, chat_fn=chat, sleep=lambda s: None).translate_cues(cues(5))
    assert len(calls) == 1


def test_network_error_retried(make_cfg):
    cfg = make_cfg()
    state = {"n": 0}

    def chat(messages):
        state["n"] += 1
        if state["n"] == 1:
            raise ConnectionError("reset")
        return reply(request_lines(messages))

    out = Translator(cfg.translator, chat_fn=chat, sleep=lambda s: None).translate_cues(cues(2))
    assert [c.text for c in out] == ["ZH:line 1", "ZH:line 2"]


def test_empty_translation_falls_back_to_source(make_cfg):
    cfg = make_cfg()
    chat = FakeChat(lambda lines, n: reply(lines, transform=lambda t: ""))
    out = Translator(cfg.translator, chat_fn=chat, sleep=lambda s: None).translate_cues(cues(1))
    assert out[0].text == "line 1"


def test_parse_variants():
    assert parse_translations('```json\n{"translations":[{"id":"1","text":" a "}]}\n```', [1]) == {1: "a"}
    assert parse_translations('{"1": "a", "2": "b"}', [1, 2]) == {1: "a", 2: "b"}
    assert parse_translations('Sure! [{"id": 2, "text": "b"}] done', [2]) == {2: "b"}
    with pytest.raises(BatchMismatch):
        parse_translations('{"translations":[{"id":1,"text":"a"},{"id":1,"text":"b"}]}', [1])
    with pytest.raises(BatchMismatch):
        parse_translations('{"translations":[{"id":1,"text":"a"},{"id":3,"text":"c"}]}', [1, 2])
    with pytest.raises(BatchMismatch):
        parse_translations('{"translations":[{"id":1}]}', [1])
    with pytest.raises(BatchMismatch):
        parse_translations('{"foo": "bar"}', [1])


def test_build_messages_contents():
    msgs = build_messages([(1, "Hi")], "ko", "Show", [("a", "b")], "variety show, casual")
    assert "Korean" in msgs[0]["content"]
    assert "variety show, casual" in msgs[0]["content"]
    assert "JSON" in msgs[0]["content"]
    assert "Show" in msgs[1]["content"] and "a => b" in msgs[1]["content"]
    assert '{"lines": [{"id": 1, "text": "Hi"}]}' in msgs[1]["content"]


def test_missing_api_key(make_cfg, monkeypatch):
    cfg = make_cfg()
    monkeypatch.delenv("TEST_API_KEY")
    with pytest.raises(FatalTranslationError):
        openai_chat_fn(cfg.translator)


def test_translate_text(make_cfg):
    cfg = make_cfg()
    chat = FakeChat()
    assert Translator(cfg.translator, chat_fn=chat).translate_text("Hello") == "ZH:Hello"


def test_split_groups():
    from autosub.translator import split_groups

    assert split_groups(list(range(10)), 4) == [[0, 1, 2], [3, 4, 5], [6, 7], [8, 9]]
    assert split_groups([1, 2], 8) == [[1], [2]]
    assert split_groups([], 4) == []
    assert split_groups([1, 2, 3], 1) == [[1, 2, 3]]


def test_concurrent_translation_keeps_order_and_timing(make_cfg):
    cfg = make_cfg(translator={"batch_size": 2, "concurrency": 2})
    chat = FakeChat()
    progress = []
    src = cues(8)  # 4 batches -> 2 groups of 2 batches
    out = Translator(cfg.translator, chat_fn=chat, sleep=lambda s: None).translate_cues(
        src, "en", progress=lambda d, t: progress.append((d, t))
    )
    assert [c.text for c in out] == [f"ZH:line {i}" for i in range(1, 9)]
    assert [(c.start, c.end) for c in out] == [(c.start, c.end) for c in src]
    assert len(chat.calls) == 4
    assert sorted(progress)[-1] == (8, 8)
    # Inside a group the second batch gets context; the first batch of each group does not.
    by_first_id = {request_lines(m)[0]["id"]: m[-1]["content"] for m in chat.calls}
    assert "=>" not in by_first_id[1] and "=>" not in by_first_id[5]
    assert "line 2 => ZH:line 2" in by_first_id[3]
    assert "line 6 => ZH:line 6" in by_first_id[7]


def test_concurrent_failure_propagates(make_cfg):
    cfg = make_cfg(translator={"batch_size": 1, "concurrency": 3, "max_retries": 1})

    def behaviour(lines, n):
        if lines[0]["id"] == 2:
            raise FatalTranslationError("bad key")
        return reply(lines)

    with pytest.raises(FatalTranslationError):
        Translator(cfg.translator, chat_fn=FakeChat(behaviour), sleep=lambda s: None).translate_cues(cues(6))
