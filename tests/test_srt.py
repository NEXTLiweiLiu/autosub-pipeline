import os

import pytest

from autosub import srt
from autosub.srt import Cue, format_srt, format_timestamp, parse_srt, parse_timestamp, read_srt, write_srt


def test_timestamps():
    assert parse_timestamp("01:02:03,456") == pytest.approx(3723.456)
    assert parse_timestamp("00:00:01.5") == pytest.approx(1.5)
    assert format_timestamp(3723.456) == "01:02:03,456"
    assert format_timestamp(-1) == "00:00:00,000"
    assert format_timestamp(59.9996) == "00:01:00,000"


def test_parse_tolerant():
    text = (
        "﻿1\r\n00:00:01,000 --> 00:00:02,500\r\nHello\r\nworld\r\n\r\n"
        "00:00:03.000 --> 00:00:04.000 align:start\nNo index line\n\n\n"
        "3\n00:00:05,000 --> 00:00:06,000\n\n"  # empty body: skipped
        "4\ngarbage --> 00:00:07,000\nbad\n\n"
        "5\n00:00:08,000 --> 00:00:09,000\nLast"
    )
    cues = parse_srt(text)
    assert [c.text for c in cues] == ["Hello\nworld", "No index line", "Last"]
    assert cues[0].start == 1.0 and cues[0].end == 2.5
    assert [c.index for c in cues] == [1, 2, 3]


def test_round_trip(tmp_path):
    cues = [Cue(0.5, 1.25, "a"), Cue(2, 3.5, "둘째 줄\nこんにちは")]
    path = tmp_path / "x.srt"
    write_srt(path, cues)
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for VLC on iPad
    content = raw[3:].decode("utf-8")
    assert content.startswith("1\n00:00:00,500 --> 00:00:01,250\na\n")
    back = read_srt(path)
    assert [(c.start, c.end, c.text) for c in back] == [(0.5, 1.25, "a"), (2.0, 3.5, "둘째 줄\nこんにちは")]


def test_format_renumbers():
    out = format_srt([Cue(0, 1, "x", index=7), Cue(1, 2, "y", index=9)])
    assert out.split("\n")[0] == "1"
    assert "\n2\n" in out


def test_atomic_write_leaves_no_temp_on_error(tmp_path, monkeypatch):
    target = tmp_path / "out.srt"
    target.write_text("old", encoding="utf-8")

    def boom(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(srt.os, "replace", boom)
    with pytest.raises(OSError):
        srt.atomic_write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert os.listdir(tmp_path) == ["out.srt"]


def test_atomic_write_replaces(tmp_path):
    target = tmp_path / "sub" / "out.txt"
    srt.atomic_write_text(target, "one")
    srt.atomic_write_text(target, "two")
    assert target.read_text(encoding="utf-8") == "two"
    assert os.listdir(target.parent) == ["out.txt"]


def test_read_srt_utf16(tmp_path):
    path = tmp_path / "u16.srt"
    path.write_bytes("1\n00:00:01,000 --> 00:00:02,000\n안녕하세요\n".encode("utf-16"))
    assert read_srt(path)[0].text == "안녕하세요"
