"""Pre-commit sensitive information & privacy scanner for OneLook.

Stdlib-only so it runs reliably on macOS and Windows both inside `.venv` and
from native Git hooks. Never prints raw matched secret values.

Usage:
    python scripts/precommit_scan.py               # scan staged + modified tracked files
    python scripts/precommit_scan.py --staged      # scan staged index blobs only (Git hook)
    python scripts/precommit_scan.py --all         # scan all tracked + staged files
    python scripts/precommit_scan.py --install-hook
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent

ALLOW_MARKER = "precommit-scan: allow"

FORBIDDEN_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("forbidden_data_dir", re.compile(r"(?:^|/)data/", re.IGNORECASE)),
    ("forbidden_env_file", re.compile(r"(?:^|/)\.env(?:\.[^/]+)?$", re.IGNORECASE)),
    ("forbidden_sqlite_db", re.compile(r"\.(?:db|db-wal|db-shm|sqlite|sqlite3)$", re.IGNORECASE)),
    ("forbidden_session_file", re.compile(r"\.session(?:-journal)?$", re.IGNORECASE)),
    ("forbidden_credential_file", re.compile(r"(?:^|/)(?:credentials|token|client_secret[^/]*)\.json$", re.IGNORECASE)),
    ("forbidden_private_key_file", re.compile(r"\.(?:pem|key|p12|pfx)$", re.IGNORECASE)),
    ("forbidden_migration_bundle", re.compile(r"(?:^|/)migration_bundle_.*\.zip$", re.IGNORECASE)),
)

_GENERIC_USERNAMES = {
    "user",
    "username",
    "yourname",
    "your-name",
    "your_name",
    "you",
    "alice",
    "bob",
    "runner",
    "example",
    "demo",
    "foo",
    "bar",
    "name",
    "test",
    "me",
    "public",
    "default",
    "admin",
    "owner",
}

_PLACEHOLDER_HINTS = (
    "demo",
    "test",
    "fake",
    "mock",
    "example",
    "sample",
    "placeholder",
    "dummy",
    "changeme",
    "replace",
    "your_",
    "your-",
    "xxxx",
    "0000",
    "1234",
)

_SYNTHETIC_PHONE_HINTS = ("0000", "1111", "555", "123456", "999999")

CONTENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,})\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("telegram_bot_token", re.compile(r"\b\d{8,11}:AA[0-9A-Za-z_-]{30,}\b")),
    ("ai_provider_secret_key", re.compile(r"\bsk-(?:proj-|ant-)?[0-9A-Za-z_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    (
        "hardcoded_bearer_or_token",
        re.compile(
            r"(?:Authorization\s*:\s*Bearer\s+|(?:beeper|gcal|telegram|api|access|secret)[_-]?token\s*[:=]\s*[\"']?)([A-Za-z0-9._-]{24,})",
            re.IGNORECASE,
        ),
    ),
    ("local_user_path", re.compile(r"(?:[A-Za-z]:\\Users\\|/Users/|/home/)([A-Za-z0-9._-]{2,})")),
    ("beeper_personal_handle", re.compile(r"@([A-Za-z0-9._-]{3,}):beeper\.com\b", re.IGNORECASE)),
    ("beeper_live_room_id", re.compile(r"![A-Za-z0-9]{16,}:beeper\.local\b")),
    ("phone_number", re.compile(r"(?<![\w+])\+[1-9]\d{7,14}(?!\d)")),
    (
        "personal_email",
        re.compile(
            r"\b[A-Za-z0-9._%+-]+@(?!example\.(?:com|org|net)|localhost|users\.noreply\.github\.com|test\.local|demo\.local)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    detail: str


def _looks_like_placeholder(value: str) -> bool:
    low = value.lower()
    if any(hint in low for hint in _PLACEHOLDER_HINTS):
        return True
    if len(set(low)) <= 2:
        return True
    return False


def _is_binary(raw: bytes) -> bool:
    return b"\x00" in raw[:8192]


def scan_path(rel_path: str) -> list[Finding]:
    norm = rel_path.replace("\\", "/")
    findings: list[Finding] = []
    for rule_name, pattern in FORBIDDEN_PATH_PATTERNS:
        if pattern.search(norm):
            findings.append(Finding(path=norm, line=0, rule=rule_name, detail="Forbidden path must not be committed"))
    return findings


def scan_content(rel_path: str, raw: bytes) -> list[Finding]:
    norm = rel_path.replace("\\", "/")
    if _is_binary(raw):
        return []
    text = raw.decode("utf-8", errors="ignore")
    findings: list[Finding] = []
    is_test_file = norm.startswith("tests/") or "/tests/" in norm

    for idx, line in enumerate(text.splitlines(), start=1):
        if ALLOW_MARKER in line:
            continue
        for rule_name, pattern in CONTENT_RULES:
            for match in pattern.finditer(line):
                matched = match.group(1) if match.lastindex else match.group(0)
                if rule_name in ("local_user_path", "beeper_personal_handle"):
                    if matched.lower() in _GENERIC_USERNAMES:
                        continue
                elif rule_name == "hardcoded_bearer_or_token":
                    if _looks_like_placeholder(matched):
                        continue
                elif rule_name == "phone_number":
                    if is_test_file and any(h in matched for h in _SYNTHETIC_PHONE_HINTS):
                        continue
                elif rule_name == "personal_email":
                    # Ignore mailto/placeholder domains or synthetic demo fixtures inside tests or demo seeds
                    if _looks_like_placeholder(matched):
                        continue
                findings.append(
                    Finding(
                        path=norm,
                        line=idx,
                        rule=rule_name,
                        detail="Potential sensitive/personal value detected (redacted)",
                    )
                )
                break
    return findings


def _git_lines(args: list[str], cwd: Path = ROOT_DIR) -> list[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _git_staged_blob(rel_path: str, cwd: Path = ROOT_DIR) -> bytes | None:
    proc = subprocess.run(
        ["git", "show", f":{rel_path}"],
        cwd=str(cwd),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def scan_repo(mode: str = "default", cwd: Path = ROOT_DIR) -> tuple[list[Finding], int]:
    """Scan repository files according to mode ('default', 'staged', or 'all')."""
    staged_paths = set(_git_lines(["diff", "--cached", "--name-only", "--diff-filter=ACMR"], cwd=cwd))
    if mode == "staged":
        targets = sorted(staged_paths)
    elif mode == "all":
        tracked = set(_git_lines(["ls-files"], cwd=cwd))
        targets = sorted(tracked | staged_paths)
    else:
        modified = set(_git_lines(["diff", "--name-only", "--diff-filter=ACMR"], cwd=cwd))
        targets = sorted(staged_paths | modified)

    findings: list[Finding] = []
    scanned = 0
    for rel in targets:
        scanned += 1
        findings.extend(scan_path(rel))
        if rel in staged_paths and mode in ("staged", "default"):
            raw = _git_staged_blob(rel, cwd=cwd)
        else:
            p = cwd / rel
            raw = p.read_bytes() if p.is_file() else None
        if raw is not None:
            findings.extend(scan_content(rel, raw))
    return findings, scanned


def install_git_hook(cwd: Path = ROOT_DIR) -> Path:
    hook_dir = cwd / ".git" / "hooks"
    hook_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hook_dir / "pre-commit"
    hook_script = """#!/usr/bin/env sh
set -eu
ROOT="$(git rev-parse --show-toplevel)"
if [ -x "$ROOT/.venv/bin/python" ]; then
  PY="$ROOT/.venv/bin/python"
elif [ -x "$ROOT/.venv/Scripts/python.exe" ]; then
  PY="$ROOT/.venv/Scripts/python.exe"
elif command -v python3 >/dev/null 2>&1; then
  PY="python3"
else
  PY="python"
fi
exec "$PY" "$ROOT/scripts/precommit_scan.py" --staged
"""
    hook_path.write_text(hook_script, encoding="utf-8", newline="\n")
    try:
        hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    return hook_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan OneLook changes for secrets and personal data before committing.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--staged", action="store_true", help="Scan staged Git index files only")
    group.add_argument("--all", action="store_true", help="Scan all tracked and staged files in the repo")
    parser.add_argument("--install-hook", action="store_true", help="Install .git/hooks/pre-commit to run automatically")
    args = parser.parse_args(argv)

    if args.install_hook:
        custom_hooks = _git_lines(["config", "--get", "core.hooksPath"])
        hook_path = install_git_hook()
        print(f"[OneLook precommit-scan] Installed Git pre-commit hook at {hook_path}")
        if custom_hooks:
            print(
                f"[OneLook precommit-scan] Note: Git core.hooksPath is currently set to '{custom_hooks[0]}', "
                "which takes precedence over .git/hooks/pre-commit. Keep running 'python scripts/precommit_scan.py' before commits."
            )
        return 0

    mode = "staged" if args.staged else ("all" if args.all else "default")
    findings, scanned = scan_repo(mode=mode)
    if findings:
        print(f"[OneLook precommit-scan] BLOCKED: {len(findings)} sensitive-info finding(s) across {scanned} file(s):")
        for f in findings:
            loc = f"{f.path}:{f.line}" if f.line > 0 else f.path
            print(f"  - {loc} [{f.rule}] {f.detail}")
        print("[OneLook precommit-scan] Remove or redact the flagged content (or add '# precommit-scan: allow' only for intentional synthetic fixtures) and re-run.")
        return 1

    print(f"[OneLook precommit-scan] OK: scanned {scanned} file(s) ({mode} mode) — 0 sensitive-info findings.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
