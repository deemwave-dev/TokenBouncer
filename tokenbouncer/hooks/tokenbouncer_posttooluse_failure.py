#!/usr/bin/env python3
"""
TokenBouncer — Claude Code PostToolUseFailure Lifecycle Hook
============================================================
Fires after a Bash tool call fails:
1. Caches the full raw failure output to `.tokenbouncer/cache/<hash>.log`.
2. Records the failed command attempt in SQLite (scoped by session + worktree + TTL)
   so the PreToolUse 3-strike circuit breaker can halt identical failure loops before Strike 3.
3. Emits ZERO stdout (zero extra tokens on Strikes 1–2) and strictly fails open.
"""

import contextlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

# Support both in-repo execution and ~/.claude/hooks/ installed execution
HOOKS_DIR = str(Path(__file__).resolve().parent)
ROOT_DIR = str(Path(__file__).resolve().parent.parent.parent)
for _p in (ROOT_DIR, HOOKS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from tokenbouncer.config import get_logger
    logger = get_logger(__name__)
except ImportError as exc:
    logger = logging.getLogger(__name__)
    logger.warning("Could not import tokenbouncer.config.get_logger: %s", exc)

try:
    from tokenbouncer.meter import is_tokenbouncer_disabled, sanitize_secrets
except ImportError as exc:
    logger.warning("Could not import is_tokenbouncer_disabled: %s", exc)

    def is_tokenbouncer_disabled(prompt_text=None):
        return False

    def sanitize_secrets(text: str) -> str:
        return text

try:
    from tokenbouncer.hooks.tokenbouncer_pretooluse import is_tokenbouncer_project
except ImportError as exc:
    logger.warning("Fallback import for is_tokenbouncer_project: %s", exc)
    try:
        from tokenbouncer_pretooluse import is_tokenbouncer_project
    except ImportError as inner_exc:
        logger.warning("Could not import is_tokenbouncer_project: %s", inner_exc)

        def is_tokenbouncer_project(cwd_str: str) -> bool:
            return False


@contextlib.contextmanager
def _with_cwd(cwd: str):
    """Temporarily switches cwd to the hook payload's project directory."""
    prev = None
    if cwd:
        try:
            target = Path(cwd).resolve()
            current = Path.cwd().resolve()
            if target != current and target.is_dir():
                prev = os.getcwd()
                os.chdir(str(target))
        except Exception as exc:
            logger.warning("Could not switch cwd to %r: %s", cwd, exc)
            prev = None
    try:
        yield
    finally:
        if prev is not None:
            try:
                os.chdir(prev)
            except Exception as exc:
                logger.warning("Could not restore cwd %s: %s", prev, exc)


def _extract_error_text(data: dict) -> str:
    """Extracts raw error text from Claude Code PostToolUseFailure payload variants."""
    parts = []
    for key in ("error", "stderr", "stdout", "tool_response", "toolResponse", "tool_output", "toolOutput"):
        val: Any = data.get(key)
        if not val:
            continue
        if isinstance(val, str):
            parts.append(val)
        elif isinstance(val, dict):
            sub_parts = []
            for sub_key in ("error", "stderr", "stdout", "output", "message", "text"):
                sub_val = val.get(sub_key)
                if isinstance(sub_val, str) and sub_val:
                    sub_parts.append(sub_val)
            if sub_parts:
                parts.append("\n".join(sub_parts))
        elif isinstance(val, list):
            text_items = [
                item.get("text", "") if isinstance(item, dict) else str(item)
                for item in val
            ]
            joined = "\n".join(t for t in text_items if t)
            if joined:
                parts.append(joined)
        if parts:
            break

    return "\n".join(p for p in parts if p)


def _extract_exit_code(data: dict) -> int:
    """Extracts a non-zero exit code from the hook payload, defaulting to 1."""
    raw_exit = data.get("exit_code")
    if raw_exit is None:
        raw_exit = data.get("exitCode")
    if raw_exit is None and isinstance(data.get("tool_response"), dict):
        raw_exit = data["tool_response"].get("exit_code")
    if isinstance(raw_exit, int) and not isinstance(raw_exit, bool) and raw_exit != 0:
        return raw_exit
    return 1


def main() -> int:
    try:
        raw_input = sys.stdin.read()
        if not raw_input.strip():
            return 0

        data = json.loads(raw_input)
        tool_name = data.get("toolName") or data.get("tool_name", "")
        tool_input = data.get("toolInput") or data.get("tool_input", {})
        cwd = data.get("cwd") or ""
        session_id = (
            data.get("session_id")
            or data.get("sessionId")
            or os.environ.get("TOKENBOUNCER_SESSION_ID")
            or None
        )

        if tool_name != "Bash" or not isinstance(tool_input, dict):
            return 0

        if not is_tokenbouncer_project(cwd):
            return 0

        command = (tool_input.get("command") or "").strip()
        if not command or is_tokenbouncer_disabled(command):
            return 0

        raw_error = sanitize_secrets(_extract_error_text(data))
        sanitized_cmd = sanitize_secrets(command)
        exit_code = _extract_exit_code(data)
        effective_cwd = cwd or None

        with _with_cwd(cwd):
            # 1. Cache full sanitized error log (fail-open; never emit dead #hash references)
            try:
                from tokenbouncer.cli_interceptor import cache_command_output
                hash_id, log_path = cache_command_output(
                    sanitized_cmd, raw_error, exit_code=exit_code, cwd=effective_cwd
                )
                if log_path is None:
                    logger.warning(
                        "PostToolUseFailure failed to cache raw error log for %r; skipping cached log registration",
                        sanitized_cmd,
                    )
                else:
                    try:
                        from tokenbouncer.state_db import StateDB
                        StateDB(cwd=effective_cwd).record_cached_log(
                            hash_id, str(log_path), sanitized_cmd
                        )
                    except Exception as exc:
                        logger.warning("PostToolUseFailure record_cached_log failed: %s", exc)
            except Exception as exc:
                logger.warning("PostToolUseFailure cache_command_output failed: %s", exc)

            # 2. Record failed command attempt for 3-strike tracking (fail-open)
            try:
                from tokenbouncer.state_db import StateDB
                StateDB(cwd=effective_cwd).record_command_attempt(
                    sanitized_cmd,
                    exit_code=exit_code,
                    error_text=raw_error,
                    session_id=session_id,
                    cwd=effective_cwd,
                )
            except Exception as exc:
                logger.warning("PostToolUseFailure record_command_attempt failed: %s", exc)

        # Silent exit 0: zero extra tokens injected on Strikes 1–2
        return 0

    except Exception as exc:
        logger.warning("TokenBouncer PostToolUseFailure hook error (failing open): %s", exc)
        return 0


if __name__ == "__main__":
    sys.exit(main())
