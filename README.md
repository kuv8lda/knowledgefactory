# Knowledge Factory — Навигатор по знаниям

**Следующий шаг · [задача агенту #22](https://github.com/kuv8lda/knowledgefactory/issues/22).** [Исправить английский выпуск](docs/handoff/09-AUDIO-PILOT.md) · [Сравнить VPS и проверить бюджет](docs/handoff/10-VPS-CHOICE.md). Сохраняется режим закрытого стенда.

Пайплайн для сбора, аннотации и публикации знаний из YouTube и RSS.

**Personal 1.0 на VPS** — начните с [инструкции для закрытого стенда](docs/handoff/VPS-STAGING.md)
и [финального аудита](docs/handoff/VPS-AUDIT.md). Стенд работает без ключей, сети и публикаций.
Для этого запуска пропустите инструкции для старого режима JSONL.

`kf run` запускает Personal 1.0 через SQLite. Путь включает сбор cues, проверку
механизмов и цитат, формирование выпуска, TTS и доставку с квитанциями.
Условия запуска и решение о готовности описаны в передаче проекта.
[Эксплуатация](docs/handoff/OPERATIONS.md) · [Приёмка](docs/handoff/RELEASE_READINESS.md)

Локальные исследовательские досье и приватная память описаны отдельно.
[Прогресс F01–F03](docs/handoff/FUTURE_PROGRESS.md)

## Режим JSONL через `kf run --legacy`

1. **Ingest.** Скачивает метаданные и транскрипты:
   - с YouTube-каналов из `config/sources.yaml`;
   - отдельные видео из `config/manual_urls.txt`;
   - RSS-фиды (пусто по умолчанию).
2. **Tag + Annotate.** Один вызов LLM (OpenRouter) на видео:
   - выбирает 1–3 тега из `config/topics.yaml`;
   - пишет аннотацию в 2–3 предложения на английском (теги тоже английские).
3. **Publish.** Записывает результат в файл дня `data/digests/YYYY-MM-DD.md` (плоский список) и обновляет `index.md`.

Без эмбеддингов, без кластеризации, без RAG.

## Стек

- Python 3.12
- [uv](https://github.com/astral-sh/uv) (рекомендуется) или `pip + venv`
- OpenRouter — chat-модель (по умолчанию `google/gemini-2.0-flash-001`)
- `yt-dlp` из `uv.lock` (транскрипты и метаданные)
- `pydantic-settings`, `pyyaml`, `rich`

## Установка JSONL (локально)

```bash
cd knowledge_factory

# 1. uv (рекомендуется)
uv sync --extra dev

# ИЛИ: pip + venv
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

Скопируй `config.local/.env.example` в `config.local/.env` и заполни `OPENROUTER_API_KEY` (получить на <https://openrouter.ai/keys>).

```bash
cp config.local/.env.example config.local/.env
$EDITOR config.local/.env
```

## YouTube: Cookies

На VPS и иногда локально YouTube просит войти (ошибка *Sign in to confirm you're not a bot*).
Получаем cookies локально и копируем на VPS:

```bash
# Локально (где есть браузер с залогиненным YouTube).
# Запишет cookies сразу в config.local/cookies.txt (секрет, НЕ в git):
yt-dlp --cookies-from-browser vivaldi \
  --cookies config.local/cookies.txt \
  --skip-download --no-warnings https://www.youtube.com/robots.txt

# Копируем на VPS:
scp config.local/cookies.txt \
  vps:/home/knowledge-factory/projects/knowledge_factory/config.local/cookies.txt
```

Cookies протухают раз в 1–2 недели. При ошибке авторизации — повтори процедуру.

## Использование (CLI)

Все команды — через `kf ...` (если пакет установлен) или `python -m knowledge_factory ...`.

| Команда | Что делает |
|---|---|
| `kf run`             | Personal 1.0 через SQLite |
| `kf run --legacy`    | Прежний путь JSONL с аннотациями |
| `kf test`            | Dry-run: ingest 10 видео, tag, вывод в stdout, БЕЗ записи data/digests/ |
| `kf missing`         | Экспорт data/state/no_subtitles.jsonl → no_subtitles.txt |
| `kf import <file>`   | Импорт JSONL транскриптов `{url, transcript}`     |
| `kf filter`          | Stage2-фильтр источников "полезно ли за 30 дней" (ручной) |
| `kf status`          | Статистика: обработано / в очереди / без субтитров |
| `kf queue-status`    | Состояние SQLite-очереди: статусы, lease, повторы и ошибки |
| `kf config`          | Вывод текущей конфигурации                        |
| `kf --help`          | Справка                                           |

## Формат выхода (контракт)

Один файл на день — `data/digests/YYYY-MM-DD.md`. Сортировка записей — по дате публикации видео (новые сверху).

```md
# Дайджест знаний · 2026-09-19

- `https://youtube.com/watch?v=xxx`
  **Название видео**
  Канал · 15 мин · 2026-09-17
  Short annotation in 2-3 sentences.
  Теги: `biology`, `discipline_routine`
```

`data/digests/index.md` — сводка всех дайджестов:

```md
# Индекс дайджестов
- [2026-09-19](2026-09-19.md) — 47 видео
- [2026-09-18](2026-09-18.md) — 32 видео
```

## Установка на VPS

Следуйте [пошаговой инструкции стенда Personal](docs/handoff/VPS-STAGING.md).
Не переносите файлы конфигурации старой установки или рабочую очередь. В стенде
не используется ни cron, ни `knowledge-factory.timer`.

## Структура проекта

```
src/knowledge_factory/   код
config/                  конфиги и промпты (в git)
config.local/            секреты и env (не в git)
data/                    транскрипты, дайджесты, состояние (не в git)
logs/app/                логи с ротацией (не в git)
scripts/                 run_daily.sh, backup.sh
tests/                   unit-тесты
docs/                    legacy_summaries, планы, архитектура
```

## Бэкап

`kf backup` и `scripts/backup.sh` создают проверяемый сжатый снимок SQLite-очереди.
Исследования, PDI, ключи и аудио остаются вне снимка. См. [проверку
восстановления очереди и отдельной копии F01](docs/handoff/VPS-STAGING.md).

## Разработка

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
uv run pytest tests/unit -q
```

Линтер: ruff, line-length 100. Типы — mypy (strict).

### Telegram

Укажите `TELEGRAM_BOT_TOKEN` и `TELEGRAM_CHANNEL_ID` в `config.local/.env`.
Бот должен иметь право публиковать сообщения в канале. Не добавляйте реальные
токены в git. `scripts/alert.sh` использует те же переменные для аварийных оповещений.

### Whisper fallback

Для локальной транскрипции установите `uv sync --extra whisper` и системный
`ffmpeg`, затем включите `transcription.fallback_to_whisper` в `config/settings.yaml`.
Используется CPU-модель tiny int8; при первом запуске она скачивается, а на VPS с
1 ГБ RAM обработка может работать медленно или не поместиться в память.

### systemd и внешние проверки

Парные unit-файлы Personal описаны в [операционной инструкции](docs/handoff/OPERATIONS.md).
Старые `knowledge-factory.service`, `knowledge-factory.timer` и `scripts/verify_vps.sh`
относятся к предыдущему режиму. Скрипт обращается к поставщикам и отправляет
сообщение в Telegram. Для проверки Personal используйте `scripts/check_offline.sh`.

## Проверки Personal 1.0 в Docker

Начинай из чистого checkout проверяемого коммита. Образ использует Python 3.13,
зафиксированные базовые образы и `uv.lock` для приложения, тестовых
инструментов и сборочного backend. Сборка загружает зависимости, затем
устанавливает wheel офлайн. Контекст ограничен Dockerfile.dockerignore.

```bash
KF_TEST_IMAGE="kf-personal-1:$(git rev-parse --short HEAD)"
docker build -f docker/test/Dockerfile -t "$KF_TEST_IMAGE" .
docker image inspect "$KF_TEST_IMAGE" --format '{{.Id}}'
```

При TLS-прокси передай доверенный системный bundle только в BuildKit:
`docker build --secret id=proxy_ca,src=/etc/ssl/certs/ca-certificates.crt -f docker/test/Dockerfile -t "$KF_TEST_IMAGE" .`

```bash
run_kf_check() {
  docker run --rm --pull=never --memory=2g --cpus=1 --memory-swap=6g --network=none \
    "$KF_TEST_IMAGE" "$@"
}
run_kf_check sh -c 'cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.swap.max; cat /proc/swaps; ls /sys/class/net'
run_kf_check python -m pytest -q
run_kf_check ruff check src tests
run_kf_check ruff format --check src tests
run_kf_check mypy src
```

Для ограниченной приёмки проверь `cpu.max=100000 100000`, `memory.max=2147483648`,
`memory.swap.max=4294967296`, доступность swap и только loopback. Не передавай
в контейнер рабочую БД, каталоги пользователя и ключи. Для диагностики очереди
используй `kf queue-status --database путь` или добавь `--json`. Код `2` означает,
что файл отсутствует либо база не читается или несовместима.

`kf run --fetch-only` собирает до `processing.scan_window` записей с каждого
канала (по умолчанию 30). Переопредели окно параметром `--scan-window N` или
запусти полную инвентаризацию через `--full-inventory`. Повторный запуск берёт
ожидающие SQLite-задания. Подтверждённое отсутствие субтитров видно в `queue-status`.

`kf doctor` показывает доступность локальной конфигурации и фактические
параметры cgroup. `kf run` запускает SQLite. `kf run --service` повторяет
конечные проходы. `kf run --legacy` оставляет явный путь отката к JSONL.
Службы, резервирование и восстановление описаны в `docs/handoff/OPERATIONS.md`.
