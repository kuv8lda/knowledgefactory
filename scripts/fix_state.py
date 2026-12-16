#!/usr/bin/env python3
"""Одноразовая чистка данных после перехода на английские теги.

Что делает:
1. Переименовывает старые русские теги в data/digests/*.md на английские
   (и обрезает склеенные теги вида "биология: здоровье, ...").
2. Убирает из data/state/no_subtitles.jsonl видео, которые уже обработаны
   (они попали туда из-за временных сбоев YouTube).

По умолчанию — dry-run: только показывает, что изменится.
С флагом --apply сначала копирует каждый изменяемый файл в data/backups_fix/,
и только потом перезаписывает. Ничего не удаляется.

Запуск из корня проекта:
    python3 scripts/fix_state.py            # посмотреть
    python3 scripts/fix_state.py --apply    # применить
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import datetime
from pathlib import Path

TAG_MAP = {
    "биология": "biology",
    "когнитивные_механизмы": "cognitive_mechanisms",
    "дисциплина_рутина": "discipline_routine",
    "финансы": "finance",
    "физическое_окружение": "physical_environment",
    "философия_мировоззрение": "philosophy_worldview",
    "отношения": "relationships",
    "социальное": "social",
}

ROOT = Path(__file__).resolve().parent.parent
DIGESTS = ROOT / "data" / "digests"
STATE = ROOT / "data" / "state"
BACKUP = ROOT / "data" / "backups_fix" / datetime.now().strftime("%Y%m%d-%H%M%S")

TAG_RE = re.compile(r"`([^`]+)`")


def fix_tag(raw: str) -> str:
    name = raw.split(":", 1)[0].strip()
    return TAG_MAP.get(name, name)


def fix_tags_line(line: str) -> str:
    if not line.lstrip().startswith("Теги:"):
        return line
    indent = line[: len(line) - len(line.lstrip())]
    tags: list[str] = []
    for raw in TAG_RE.findall(line):
        t = fix_tag(raw)
        if t and t not in tags:
            tags.append(t)
    return indent + "Теги: " + ", ".join(f"`{t}`" for t in tags)


def backup(path: Path) -> None:
    BACKUP.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, BACKUP / path.name)


def fix_digests(apply: bool) -> None:
    changed = 0
    for md in sorted(DIGESTS.glob("2*.md")):
        text = md.read_text(encoding="utf-8")
        new = "\n".join(fix_tags_line(ln) for ln in text.split("\n"))
        if new != text:
            changed += 1
            print(f"[digest] {md.name}: теги будут обновлены")
            if apply:
                backup(md)
                md.write_text(new, encoding="utf-8")
    print(f"[digest] файлов с изменениями: {changed}")


def fix_no_subtitles(apply: bool) -> None:
    ns = STATE / "no_subtitles.jsonl"
    pu = STATE / "processed_urls.jsonl"
    if not ns.exists() or not pu.exists():
        print("[no_subtitles] файлов нет, пропускаю")
        return
    processed = {
        json.loads(ln)["url"] for ln in pu.read_text(encoding="utf-8").splitlines() if ln.strip()
    }
    rows = [json.loads(ln) for ln in ns.read_text(encoding="utf-8").splitlines() if ln.strip()]
    kept = [r for r in rows if r.get("url") not in processed]
    print(f"[no_subtitles] было {len(rows)}, останется {len(kept)}")
    if apply and len(kept) != len(rows):
        backup(ns)
        ns.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept), encoding="utf-8"
        )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="применить изменения (с бэкапом)")
    args = ap.parse_args()
    fix_digests(args.apply)
    fix_no_subtitles(args.apply)
    if args.apply:
        print(f"Готово. Бэкапы: {BACKUP}")
    else:
        print("Это dry-run. Для применения добавьте --apply")


if __name__ == "__main__":
    main()
