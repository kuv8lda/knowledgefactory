"""Тесты core.text: strip_reasoning, extract_json, parse_annotation_response."""
from __future__ import annotations

from knowledge_factory.core.text import (
    extract_json,
    parse_annotation_response,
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


def test_parse_annotation_response_valid_json() -> None:
    raw = '{"tags": ["x"], "new_tags": [], "annotation": "y"}'
    result = parse_annotation_response(raw, fallback_transcript_excerpt="")
    assert result == {"tags": ["x"], "new_tags": [], "annotation": "y"}


def test_parse_annotation_response_fallback_200() -> None:
    excerpt = "A" * 300
    result = parse_annotation_response("{not json", fallback_transcript_excerpt=excerpt)
    assert result["tags"] == []
    assert result["new_tags"] == []
    assert len(result["annotation"]) == 200
    assert result["annotation"] == ("A" * 200)


def test_parse_annotation_response_reasoning_around_json() -> None:
    raw = "<thinking>я подумал давай так</thinking>{\"tags\": [\"x\"], \"new_tags\": [], \"annotation\": \"ok\"}"
    result = parse_annotation_response(raw, fallback_transcript_excerpt="fallback")
    assert result["tags"] == ["x"]
    assert result["annotation"] == "ok"
