#!/usr/bin/env python3
"""
TokenBouncer — Claude Code PreToolUse Lifecycle Hook
===================================================
Guards native Bash tool calls before execution:
1. Pre-execution 3-strike circuit breaker: halts repeated identical failure loops
   before Strike 3 (exit code 2 with actionable stderr guidance).
2. Transparent passthrough by default: does NOT rewrite `updatedInput.command`
   unless `--wrap-test-runners` is explicitly opted in.
3. Strict security: NEVER auto-approves permissions; preserves Claude Code's
   native permission dialogs and audit logs.
"""

import contextlib
import json
import logging
import os
import re
import shutil
import sys
from pathlib import Path
from typing import List, Optional

# Ensure TokenBouncer package parent is on path for tokenbouncer.* imports
ROOT_DIR = str(Path(__file__).resolve().parent.parent.parent)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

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


SHELL_OPERATOR_PATTERN = re.compile(r"&&|\|\||[&;|^><\n\r`]|\$\(")


def _has_shell_operators(command: str) -> bool:
    """Returns True if command contains shell chaining, piping, redirection, or subshell operators."""
    return bool(SHELL_OPERATOR_PATTERN.search(command))


@contextlib.contextmanager
def _with_cwd(cwd: str):
    """Temporarily switches cwd to the hook payload's project directory so SQLite resolves locally."""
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


def is_tokenbouncer_project(cwd_str: str) -> bool:
    """
    Checks if the current working directory has opted into TokenBouncer:
    1. Traverses upwards from cwd.
    2. Boundaries: Stops immediately upon reaching:
       - A directory containing .git (repository root boundary)
       - Path.home() (user home directory boundary)
       - Filesystem root
    3. Explicit exclusion: Never treats Path.home() / ".tokenbouncer" as an opt-in marker.
    4. Marker: Checks for presence of .tokenbouncer directory or .tokenbouncerrc file.
    """
    # Allow explicit global override if developer sets TOKENBOUNCER_ALL_PROJECTS=1
    if os.environ.get("TOKENBOUNCER_ALL_PROJECTS") == "1":
        return True

    if not cwd_str:
        cwd = Path.cwd()
    else:
        try:
            cwd = Path(cwd_str).resolve()
        except Exception as exc:
            logger.warning("Could not resolve cwd %r: %s", cwd_str, exc)
            cwd = Path.cwd()

    home = Path.home().resolve()

    curr = cwd
    while True:
        # Never consider Path.home() / ".tokenbouncer" as an opt-in marker
        if curr == home:
            return False

        tb_dir = curr / ".tokenbouncer"
        tb_rc = curr / ".tokenbouncerrc"
        if tb_dir.is_dir() or tb_rc.is_file():
            # Check if project explicitly disabled TokenBouncer locally
            if (tb_dir / "disabled").exists():
                return False
            return True

        # Stop traversal if we hit a git root
        if (curr / ".git").exists():
            return False

        parent = curr.parent
        if parent == curr:
            # Hit filesystem root
            break
        curr = parent

    return False


# Read-only safe commands retained for backwards compatibility
TRIVIAL_COMMANDS = {
    "ls", "dir", "pwd", "cd", "mkdir",
    "git status", "git branch", "git diff", "git log",
    "echo", "cat", "type", "whoami", "hostname", "date"
}


def _is_single_trivial(cmd: str) -> bool:
    c = cmd.strip()
    if not c:
        return True
    for trivial in TRIVIAL_COMMANDS:
        if c == trivial or c.startswith(trivial + " "):
            return True
    return False


def is_trivial_or_background(command: str) -> bool:
    cmd_clean = command.strip()
    # Check background command ending in &
    if cmd_clean.endswith("&"):
        return True

    # If compound command (&&, ||, ;)
    if any(op in cmd_clean for op in ["&&", "||", ";"]):
        parts = re.split(r'&&|\|\||;', cmd_clean)
        for part in parts:
            p = part.strip()
            if not p:
                continue
            if not _is_single_trivial(p):
                return False
        return True

    return _is_single_trivial(cmd_clean)


def is_already_tokenbouncer(cmd: str) -> bool:
    c = cmd.strip()
    return (
        c.startswith("tokenbouncer")
        or c.startswith("python -m tokenbouncer")
        or c.startswith("python -m cli")
        or (sys.executable in c and "tokenbouncer" in c)
    )


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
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

        # Boundary check: fail open / transparent passthrough if not opted-in
        if not is_tokenbouncer_project(cwd):
            return 0

        command = (tool_input.get("command") or "").strip()
        if not command or is_tokenbouncer_disabled(command):
            return 0

        sanitized_cmd = sanitize_secrets(command)

        # Pre-execution 3-strike circuit breaker + Same-Error Thrash Guard (ALWAYS active; strictly fail-open)
        cb_state = {
            "strikes": 0,
            "same_error_strikes": 0,
            "same_error_edits": 0,
            "hash_id": None,
            "error_snippet": None,
            "should_block": False,
            "block_reason": None,
        }
        effective_cwd = cwd or None
        with _with_cwd(cwd):
            try:
                from tokenbouncer.state_db import StateDB
                cb_state = StateDB(cwd=effective_cwd).get_circuit_breaker_state(
                    sanitized_cmd, session_id=session_id, cwd=effective_cwd
                )
            except Exception as exc:
                logger.warning("PreToolUse circuit breaker lookup failed (failing open): %s", exc)

        if cb_state.get("should_block"):
            hash_id = cb_state.get("hash_id")
            error_snippet = cb_state.get("error_snippet")
            block_reason = cb_state.get("block_reason")
            hash_ref = f"#{hash_id}" if hash_id else "#<hash>"
            if block_reason == "thrash":
                same_count = int(cb_state.get("same_error_strikes", 3))
                edit_count = int(cb_state.get("same_error_edits", 1))
                msg_lines = [
                    f"🛑 TokenBouncer Same-Error Thrash Guard: blocked `{sanitized_cmd}` before Attempt {same_count + 1} "
                    f"({same_count} consecutive identical failures across {edit_count} edit(s)).",
                ]
            else:
                strikes = max(int(cb_state.get("strikes", 0)), int(cb_state.get("same_error_strikes", 2)))
                msg_lines = [
                    f"🛑 TokenBouncer Circuit Breaker: blocked `{sanitized_cmd}` before Strike {strikes + 1} "
                    f"({strikes} consecutive identical failures recorded with no workspace edits).",
                ]
            if error_snippet:
                first_line = str(error_snippet).splitlines()[0][:160]
                msg_lines.append(f"Last error: {first_line}")
            msg_lines.append(
                f"Inspect the cached failure log via `bouncer_peek(\"{hash_ref}\")` "
                f"or run `tokenbouncer reset` after fixing the root cause."
            )
            sys.stderr.write("\n".join(msg_lines) + "\n")
            return 2

        # Default behavior: do NOT rewrite updatedInput.command
        if "--wrap-test-runners" not in args:
            return 0

        # Opt-in --wrap-test-runners mode
        if shutil.which("tokenbouncer") is None:
            return 0

        if _has_shell_operators(command) or is_already_tokenbouncer(command):
            return 0

        try:
            from tokenbouncer.cli_interceptor import is_test_runner_command
            should_wrap = is_test_runner_command(command)
        except Exception as exc:
            logger.warning("Could not classify test runner command %r: %s", command, exc)
            should_wrap = False

        if not should_wrap:
            return 0

        updated_input = dict(tool_input)
        updated_input["command"] = f"tokenbouncer exec -- {command}"
        output_payload = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": updated_input,
            }
        }
        json.dump(output_payload, sys.stdout)
        return 0

    except Exception as exc:
        # On error, fail open so user commands are never permanently blocked
        logger.warning("TokenBouncer PreToolUse hook error (failing open): %s", exc)
        return 0


if __name__ == "__main__":
    sys.exit(main())
