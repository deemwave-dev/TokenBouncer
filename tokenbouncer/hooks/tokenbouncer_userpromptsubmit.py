#!/usr/bin/env python3
"""
TokenBouncer — Claude Code UserPromptSubmit Lifecycle Hook
==========================================================
Evaluates pre-flight cache TTL and marathon-thread guards on each submitted prompt:
1. Only runs inside opted-in projects (`<project_root>/.tokenbouncer/` exists);
   exits 0 silently with ZERO disk writes outside opted-in projects.
2. Respects `is_tokenbouncer_disabled(prompt)` and `is_cache_guard_enabled(cwd)`.
3. Emits Claude Code's required nested `hookSpecificOutput` JSON schema when a
   Cache Guard or Thread Guard warning triggers.
4. Strictly fail-open: never blocks prompt submission on any error.
"""

import json
import logging
import os
import sys
from pathlib import Path
from typing import Optional, Tuple

# Ensure TokenBouncer package parent is on path when run directly from repo or ~/.claude/hooks/
HOOKS_DIR = str(Path(__file__).resolve().parent)
ROOT_DIR = str(Path(__file__).resolve().parent.parent.parent)
for _p in (ROOT_DIR, HOOKS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from tokenbouncer.config import (
        get_logger,
        get_project_session_state_path,
        is_cache_guard_enabled,
    )
    logger = get_logger(__name__)
except ImportError as exc:
    logger = logging.getLogger(__name__)
    logger.warning("Could not import tokenbouncer.config helpers: %s", exc)
    get_project_session_state_path = None
    is_cache_guard_enabled = None

try:
    from tokenbouncer.meter import is_tokenbouncer_disabled
except ImportError as exc:
    logger.warning("Could not import is_tokenbouncer_disabled: %s", exc)

    def is_tokenbouncer_disabled(prompt_text: Optional[str] = None) -> bool:
        return False


def _find_opted_in_project_root(cwd: Optional[str] = None) -> Optional[Path]:
    """Return <project_root> ONLY when <project_root>/.tokenbouncer/ exists; never treats ~/.tokenbouncer as opt-in."""
    if get_project_session_state_path is not None:
        state_path = get_project_session_state_path(cwd)
        return state_path.parent.parent if state_path is not None else None

    try:
        curr = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    except OSError as exc:
        logger.warning("Failed to resolve cwd %r in UserPromptSubmit fallback: %s", cwd, exc)
        return None

    home = Path.home().resolve()
    while True:
        if curr == home:
            return None
        if (curr / ".tokenbouncer").is_dir():
            return curr
        if (curr / ".git").exists():
            return None
        parent = curr.parent
        if parent == curr:
            return None
        curr = parent


def _parse_stdin_payload() -> Optional[Tuple[str, str, str]]:
    """Parse Claude Code UserPromptSubmit JSON stdin payload into (cwd, session_id, prompt)."""
    try:
        is_tty = sys.stdin is None or sys.stdin.isatty()
    except Exception as exc:
        logger.warning("Could not inspect sys.stdin.isatty() in UserPromptSubmit hook: %s", exc)
        return None

    if is_tty:
        logger.warning("UserPromptSubmit hook invoked without piped stdin payload")
        return None

    try:
        raw_input = sys.stdin.read()
    except Exception as exc:
        logger.warning("Could not read sys.stdin in UserPromptSubmit hook: %s", exc)
        return None

    if not raw_input or not raw_input.strip():
        logger.warning("UserPromptSubmit hook received empty stdin payload")
        return None

    try:
        data = json.loads(raw_input)
    except json.JSONDecodeError as exc:
        logger.warning("UserPromptSubmit hook received malformed JSON on stdin: %s", exc)
        return None

    if not isinstance(data, dict):
        logger.warning("UserPromptSubmit stdin JSON payload was not an object")
        return None

    raw_cwd = data.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        cwd = raw_cwd.strip()
    else:
        try:
            cwd = os.getcwd()
        except OSError as exc:
            logger.warning("Could not determine os.getcwd() in UserPromptSubmit hook: %s", exc)
            cwd = ""

    raw_sid = data.get("session_id") or data.get("sessionId")
    if isinstance(raw_sid, str) and raw_sid.strip():
        session_id = raw_sid.strip()
    else:
        session_id = "default"

    raw_prompt = data.get("prompt")
    if raw_prompt is None:
        prompt = ""
    elif isinstance(raw_prompt, str):
        prompt = raw_prompt
    else:
        prompt = str(raw_prompt)

    return cwd, session_id, prompt


def main() -> int:
    try:
        parsed = _parse_stdin_payload()
        if parsed is None:
            return 0

        cwd, session_id, prompt = parsed

        if is_tokenbouncer_disabled(prompt):
            return 0

        # Strict opt-in check BEFORE touching StateDB or writing anything to disk
        project_root = _find_opted_in_project_root(cwd)
        if project_root is None:
            return 0

        if is_cache_guard_enabled is None or not is_cache_guard_enabled(cwd):
            return 0

        added_tokens = max(1, len(prompt) // 4)

        from tokenbouncer.state_db import StateDB

        warning = StateDB(cwd=cwd).record_turn_and_check_guard(
            session_id,
            added_tokens,
            cwd=cwd,
        )

        if isinstance(warning, str) and warning.strip():
            output = {
                "systemMessage": warning,
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": warning,
                },
            }
            print(json.dumps(output))
    except Exception as exc:
        logger.warning("TokenBouncer UserPromptSubmit hook failed: %s", exc)

    return 0


if __name__ == "__main__":
    sys.exit(main())
