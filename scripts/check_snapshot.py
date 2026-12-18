"""Check tracked snapshot paths and credentials without printing matched values."""

from __future__ import annotations

import ast
import io
import re
import subprocess
import tokenize
from pathlib import Path

PATTERNS = (
    re.compile(rb"\bsk-(?:or-|proj-|live-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(rb"\b[0-9]{7,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(rb"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
    re.compile(rb"\b(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]{20,}\b"),
    re.compile(rb"\bAKIA[A-Z0-9]{16}\b"),
)
PRIVATE_ROOTS = (".rtt/", ".rtt-cache/", ".claude/worktrees/", ".config/yt-dlp/", "data/", "logs/", "backups/")
WORD = re.compile(r"[^\W\d_]+")
LATIN = re.compile(r"[A-Za-z]")
CYRILLIC = re.compile(r"[\u0400-\u052f]")


def mixed_script(source: str) -> bool:
    strings = [
        node.value for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    strings.extend(
        token.string for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type in (tokenize.NAME, tokenize.COMMENT)
    )
    return any(LATIN.search(word) and CYRILLIC.search(word) for text in strings for word in WORD.findall(text))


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
            if path.suffix == ".py" and mixed_script(contents.decode()):
                violations += 1
                print(f"Mixed Latin and Cyrillic word in {name}")
    print(f"Snapshot gate: {violations} violations")
    return int(violations != 0)


if __name__ == "__main__":
    raise SystemExit(main())
