import yaml
import subprocess
import sys
import time
from pathlib import Path

SOURCES_FILE = Path("config/sources.yaml")
COOKIES_FILE = Path("config.local/cookies.txt")

def get_channel_id(url: str) -> str | None:
    """Разрешает @handle в постоянный UC... ID через первое видео канала."""
    if "/channel/UC" in url:
        return url

    cmd = [
        "yt-dlp",
        "--skip-download",
        "--playlist-items", "1",
        "--print", "%(channel_id)s",
        "--no-warnings",
        "--quiet",
    ]
    if COOKIES_FILE.exists():
        cmd += ["--cookies", str(COOKIES_FILE)]
    cmd.append(url)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            channel_id = result.stdout.strip()
            if channel_id.startswith("UC") and len(channel_id) == 24:
                return f"https://www.youtube.com/channel/{channel_id}"
    except subprocess.TimeoutExpired:
        print(f"  ⏱️ Таймаут: {url}")
    except Exception as e:
        print(f"  ❌ Ошибка: {e}")

    return None

def main():
    if not SOURCES_FILE.exists():
        print(f"Файл {SOURCES_FILE} не найден.")
        sys.exit(1)

    with open(SOURCES_FILE, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    channels = config.get("youtube_channels", [])
    if not channels:
        print("Список youtube_channels пуст.")
        return

    fixed = []
    failed = []

    print(f"Обработка {len(channels)} каналов...\n")

    for i, url in enumerate(channels, 1):
        print(f"[{i}/{len(channels)}] {url}")
        resolved = get_channel_id(url)

        if resolved:
            fixed.append(resolved)
            print(f"  ✅ {resolved}")
        else:
            failed.append(url)
            print(f"  ❌ Не удалось разрешить")
        time.sleep(0.5)  # пауза, чтобы не получить rate-limit

    # Записываем только успешные, чтобы не сломать пайплайн
    config["youtube_channels"] = fixed
    with open(SOURCES_FILE, "w", encoding="utf-8") as f:
        yaml.dump(config, f, allow_unicode=True, sort_keys=False, default_flow_style=False)

    print(f"\n{'='*50}")
    print(f"Готово: {len(fixed)} разрешено, {len(failed)} пропущено.")
    if failed:
        print("\nНе удалось разрешить (проверьте вручную):")
        for u in failed:
            print(f"  - {u}")

if __name__ == "__main__":
    main()
