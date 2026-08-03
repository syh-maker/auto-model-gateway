from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from pathlib import Path


IGNORED_PARTS = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
DATABASE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
TEXT_SUFFIXES = {
    "",
    ".bat",
    ".cfg",
    ".css",
    ".example",
    ".html",
    ".ini",
    ".json",
    ".md",
    ".ps1",
    ".py",
    ".sh",
    ".toml",
    ".txt",
    ".yaml",
    ".yml",
}
TOKEN_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])gh[ps]_[A-Za-z0-9]{30,}"),
    re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{20,}"),
)
PRIVATE_PATH_PATTERN = re.compile(r"(?i)(?:[A-Z]:[\\/]|/[a-z]/)Users[\\/][^\\/\s]+")
PRIVATE_KEY_PATTERN = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")


@dataclass(frozen=True)
class Finding:
    path: str
    message: str


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def scan_release(root: Path) -> list[Finding]:
    root = root.resolve()
    findings: list[Finding] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or any(part in IGNORED_PARTS for part in path.relative_to(root).parts):
            continue
        relative = _relative(path, root)
        lowered = path.name.lower()
        if lowered == ".env" or (lowered.startswith(".env.") and lowered != ".env.example"):
            findings.append(Finding(relative, f"private environment file must not be released: {relative}"))
        if path.suffix.lower() in DATABASE_SUFFIXES:
            findings.append(Finding(relative, f"runtime database must not be released: {relative}"))
        if ".backup" in lowered or lowered.endswith((".bak", ".orig")):
            findings.append(Finding(relative, f"backup file must not be released: {relative}"))
        if path.suffix.lower() not in TEXT_SUFFIXES or path.stat().st_size > 5 * 1024 * 1024:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if PRIVATE_PATH_PATTERN.search(text):
            findings.append(Finding(relative, f"user-specific path found in {relative}"))
        if PRIVATE_KEY_PATTERN.search(text):
            findings.append(Finding(relative, f"private key material found in {relative}"))
        if any(pattern.search(text) for pattern in TOKEN_PATTERNS):
            findings.append(Finding(relative, f"credential-like token found in {relative}"))
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="Fail if a release tree contains private artifacts or likely credentials.")
    parser.add_argument("root", nargs="?", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    findings = scan_release(args.root)
    if findings:
        print("Release safety check failed:")
        for finding in findings:
            print(f"- {finding.message}")
        return 1
    print("Release safety check passed: no private artifacts or likely credentials found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
