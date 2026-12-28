#!/usr/bin/env python3
"""
TokenBouncer — Clean-Room Audit & Zero-Leak Pre-Commit Gatekeeper
================================================================
Verifies that no staged or committed files contain:
1. Secrets, API keys, or PATs (GitHub, OpenAI, AWS, Bearer, generic key-value pairs)
2. Personal filesystem paths (C:\\Users\\, /home/, /Users/) or machine usernames
3. Forbidden runtime telemetry artifacts (staged Dashboard.html or .tokenbouncer/ files)
4. Non-zero metrics in template files
"""

import sys
import os
import re
import getpass
import subprocess
from pathlib import Path
from typing import Optional
from tokenbouncer.config import get_logger

logger = get_logger(__name__)

if sys.platform == "win32":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# High-entropy credential regexes
SECRET_PATTERNS = [
    (re.compile(r'gh[pousr]_[A-Za-z0-9_]{30,}'), "GitHub Personal Access Token"),
    (re.compile(r'github_pat_[A-Za-z0-9_]{60,}'), "GitHub Fine-Grained PAT"),
    (re.compile(r'sk-[a-zA-Z0-9_\-]{20,}'), "AI API Secret Key"),
    (re.compile(r'AKIA[0-9A-Z]{16}'), "AWS Access Key ID"),
    (re.compile(r'AIzaSy[A-Za-z0-9_\-]{33}'), "Google / Firebase API Key"),
    (re.compile(r'https?://[^:\s]+:[^@\s]+@'), "URL with embedded Basic Auth credentials"),
    (re.compile(r'(?i)\b(token|key|secret|password|bearer)\s*[:=]\s*["\']?[A-Za-z0-9_\-\.]{16,}["\']?'), "Key-Value Credential Assignment"),
]

# Personal path regexes
PATH_PATTERNS = [
    (re.compile(r'[A-Za-z]:[/\\]Users[/\\][^\s"\'<>`]+', re.IGNORECASE), "Windows User Directory Path"),
    (re.compile(r'/home/[a-zA-Z0-9_\-]+[^\s"\'<>`]*'), "Linux Home Directory Path"),
    (re.compile(r'/Users/[a-zA-Z0-9_\-]+[^\s"\'<>`]*'), "macOS User Directory Path"),
]

# Allowlisted files/paths that legitimately contain mock test data or sanitization logic
ALLOWLISTED_PATHS = {
    "tokenbouncer/clean_room_audit.py",
    "tokenbouncer/meter.py",
    "tests/test_sanitizer.py",
    ".githooks/pre-commit",
}

def get_staged_files() -> list:
    """Returns list of staged files from git diff."""
    try:
        res = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True
        )
        return [f.strip() for f in res.stdout.splitlines() if f.strip()]
    except Exception as exc:
        logger.warning("Failed to list staged git files: %s", exc)
        return []

FORBIDDEN_FILES = {"Dashboard.html", ".mcp.json"}

def _forbidden_violation(norm_path: str) -> Optional[str]:
    """Runtime/machine-specific files that must never enter git history."""
    if norm_path in FORBIDDEN_FILES or norm_path.startswith(".tokenbouncer/"):
        return f"Forbidden runtime file: '{norm_path}'. Machine-specific or runtime state must not be committed to git."
    return None

def _git_blob(spec: str) -> Optional[str]:
    """Reads a blob from git (':path' = staged index, 'sha:path' = commit) so we audit what is actually committed/pushed."""
    try:
        res = subprocess.run(["git", "show", spec], stdin=subprocess.DEVNULL, capture_output=True, check=True)
        return res.stdout.decode("utf-8", errors="ignore")
    except Exception as exc:
        logger.warning("Failed to read git blob %s: %s", spec, exc)
        return None

def audit_file(file_path_str: str) -> list:
    """Audits a single working-tree file for violations."""
    p = Path(file_path_str)
    norm_path = p.as_posix()
    forbidden = _forbidden_violation(norm_path)
    if forbidden:
        return [forbidden]
    if not p.is_file():
        return []
    try:
        content = p.read_text(encoding="utf-8", errors="ignore")
    except Exception as e:
        logger.warning("Could not read %s during clean-room audit: %s", norm_path, e)
        return [f"Could not read {norm_path}: {e}"]
    return audit_content(norm_path, content)

def audit_content(norm_path: str, content: str) -> list:
    """Scans file content for secrets, personal paths, path-scoped usernames and non-zero template metrics."""
    violations = []

    # Allowlisted files legitimately contain sanitizer patterns / fixtures
    if norm_path in ALLOWLISTED_PATHS:
        return []

    # 2. Check secret patterns
    for pattern, desc in SECRET_PATTERNS:
        matches = pattern.findall(content)
        if matches:
            for m in matches[:3]:
                # Mask secret in output
                masked = m[:4] + "*" * (len(m) - 8) + m[-4:] if len(m) > 8 else "***"
                violations.append(f"Secret detected ({desc}): {masked} in '{norm_path}'")

    # 3. Check personal paths
    for pattern, desc in PATH_PATTERNS:
        matches = pattern.findall(content)
        if matches:
            for m in matches[:3]:
                # Don't flag generic placeholder paths in docs/comments
                if any(k in m.lower() for k in ["username", "your_user", "<user", "example"]):
                    continue
                violations.append(f"Personal path detected ({desc}): '{m}' in '{norm_path}'")

    # 4. Check machine username
    try:
        current_user = getpass.getuser()
        if current_user and len(current_user) > 2 and current_user.lower() not in ("root", "admin", "administrator", "runner"):
            # Only flag if username appears in a path-like context
            user_pattern = re.compile(rf'(?:Users|home)[/\\]{re.escape(current_user)}', re.IGNORECASE)
            if user_pattern.search(content):
                violations.append(f"Current login username '{current_user}' detected in path in '{norm_path}'")
    except Exception as exc:
        logger.debug("Failed to resolve current login username for audit: %s", exc)

    # 5. Check templates for non-zero metrics
    if "template" in norm_path.lower():
        if re.search(r'\$(?:[1-9]\d*|\d+\.\d{2})', content) and not "$0.00" in content:
            # Check if hardcoded money saved in template
            if re.search(r'Saved\s+\$[1-9]', content):
                violations.append(f"Template contains non-zero saved metrics in '{norm_path}'. Must be zero-state.")

    return violations

def get_range_files(base: str, head: str) -> list:
    """Files added/changed between two commits (used by pre-push to audit exactly what leaves the machine)."""
    try:
        res = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=ACMR", base, head],
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=True
        )
        return [f.strip() for f in res.stdout.splitlines() if f.strip()]
    except Exception as exc:
        logger.warning("Failed to list git diff range %s..%s: %s", base, head, exc)
        return []

def audit_paths(paths: list, rev: str = "") -> list:
    """Audits paths as stored in git: rev='' reads the staged index, otherwise reads blobs at commit `rev`."""
    violations = []
    for path in paths:
        norm_path = Path(path).as_posix()
        forbidden = _forbidden_violation(norm_path)
        if forbidden:
            violations.append(forbidden)
            continue
        content = _git_blob(f"{rev}:{path}")
        if content is not None:
            violations.extend(audit_content(norm_path, content))
    return violations

def main(argv: Optional[list] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "--range":
        base, _, head = argv[1].partition("..")
        files, rev, action = get_range_files(base, head), head, "PUSH"
    else:
        files, rev, action = get_staged_files(), "", "COMMIT"

    if not files:
        print("ℹ️ Clean-Room Audit: No files to check.")
        return 0

    all_violations = audit_paths(files, rev)

    if all_violations:
        print("\n" + "=" * 70, file=sys.stderr)
        print(f"❌ CLEAN-ROOM AUDIT FAILED — {action} REJECTED", file=sys.stderr)
        print("=" * 70, file=sys.stderr)
        for v in all_violations:
            print(f"  • 🚫 {v}", file=sys.stderr)
        print("\nPlease remove all credentials, personal paths, or runtime state before continuing.", file=sys.stderr)
        print("=" * 70 + "\n", file=sys.stderr)
        return 1

    print(f"✅ Clean-Room Audit Passed ({len(files)} file(s) verified: 0 secrets or personal paths).")
    return 0

if __name__ == "__main__":
    sys.exit(main())
