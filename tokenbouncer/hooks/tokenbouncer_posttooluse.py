#!/usr/bin/env python3
"""
TokenBouncer — Claude Code PostToolUse Lifecycle Hook
=====================================================
Fires after a Bash tool call succeeds:
1. Resets the 3-strike circuit breaker for the succeeding command.
2. When output exceeds 120 lines, caches the full raw output to `.tokenbouncer/cache/<hash>.log`
   and emits a lossless head+tail compressed summary referencing `#<hash>` inside Claude Code's
   native Bash `updatedToolOutput` object schema.
3. When output is <= 120 lines (or caching fails), exits 0 silently with zero extra tokens.
"""

import contextlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Tuple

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


MAX_UNCOMPRESSED_LINES = 120
MAX_UNCOMPRESSED_CHARS = 16_000
MAX_LINE_CHARS = 500
HEAD_LINES = 40
TAIL_LINES = 40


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


def _extract_raw_tool_response(data: dict) -> Any:
    """Returns the raw tool_response field across Claude Code payload naming variants."""
    for key in ("tool_response", "toolResponse", "tool_output", "toolOutput"):
        if key in data and data[key] is not None:
            return data[key]
    return None


def _extract_response_metadata(data: dict) -> Tuple[str, bool, bool]:
    """Extracts (original_stderr, original_interrupted, original_is_image) from tool_response."""
    tool_response = data.get("tool_response")
    if tool_response is None:
        tool_response = data.get("toolResponse")
    if isinstance(tool_response, dict):
        original_stderr = str(tool_response.get("stderr") or "")
        original_interrupted = bool(tool_response.get("interrupted", False))
        original_is_image = bool(tool_response.get("isImage", False))
        return original_stderr, original_interrupted, original_is_image
    return "", False, False


def _extract_output_text(data: dict) -> str:
    """Extracts raw output string from Claude Code PostToolUse payload variants."""
    raw = _extract_raw_tool_response(data)

    if isinstance(raw, str):
        return raw

    if isinstance(raw, dict):
        parts = []
        stdout_val = raw.get("stdout")
        stderr_val = raw.get("stderr")
        if isinstance(stdout_val, str) and stdout_val:
            parts.append(stdout_val)
        if isinstance(stderr_val, str) and stderr_val:
            parts.append(stderr_val)
        if parts:
            return "\n".join(parts)

        for key in ("output", "text", "content"):
            val = raw.get(key)
            if isinstance(val, str) and val:
                return val
            if isinstance(val, list):
                text_items = [
                    item.get("text", "") if isinstance(item, dict) else str(item)
                    for item in val
                ]
                joined = "\n".join(t for t in text_items if t)
                if joined:
                    return joined
        return ""

    if isinstance(raw, list):
        return "\n".join(
            item.get("text", "") if isinstance(item, dict) else str(item)
            for item in raw
        )

    return ""


def _extract_stdout_for_compression(data: dict, raw_output: str) -> str:
    """Returns stdout text to compress without duplicating stderr when tool_response is an object."""
    raw = _extract_raw_tool_response(data)
    if isinstance(raw, dict):
        stdout_val = raw.get("stdout")
        if isinstance(stdout_val, str) and (
            len(stdout_val.splitlines()) > MAX_UNCOMPRESSED_LINES or len(stdout_val) > MAX_UNCOMPRESSED_CHARS
        ):
            return stdout_val
    return raw_output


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

        raw_output = _extract_output_text(data)
        original_stderr, original_interrupted, original_is_image = _extract_response_metadata(data)
        sanitized_cmd = sanitize_secrets(command)
        effective_cwd = cwd or None

        with _with_cwd(cwd):
            # Reset circuit breaker on command success (fail-open)
            try:
                from tokenbouncer.state_db import StateDB
                StateDB(cwd=effective_cwd).reset_circuit_breaker(
                    command=sanitized_cmd, session_id=session_id, cwd=effective_cwd
                )
            except Exception as exc:
                logger.warning("PostToolUse circuit breaker reset failed: %s", exc)

            source_to_compress = _extract_stdout_for_compression(data, raw_output)
            lines_to_compress = source_to_compress.splitlines()
            exceeds_lines = len(lines_to_compress) > MAX_UNCOMPRESSED_LINES
            exceeds_chars = len(source_to_compress) > MAX_UNCOMPRESSED_CHARS
            if not exceeds_lines and not exceeds_chars:
                return 0

            # Cache full raw output before head+tail compression (fail-open: never emit dead #hash)
            hash_id = ""
            log_path = None
            try:
                from tokenbouncer.cli_interceptor import cache_command_output
                hash_id, log_path = cache_command_output(
                    sanitized_cmd, raw_output, exit_code=0, cwd=effective_cwd
                )
            except Exception as exc:
                logger.warning("PostToolUse cache_command_output failed: %s", exc)

            if log_path is None:
                logger.warning(
                    "PostToolUse failed to cache full log for %r; passing original output through unchanged",
                    sanitized_cmd,
                )
                return 0

            try:
                from tokenbouncer.state_db import StateDB
                StateDB(cwd=effective_cwd).record_cached_log(hash_id, str(log_path), sanitized_cmd)
            except Exception as exc:
                logger.warning("PostToolUse record_cached_log failed: %s", exc)

            def _cap_line(ln: str) -> str:
                return (ln[:MAX_LINE_CHARS] + "… [truncated]") if len(ln) > MAX_LINE_CHARS else ln

            if exceeds_lines:
                omitted = len(lines_to_compress) - (HEAD_LINES + TAIL_LINES)
                head_block = "\n".join(_cap_line(ln) for ln in lines_to_compress[:HEAD_LINES])
                tail_block = "\n".join(_cap_line(ln) for ln in lines_to_compress[-TAIL_LINES:])
                compressed_text = (
                    f"{head_block}\n"
                    f"... [TokenBouncer: compressed {omitted} lines | full log cached as #{hash_id} "
                    f'— call bouncer_peek("#{hash_id}") to inspect] ...\n'
                    f"{tail_block}"
                )
            else:
                capped_lines = "\n".join(_cap_line(ln) for ln in lines_to_compress)
                compressed_text = (
                    f"{capped_lines[:MAX_UNCOMPRESSED_CHARS]}\n"
                    f"... [TokenBouncer: compressed {len(source_to_compress):,} chars | full log cached as #{hash_id} "
                    f'— call bouncer_peek("#{hash_id}") to inspect] ...'
                )

            output_payload = {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "updatedToolOutput": {
                        "stdout": compressed_text,
                        "stderr": original_stderr,
                        "interrupted": original_interrupted,
                        "isImage": original_is_image,
                    },
                }
            }
            json.dump(output_payload, sys.stdout)
            return 0

    except Exception as exc:
        logger.warning("TokenBouncer PostToolUse hook error (failing open): %s", exc)
        return 0


if __name__ == "__main__":
    sys.exit(main())
