"""Тесты pipeline.publish: build_digest, merge, rebuild_index."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from knowledge_factory.pipeline.publish import (
    DigestEntry,
    merge_and_write_digest,
    rebuild_index,
)


def _make_entry(
    url: str, iso: str, tags: list[str] | None = None, annotation: str = "ann"
) -> DigestEntry:
    return DigestEntry(
        url=url,
        channel_name="Ch",
        duration_min=10,
        published_at=date.fromisoformat(iso),
        annotation=annotation,
        tags=tags or [],
        published_date_iso=iso,
    )


def test_build_digest_sorted_desc(tmp_path: Path) -> None:
    v1 = _make_entry("https://a/v1", "2026-09-17")
    v2 = _make_entry("https://a/v2", "2026-09-19")
    v3 = _make_entry("https://a/v3", "2026-09-18")
    entries = [v1, v2, v3]

    digests_dir = tmp_path
    day = date(2026, 9, 19)
    path = merge_and_write_digest(entries, day=day, digests_dir=digests_dir)
    try:
        text = path.read_text(encoding="utf-8")
        order = [m.start() for m in re.finditer(r"- `https://a/v[123]`", text)]
        idx1 = text.find("- `https://a/v1`")
        idx2 = text.find("- `https://a/v2`")
        idx3 = text.find("- `https://a/v3`")
        assert idx2 < idx3 < idx1, f"Нарушен порядок: v2@{idx2} v3@{idx3} v1@{idx1}"
        _ = order
    finally:
        path.unlink(missing_ok=True)


def test_build_digest_header(tmp_path: Path) -> None:
    v1 = _make_entry("https://a/v1", "2026-09-19")
    day = date(2026, 9, 19)
    tmp = tmp_path
    path = merge_and_write_digest([v1], day=day, digests_dir=tmp)
    try:
        text = path.read_text(encoding="utf-8")
        assert text.startswith("# Дайджест знаний · 2026-09-19\n")
    finally:
        path.unlink(missing_ok=True)


def test_build_digest_url_lines(tmp_path: Path) -> None:
    urls = ["https://a/1", "https://a/2", "https://a/3"]
    entries = [_make_entry(u, "2026-09-19") for u in urls]
    tmp = tmp_path
    day = date(2026, 9, 19)
    path = merge_and_write_digest(entries, day=day, digests_dir=tmp)
    try:
        text = path.read_text(encoding="utf-8")
        for u in urls:
            assert f"- `{u}`" in text, f"Нет строки с {u}"
    finally:
        path.unlink(missing_ok=True)


def test_build_digest_tags_line(tmp_path: Path) -> None:
    e = _make_entry("https://a/1", "2026-09-19", tags=["tag1", "tag2"])
    tmp = tmp_path
    day = date(2026, 9, 19)
    path = merge_and_write_digest([e], day=day, digests_dir=tmp)
    try:
        text = path.read_text(encoding="utf-8")
        assert "Теги: `tag1`, `tag2`" in text
    finally:
        path.unlink(missing_ok=True)


def test_write_digest_empty_creates(tmp_path: Path) -> None:
    digests_dir = tmp_path / "digests"
    digests_dir.mkdir()
    day = date(2026, 9, 19)
    path = merge_and_write_digest([], day=day, digests_dir=digests_dir)
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    assert "# Дайджест знаний" in text


def test_write_digest_merges_existing(tmp_path: Path) -> None:
    digests_dir = tmp_path / "digests"
    digests_dir.mkdir()
    day = date(2026, 9, 19)

    old = _make_entry("https://a/old", "2026-09-19", annotation="old-ann")
    merge_and_write_digest([old], day=day, digests_dir=digests_dir)

    new = _make_entry("https://a/new", "2026-09-19", annotation="new-ann")
    merge_and_write_digest([new], day=day, digests_dir=digests_dir)

    final = (digests_dir / f"{day.isoformat()}.md").read_text(encoding="utf-8")
    assert "- `https://a/old`" in final, "Старая запись потеряна при мердже"
    assert "- `https://a/new`" in final, "Новая запись не добавлена"
    assert "old-ann" in final
    assert "new-ann" in final


def test_write_digest_idempotent(tmp_path: Path) -> None:
    digests_dir = tmp_path / "digests"
    digests_dir.mkdir()
    day = date(2026, 9, 19)
    e = _make_entry("https://a/only", "2026-09-19", annotation="ann")

    merge_and_write_digest([e], day=day, digests_dir=digests_dir)
    p1 = (digests_dir / f"{day.isoformat()}.md").read_text(encoding="utf-8")

    merge_and_write_digest([e], day=day, digests_dir=digests_dir)
    p2 = (digests_dir / f"{day.isoformat()}.md").read_text(encoding="utf-8")

    assert p1 == p2, "Файл изменился при повторном вызове с теми же данными"


def test_rebuild_index_counts(tmp_path: Path) -> None:
    digests_dir = tmp_path / "digests"
    digests_dir.mkdir()
    (digests_dir / "2026-09-18.md").write_text(
        "# Дайджест знаний · 2026-09-18\n\n"
        "- `https://a/1`\n  meta\n  ann\n\n"
        "- `https://a/2`\n  meta\n  ann\n",
        encoding="utf-8",
    )
    (digests_dir / "2026-09-19.md").write_text(
        "# Дайджест знаний · 2026-09-19\n\n- `https://b/1`\n  meta\n  ann\n",
        encoding="utf-8",
    )

    index_path = rebuild_index(digests_dir=digests_dir)
    text = index_path.read_text(encoding="utf-8")

    assert "# Индекс дайджестов" in text
    assert "[2026-09-18](2026-09-18.md) — 2 видео" in text
    assert "[2026-09-19](2026-09-19.md) — 1 видео" in text
