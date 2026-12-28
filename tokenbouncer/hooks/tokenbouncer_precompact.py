#!/usr/bin/env python3
"""
TokenBouncer — Claude Code PreCompact Lifecycle Hook
===================================================
Fires immediately before context window compaction occurs:
1. Only runs inside opted-in projects (`<repo>/.tokenbouncer/` exists); exits 0 with zero
   disk writes outside opted-in projects.
2. Writes a compact per-project `<repo>/.tokenbouncer/session_state.md` snapshot (NEVER
   writing to `~/.tokenbouncer/session_state.md`).
3. Flushes session file reads and resets turn counters in the project's `StateDB(cwd=cwd)`.
"""

import json
import logging
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple

# Ensure TokenBouncer package parent is on path when run directly from repo or ~/.claude/hooks/
HOOKS_DIR = str(Path(__file__).resolve().parent)
ROOT_DIR = str(Path(__file__).resolve().parent.parent.parent)
for _p in (ROOT_DIR, HOOKS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from tokenbouncer.config import get_logger, get_project_session_state_path
    logger = get_logger(__name__)
except ImportError as exc:
    logger = logging.getLogger(__name__)
    logger.warning("Could not import tokenbouncer.config helpers: %s", exc)
    get_project_session_state_path = None


def _resolve_session_state_path(cwd: Optional[str] = None) -> Optional[Path]:
    """Return <project_root>/.tokenbouncer/session_state.md ONLY for opted-in repos; else None."""
    if get_project_session_state_path is not None:
        return get_project_session_state_path(cwd)

    try:
        curr = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    except OSError as exc:
        logger.warning("Failed to resolve cwd %r in PreCompact fallback: %s", cwd, exc)
        return None

    home = Path.home().resolve()
    while True:
        if curr == home:
            return None
        tb_dir = curr / ".tokenbouncer"
        if tb_dir.is_dir():
            return tb_dir / "session_state.md"
        if (curr / ".git").exists():
            return None
        parent = curr.parent
        if parent == curr:
            return None
        curr = parent


def _parse_stdin_payload() -> Tuple[str, Optional[str]]:
    """Parse optional JSON stdin payload for cwd and session_id; fall back to os.getcwd()."""
    cwd = ""
    session_id: Optional[str] = None

    try:
        is_tty = sys.stdin is None or sys.stdin.isatty()
    except Exception as exc:
        logger.warning("Could not inspect sys.stdin.isatty() in PreCompact hook: %s", exc)
        is_tty = True

    if not is_tty:
        try:
            raw_input = sys.stdin.read()
        except Exception as exc:
            logger.warning("Could not read sys.stdin in PreCompact hook: %s", exc)
            raw_input = ""
        if raw_input and raw_input.strip():
            try:
                data = json.loads(raw_input)
                if isinstance(data, dict):
                    raw_cwd = data.get("cwd")
                    if isinstance(raw_cwd, str) and raw_cwd.strip():
                        cwd = raw_cwd.strip()
                    raw_sid = data.get("session_id") or data.get("sessionId")
                    if isinstance(raw_sid, str) and raw_sid.strip():
                        session_id = raw_sid.strip()
                else:
                    logger.warning("PreCompact stdin JSON payload was not an object")
            except json.JSONDecodeError as exc:
                logger.warning("PreCompact hook received malformed JSON on stdin: %s", exc)

    if not cwd:
        try:
            cwd = os.getcwd()
        except OSError as exc:
            logger.warning("Could not determine os.getcwd() in PreCompact hook: %s", exc)
            cwd = ""

    if not session_id:
        session_id = os.environ.get("TOKENBOUNCER_SESSION_ID") or None

    return cwd, session_id


def clear_workspace_state(cwd: Optional[str] = None) -> None:
    """Clears session file reads and resets turn counters ONLY for opted-in projects."""
    state_path = _resolve_session_state_path(cwd)
    if state_path is None:
        return

    tb_dir = state_path.parent
    project_cwd = cwd or str(tb_dir.parent)

    # 1. Preferred: project-scoped StateDB(cwd=...)
    try:
        from tokenbouncer.state_db import StateDB
        db = StateDB(cwd=project_cwd)
        db.clear_reads()
        if hasattr(db, "reset_turn_count"):
            db.reset_turn_count()
        return
    except Exception as exc:
        logger.warning("Could not clear workspace state via StateDB(cwd=%r): %s", project_cwd, exc)

    # 2. Direct SQLite flush ONLY on the opted-in project's .tokenbouncer/state.db
    db_file = tb_dir / "state.db"
    if db_file.exists():
        try:
            with sqlite3.connect(str(db_file), timeout=5.0) as conn:
                conn.execute("DELETE FROM session_reads")
                cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(session_telemetry)").fetchall()
                }
                reset_cols = [
                    c for c in ("turn_count", "estimated_tokens", "hard_stop_tripped", "hard_stop_released")
                    if c in cols
                ]
                if reset_cols:
                    set_clause = ", ".join(f"{c} = 0" for c in reset_cols)
                    conn.execute(f"UPDATE session_telemetry SET {set_clause}")
                conn.commit()
        except Exception as exc:
            logger.warning("Failed to flush direct SQLite state at %s: %s", db_file, exc)


def write_session_state_snapshot(
    cwd: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Optional[Path]:
    """
    Generates a lightweight <repo>/.tokenbouncer/session_state.md snapshot before compaction.
    Strictly no-ops outside opted-in projects and NEVER writes to ~/.tokenbouncer/session_state.md.
    """
    state_path = _resolve_session_state_path(cwd)
    if state_path is None:
        return None

    tb_dir = state_path.parent
    project_root = tb_dir.parent

    # 1. Pull execution telemetry from project's state.db (only if it already exists)
    last_cmd = ""
    last_exit = 0
    last_error = ""
    db_file = tb_dir / "state.db"
    if db_file.exists():
        try:
            with sqlite3.connect(str(db_file), timeout=5.0) as conn:
                conn.row_factory = sqlite3.Row
                row = None
                if session_id:
                    row = conn.execute(
                        "SELECT * FROM session_telemetry WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                if row is None:
                    row = conn.execute(
                        "SELECT * FROM session_telemetry WHERE session_id = 'main'"
                    ).fetchone()
                if row:
                    keys = row.keys()
                    last_cmd = (row["last_command"] if "last_command" in keys else "") or ""
                    last_exit = (row["last_exit_code"] if "last_exit_code" in keys else 0) or 0
                    last_error = ((row["last_error_snippet"] if "last_error_snippet" in keys else "") or "").strip()
        except Exception as exc:
            logger.warning("Failed to read session telemetry from %s: %s", db_file, exc)

    # 2. Pull git status from the opted-in project root
    modified_files = []
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(project_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                if line.strip():
                    modified_files.append(line.strip())
    except Exception as exc:
        logger.warning("Failed to read git status for precompact snapshot in %s: %s", project_root, exc)

    # 3. Format compact snapshot (<25 lines)
    now_iso = datetime.now().isoformat()
    lines = [
        f"# 📌 TokenBouncer Session State ({now_iso})",
        "",
        "### 📂 Modified / Active Files:",
    ]
    if modified_files:
        for f in modified_files[:10]:
            lines.append(f"- `{f}`")
        if len(modified_files) > 10:
            lines.append(f"- ... and {len(modified_files) - 10} more files")
    else:
        lines.append("- (Working tree clean)")

    lines.append("")
    lines.append("### 🧪 Last Execution State:")
    if last_cmd:
        status_icon = "✅" if last_exit == 0 else "❌"
        lines.append(f"- Command: `{last_cmd}`")
        lines.append(f"- Status: {status_icon} (exit code {last_exit})")
        if last_error and last_exit != 0:
            first_err_line = last_error.splitlines()[0][:100]
            lines.append(f"- Error: `{first_err_line}`")
    else:
        lines.append("- (No recent test/command telemetry)")

    lines.append("")
    lines.append("### 🎯 Post-Compact Protocol:")
    lines.append("- Context was compacted. Resume next task directly without re-reading whole files.")

    try:
        state_path.write_text("\n".join(lines), encoding="utf-8")
        return state_path
    except Exception as exc:
        logger.warning("Failed to write session state snapshot to %s: %s", state_path, exc)
        return None


def main() -> int:
    cwd, session_id = _parse_stdin_payload()
    state_path = _resolve_session_state_path(cwd)
    if state_path is None:
        return 0

    try:
        write_session_state_snapshot(cwd=cwd, session_id=session_id)
        clear_workspace_state(cwd=cwd)
    except Exception as exc:
        logger.warning("TokenBouncer PreCompact hook failed for %s: %s", cwd, exc)

    # Claude Code PreCompact hook event notification response (no permissionDecision)
    output_payload = {
        "hookSpecificOutput": {
            "hookEventName": "PreCompact"
        }
    }
    json.dump(output_payload, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
