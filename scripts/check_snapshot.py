"""Check tracked snapshot paths and credentials without printing matched values."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

PATTERNS = (
    re.compile(rb"\bsk-(?:or-|proj-|live-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(rb"\b[0-9]{7,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(rb"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
    re.compile(rb"\b(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]{20,}\b"),
    re.compile(rb"\bAKIA[A-Z0-9]{16}\b"),
)
PRIVATE_ROOTS = (".rtt/", ".rtt-cache/", ".claude/worktrees/", ".config/yt-dlp/", "data/", "logs/", "backups/")


def main() -> int:
    listing = subprocess.run(["git", "ls-files", "-z"], check=True, stdout=subprocess.PIPE).stdout
    violations = 0
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        name = entry.decode()
        path = Path(name)
        private = name.startswith(PRIVATE_ROOTS) or name in (".claude/settings.json", "--cookies", "cookies.txt")
        private |= name.startswith("config.local/") and name != "config.local/.env.example"
        private |= path.name.startswith(".env") and path.name != ".env.example"
        private |= path.suffix in (".sqlite", ".sqlite3", ".db", ".pem", ".key")
        if private:
            violations += 1
            print(f"Unexpected private path: {name}")
        elif path.is_file():
            contents = path.read_bytes()
            if any(pattern.search(contents) for pattern in PATTERNS):
                violations += 1
                print(f"Credential-shaped content detected in {name}")
    print(f"Snapshot gate: {violations} violations")
    return int(violations != 0)


if __name__ == "__main__":
    raise SystemExit(main())
