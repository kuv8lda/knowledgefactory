#!/usr/bin/env bash
set -euo pipefail
export HOME=/home/kirill
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
set -a
source ~/.hermes/.env
set +a
exec /usr/bin/python3 ~/knowledge_factory/bin/autonomous_cycle.py cycle >> ~/knowledge_factory/logs/daily.log 2>&1
