# Knowledge Factory — Навигатор по знаниям

Пайплайн для сбора, аннотации и публикации знаний из YouTube и RSS.

## Что делает

1. **Ingest.** Скачивает метаданные и транскрипты:
   - с YouTube-каналов из `config/sources.yaml`;
   - отдельные видео из `config/manual_urls.txt`;
   - RSS-фиды (пусто по умолчанию).
2. **Tag + Annotate.** Один вызов LLM (OpenRouter) на видео:
   - выбирает 1–3 тега из `config/topics.yaml`;
   - пишет аннотацию в 2–3 предложения на русском.
3. **Publish.** Записывает результат в файл дня `data/digests/YYYY-MM-DD.md` (плоский список) и обновляет `index.md`.

Без эмбеддингов, без кластеризации, без RAG.

## Стек

- Python 3.12
- [uv](https://github.com/astral-sh/uv) (рекомендуется) или `pip + venv`
- OpenRouter — chat-модель (по умолчанию `google/gemini-2.0-flash-001`)
- `youtube-transcript-api` + `yt-dlp==2026.08.19` (транскрипты и метаданные)
- `pydantic-settings`, `pyyaml`, `rich`

## Установка (локально)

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
| `kf run`             | Основной пайплайн: ingest → tag → publish        |
| `kf test`            | Dry-run: ingest 10 видео, tag, вывод в stdout, БЕЗ записи data/digests/ |
| `kf missing`         | Экспорт data/state/no_subtitles.jsonl → no_subtitles.txt |
| `kf import <file>`   | Импорт JSONL транскриптов `{url, transcript}`     |
| `kf filter`          | Stage2-фильтр источников "полезно ли за 30 дней" (ручной) |
| `kf status`          | Статистика: обработано / в очереди / без субтитров |
| `kf config`          | Вывод текущей конфигурации                        |
| `kf --help`          | Справка                                           |

## Формат выхода (контракт)

Один файл на день — `data/digests/YYYY-MM-DD.md`. Сортировка записей — по дате публикации видео (новые сверху).

```md
# Дайджест знаний · 2026-09-19

- `https://youtube.com/watch?v=xxx`
  Канал · 15 мин · 2026-09-17
  Краткая аннотация в 2-3 предложения.
  Теги: `биология`, `тренировки`, `здоровье`
```

`data/digests/index.md` — сводка всех дайджестов:

```md
# Индекс дайджестов
- [2026-09-19](2026-09-19.md) — 47 видео
- [2026-09-18](2026-09-18.md) — 32 видео
```

## Установка на VPS

Характеристики целевой машины: 1 vCPU, 1 GB RAM, 20 GB SSD, Франкфурт.
Каталог проекта на VPS: `/home/knowledge-factory/projects/knowledge_factory/`.

Требования **к хосту**:

```bash
# 1. Базовые пакеты
sudo apt update && sudo apt install -y python3.12 python3.12-venv unzip rsync

# 2. Swap 2 GB
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile \
  && sudo mkswap /swapfile && sudo swapon /swapfile \
  && echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# 3. Deno (обёртка yt-dlp на VPS)
curl -fsSL https://deno.land/install.sh | sh
echo 'export DENO_INSTALL="$HOME/.deno"' >> ~/.bashrc
echo 'export PATH="$DENO_INSTALL/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc
deno --version
```

На VPS `yt-dlp` работает через deno. Убедись, что `yt-dlp` в PATH указывает на deno-обёртку.
Ограничения VPS: параллелизм не больше 2–4 потоков (см. `processing.max_workers` в settings.yaml), батчи ≤ 500.

### Вариант А — перенос через GitHub

```bash
# Локально
git remote add origin git@github.com:<you>/knowledge_factory.git
git push -u origin main

# VPS
cd /home/knowledge-factory/projects
git clone git@github.com:<you>/knowledge_factory.git
cd knowledge_factory
uv sync --no-dev
cp config.local/.env.example config.local/.env
$EDITOR config.local/.env
# Скопируй cookies.txt локально → VPS
```

### Вариант Б — перенос через rsync (без GitHub)

```bash
# Локально
rsync -avz \
  --exclude '.venv' --exclude '.git' \
  --exclude 'data' --exclude 'logs' --exclude 'config.local' \
  --exclude '__pycache__' \
  ./ \
  vps:/home/knowledge-factory/projects/knowledge_factory/

# Отдельно — секреты и env
scp config.local/.env vps:/home/knowledge-factory/projects/knowledge_factory/config.local/
scp config.local/cookies.txt vps:/home/knowledge-factory/projects/knowledge_factory/config.local/

# VPS
cd /home/knowledge-factory/projects/knowledge_factory
uv sync --no-dev
```

Первый пробный запуск:

```bash
uv run kf test
```

Крон для ежедневного прогона (в 06:30 UTC):

```
30 6 * * * cd /home/knowledge-factory/projects/knowledge_factory && ./scripts/run_daily.sh >> logs/app/cron.log 2>&1
```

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

Минимальный бэкап: `data/digests/ + data/state/ + config.local/`.

```bash
./scripts/backup.sh
# Создаёт ./backups/knowledge_factory-YYYYMMDD-HHMMSS.tar.gz
# BACKUP_ROOT=./backups по умолчанию.
```

`backups/` добавлен в `.gitignore`.

## Разработка

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
uv run pytest tests/unit -q
```

Линтер: ruff, line-length 100. Типы — mypy (strict).
