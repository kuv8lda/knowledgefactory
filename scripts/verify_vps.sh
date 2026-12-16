#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
root=$PWD
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
failed=0
check() { if "$@"; then echo "[OK] $label"; else echo "[FAIL] $label"; failed=1; fi; }
label='таймер зарегистрирован'; check bash -c 'systemctl list-timers --all | grep -q knowledge-factory'
label='таймер включён'; check systemctl is-enabled --quiet knowledge-factory.timer
available=$(df -Pk / | awk 'NR==2 {print $4}')
if (( available >= 5 * 1024 * 1024 )); then echo '[OK] свободно не менее 5 GiB'; else echo '[FAIL] свободно менее 5 GiB'; failed=1; fi
df -h /
# dotenv is read by the application; parse it without executing shell code.
if [[ -f config.local/.env ]]; then
  while IFS= read -r line; do
    case "$line" in
      OPENROUTER_API_KEY=*|TELEGRAM_BOT_TOKEN=*) key=${line%%=*}; value=${line#*=}; value=${value%\"}; value=${value#\"}; if [[ -z ${!key:-} ]]; then export "$key=$value"; fi ;;
    esac
  done < config.local/.env
fi
label='OpenRouter API'; check bash -c '[[ -n ${OPENROUTER_API_KEY:-} ]] && [[ $(curl -sS -o /dev/null -w "%{http_code}" -H "Authorization: Bearer $OPENROUTER_API_KEY" https://openrouter.ai/api/v1/models) == 200 ]]'
label='Telegram getMe'; check bash -c '[[ -n ${TELEGRAM_BOT_TOKEN:-} ]] && [[ $(curl -sS -o /dev/null -w "%{http_code}" "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getMe") == 200 ]]'
channel=$(uv run python -c 'from knowledge_factory.core.config import get_settings; s=get_settings(); print(s.telegram_channel_id or s.telegram.channel_id)')
label='Telegram отправка и удаление'; check bash -c '
  [[ -n ${TELEGRAM_BOT_TOKEN:-} && -n $1 ]] || exit 1
  response=$(curl -fsS -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" --data-urlencode "chat_id=$1" --data-urlencode "text=🧪 verify_vps") || exit 1
  id=$(printf "%s" "$response" | uv run python -c "import json,sys; d=json.load(sys.stdin); print(d.get(\"result\",{}).get(\"message_id\",\"\"))")
  [[ -n $id ]] || exit 1
  curl -fsS -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/deleteMessage" -d "chat_id=$1" -d "message_id=$id" | uv run python -c "import json,sys; sys.exit(not json.load(sys.stdin).get(\"ok\"))"
' _ "$channel"
label='yt-dlp установлен'; check uv run yt-dlp --version
label='yt-dlp читает тестовое видео с cookies'; check bash -c '[[ -n $(uv run yt-dlp --cookies config.local/cookies.txt --skip-download --print "%(title)s" "https://www.youtube.com/watch?v=jNQXAC9IVRw") ]]'
label='ffmpeg установлен'; check ffmpeg -version
cp -a config "$work/config"
if [[ -d config.local ]]; then cp -a config.local "$work/config.local"; fi
label='kf test --limit 1 в изолированном каталоге'; check env KNOWLEDGE_FACTORY_HOME="$work" uv run kf test --limit 1
exit "$failed"
