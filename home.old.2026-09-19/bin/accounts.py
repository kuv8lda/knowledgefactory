"""Nous Portal account helpers used by config and autonomous_cycle."""
from __future__ import annotations

import os
import json
import hashlib
from pathlib import Path
from datetime import datetime, timezone

_KEYS: list[str] = []


def load_nous_keys() -> list[str]:
    global _KEYS
    if _KEYS:
        return _KEYS
    keys: list[str] = []
    env_keys = os.getenv("NOUS_KEYS", "").strip()
    if env_keys:
        keys.extend([k.strip() for k in env_keys.split(",") if k.strip()])
    key_file = Path(__file__).resolve().parent.parent / ".hermes" / "nous_keys.json"
    if key_file.exists():
        try:
            data = json.loads(key_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                keys.extend([k.strip() for k in data if isinstance(k, str) and k.strip()])
        except Exception:
            pass
    seen: set[str] = set()
    unique: list[str] = []
    for k in keys:
        if k not in seen:
            seen.add(k)
            unique.append(k)
    _KEYS = unique
    return _KEYS


def next_nous_key(prefix: str = "nous") -> str:
    keys = load_nous_keys()
    if not keys:
        raise RuntimeError(
            "No Nous Portal keys found. Set NOUS_KEYS or create ~/.hermes/nous_keys.json."
        )
    h = hashlib.sha1((prefix + datetime.now(timezone.utc).strftime("%Y%m%d%H")).encode()).hexdigest()
    return keys[int(h, 16) % len(keys)]
