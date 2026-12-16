"""Тесты core.text: strip_reasoning, extract_json, clean, truncate, parse_annotation."""

from __future__ import annotations

from knowledge_factory.core.text import (
    clean_transcript,
    extract_json,
    parse_annotation_response,
    smart_truncate,
    strip_reasoning,
)


def test_strip_reasoning_angle_brackets_thinking() -> None:
    out = strip_reasoning("text <thinking>abc</thinking> more")
    assert "abc" not in out
    assert "text" in out and "more" in out


def test_strip_reasoning_angle_brackets_reasoning() -> None:
    out = strip_reasoning("<reasoning>xyz</reasoning>plain")
    assert "xyz" not in out
    assert out.strip() == "plain"


def test_strip_reasoning_square_brackets_thinking() -> None:
    out = strip_reasoning("[thinking]abc[/thinking]plain")
    assert "abc" not in out
    assert out.strip() == "plain"


def test_strip_reasoning_noop() -> None:
    assert strip_reasoning("no reasoning here") == "no reasoning here"


def test_extract_json_with_prefix() -> None:
    assert extract_json('prefix {"a": 1} suffix') == {"a": 1}


def test_extract_json_none() -> None:
    assert extract_json("no json") is None


def test_extract_json_nested() -> None:
    assert extract_json('{"a": 1, "b": [2, 3]}') == {"a": 1, "b": [2, 3]}


_VALID = """{
  "tags": ["productivity"],
  "new_tags": ["reading"],
  "annotation": "A short and concrete annotation here: 3 rules (25 pages/day, fixed morning time, don't finish bad books) plus a mention of Taleb's Antifragile."
}"""


def test_parse_annotation_response_valid_json() -> None:
    result = parse_annotation_response(_VALID)
    assert result is not None
    assert result["tags"] == ["productivity"]
    assert result["new_tags"] == ["reading"]
    assert result["annotation"].startswith("A short and concrete annotation here")


def test_parse_annotation_response_invalid_returns_none() -> None:
    assert parse_annotation_response("{not json") is None


def test_parse_annotation_response_missing_required_returns_none() -> None:
    # Нет tags
    raw = '{"new_tags": [], "annotation": "ann"}'
    assert parse_annotation_response(raw) is None
    # Пустой tags
    raw2 = '{"tags": [], "annotation": "ann"}'
    assert parse_annotation_response(raw2) is None
    # Нет annotation
    raw3 = '{"tags": ["x"], "new_tags": []}'
    assert parse_annotation_response(raw3) is None
    # Пустая annotation
    raw4 = '{"tags": ["x"], "annotation": "  "}'
    assert parse_annotation_response(raw4) is None


def test_parse_annotation_response_reasoning_around_json() -> None:
    raw = "<thinking>я подумал давай так</thinking>" + _VALID
    result = parse_annotation_response(raw)
    assert result is not None
    assert result["tags"] == ["productivity"]
    assert result["annotation"].startswith("A short and concrete annotation here")


def test_clean_transcript_removes_adjacent_duplicates() -> None:
    text = "Привет\nПривет\nКак дела\nПривет"
    cleaned = clean_transcript(text)
    assert cleaned.count("Привет") == 2  # одно первое + одно в конце, не рядом


def test_clean_transcript_removes_ad_sentences() -> None:
    text = "Это контент видео. Этот ролик спонсируемый компанией X. Всем спасибо."
    cleaned = clean_transcript(text)
    assert "спонсируемый компанией X" not in cleaned
    assert "Это контент видео" in cleaned
    assert "Всем спасибо" in cleaned


def test_clean_transcript_empty() -> None:
    assert clean_transcript("") == ""
    assert clean_transcript("   ") == ""


def test_smart_truncate_short_noop() -> None:
    t = "hello world"
    assert smart_truncate(t, max_chars=100) == t


def test_smart_truncate_long_has_middle_marker() -> None:
    t = "A" * 30000
    out = smart_truncate(t, max_chars=15000)
    assert "[... middle omitted ...]" in out
    # head + tail должно быть меньше 15000
    assert len(out) <= 15000 + 100  # + маркер


def test_smart_truncate_head_start_tail_end() -> None:
    head = "H" * 500
    middle_boundary_head = "X" * 200
    middle_core = "M" * 19600
    middle_boundary_tail = "Y" * 200
    tail = "T" * 500
    t = head + middle_boundary_head + middle_core + middle_boundary_tail + tail
    out = smart_truncate(t, max_chars=1000)
    assert out.startswith("HHH")
    assert out.endswith("TTT")
    assert "MMM" not in out
