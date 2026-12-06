import pytest

from autosub.segmenter import SegmentOptions, Word, ends_sentence, is_cjk_text, segment_words


def seq(tokens, start=0.0, dur=0.3, gap=0.05):
    """Build words back to back. A token may be (text, extra_gap_before)."""
    words, t = [], start
    for tok in tokens:
        text, extra = (tok if isinstance(tok, tuple) else (tok, 0.0))
        t += extra
        words.append(Word(t, t + dur, text))
        t += dur + gap
    return words


def test_two_english_sentences():
    words = seq([" Hello", " there.", " How", " are", " you?"], dur=0.5)
    cues = segment_words(words)
    assert [c.text for c in cues] == ["Hello there.", "How are you?"]
    assert cues[0].start == pytest.approx(words[0].start)
    assert cues[0].end == pytest.approx(words[1].end)
    assert cues[1].start == pytest.approx(words[2].start)
    assert cues[1].end == pytest.approx(words[4].end)
    assert [c.index for c in cues] == [1, 2]


def test_abbreviation_and_initials_do_not_split():
    cues = segment_words(seq([" Mr.", " Smith", " met", " J.", " Doe", " today."]))
    assert [c.text for c in cues] == ["Mr. Smith met J. Doe today."]
    assert not ends_sentence("e.g.")
    assert ends_sentence("done.”")


def test_closing_quote_token_stays_with_sentence():
    cues = segment_words(seq([" He", " said", " \"stop.", "\"", " Then", " left."]))
    assert [c.text for c in cues] == ["He said \"stop.\"", "Then left."]


def test_long_sentence_splits_at_comma():
    opts = SegmentOptions(max_chars_spaced=40, max_duration=100)
    tokens = [" This", " is", " a", " fairly", " long", " clause,", " and", " this", " is", " the", " rest", " of", " it."]
    cues = segment_words(seq(tokens), opts)
    assert [c.text for c in cues] == ["This is a fairly long clause,", "and this is the rest of it."]
    assert all(len(c.text) <= 40 for c in cues)


def test_long_duration_splits_at_pause():
    opts = SegmentOptions(max_duration=3.0, pause_split=0.8)
    tokens = [" one", " two", " three", " four", (" five", 1.2), " six", " seven", " eight."]
    cues = segment_words(seq(tokens, dur=0.4), opts)
    assert [c.text for c in cues] == ["one two three four", "five six seven eight."]
    for c in cues:
        assert c.end - c.start <= 3.0


def test_recursive_split_respects_limits():
    opts = SegmentOptions(max_duration=2.0, max_chars_spaced=1000)
    cues = segment_words(seq([f" w{i}" for i in range(20)] + [" end."], dur=0.3, gap=0.0), opts)
    assert len(cues) >= 4
    assert all(c.end - c.start <= 2.0 + 1e-9 for c in cues)
    assert " ".join(c.text for c in cues) == " ".join([f"w{i}" for i in range(20)] + ["end."])


def test_hard_gap_splits_mid_sentence():
    cues = segment_words(seq([" I", " was", (" thinking", 3.0), " about", " it."]))
    assert [c.text for c in cues] == ["I was", "thinking about it."]


def test_japanese_no_spaces_and_cjk_limit():
    assert is_cjk_text("わたしはがくせいです")
    assert not is_cjk_text("hello world")
    words = seq(["わたし", "は", "がくせい", "です", "\u3002", "あなた", "は", "\uff1f"])
    cues = segment_words(words)
    assert [c.text for c in cues] == ["わたしはがくせいです\u3002", "あなたは\uff1f"]

    opts = SegmentOptions(max_chars_cjk=14, max_duration=100)
    long_words = seq(["きょうは", "とても", "いいてんき", "\u3001", "だから", "さんぽに", "いきます", "\u3002"])
    cues = segment_words(long_words, opts)
    assert [c.text for c in cues] == ["きょうはとてもいいてんき\u3001", "だからさんぽにいきます\u3002"]


def test_korean_uses_spaced_limit():
    assert not is_cjk_text("안녕하세요 반갑습니다")
    cues = segment_words(seq([" 안녕하세요.", " 만나서", " 반갑습니다."]))
    assert [c.text for c in cues] == ["안녕하세요.", "만나서 반갑습니다."]


def test_min_display_extends_without_overlap():
    words = [Word(0.0, 0.2, " Hi."), Word(0.5, 0.7, " Yes."), Word(5.0, 5.1, " Bye.")]
    cues = segment_words(words, SegmentOptions(min_display=0.8))
    assert cues[0].end == pytest.approx(0.5)  # capped by the next cue
    assert cues[1].end == pytest.approx(1.3)  # extended to 0.8 s
    assert cues[2].end == pytest.approx(5.8)  # last cue extended freely


def test_skips_empty_words_and_bad_times():
    words = [Word(0, 0.5, " A"), Word(0.6, 0.6, "  "), Word(1.0, 0.9, " b."), Word(-1, 0.2, "")]
    cues = segment_words(words)
    assert [c.text for c in cues] == ["A b."]
    assert cues[0].end >= cues[0].start


def test_empty_input():
    assert segment_words([]) == []
