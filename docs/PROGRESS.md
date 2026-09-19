cat > /home/kirill/knowledgefactory/docs/PROGRESS.md << 'EOF'
# Прогресс проекта

## Этап 1: Структура — ГОТОВО
- git init, .gitignore
- pyproject.toml, README.md, конфиги (settings, sources, manual_urls, topics, prompts)
- scripts (run_daily.sh, backup.sh)
- структура каталогов

## Этап 2: Перенос кода — ГОТОВО
- core/ (config, paths, llm, storage, text)
- ingest/ (youtube, rss)
- pipeline/ (filter, tag, publish)
- utils/ (cookies, logging)
- __main__.py (CLI: run/test/missing/import/filter/status/config)
- проверки 1-14: пройдены (5 — load_transcript в __main__.py)

## Этап 3: Тесты — ГОТОВО
- tests/unit/ пустой
- test_storage.py, test_text.py, test_publish.py

## Этап 4: Перенос данных — ГОТОВО
- bin/ → home.old.YYYY-MM-DD/bin/
- links → home.old.YYYY-MM-DD/links.txt
- subscribed_channels.txt → home.old.YYYY-MM-DD/
- declined_channels.txt → home.old.YYYY-MM-DD/

## Этап 5: Dry-run — ГОТОВО
- uv sync прошёл.
- kf test с сетью: candidates=10, annotated=10.
- kf test без сети: candidates=0, pipeline не упал.
- Mock LLM работает без ключа.

## Что проверено
- paths: parents[3] == /home/kirill/knowledgefactory
- yt-dlp: 2026.8.19
- kf test: read-only (write обёрнуты в if not dry_run)
- publish: merge с существующим
- filter: не вызывается из run
- backup.sh: chmod 600
- docs/plans: удалён
- load_transcript: в __main__.py (строки 144, 244, 246)

## Что осталось проверить
- storage.save_transcript схема (.json с полями)
- llm.py backoff (экспоненциальный) + Retry-After
EOF