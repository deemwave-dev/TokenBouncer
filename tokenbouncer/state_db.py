"""
TokenBouncer — Shared SQLite State Store (state_db.py)
=====================================================
Cross-process state synchronization between the long-lived server.py MCP process
and short-lived CLI subprocesses (tokenbouncer exec, git hooks, pretooluse hooks).

Uses SQLite in WAL (Write-Ahead Logging) mode for thread-safe, multi-process concurrency:
- Session file reads & Turn-TTL tracking
- Normalized error signatures & 3-strike circuit breaker
- Session telemetry tracking
"""

import os
import re
import time
import uuid
import sqlite3
import hashlib
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional, Dict, Any, Tuple, Set, Union

from tokenbouncer.config import (
    DEFAULT_CACHE_TTL_SECONDS,
    get_cache_guard_config,
    get_logger,
    get_tokenbouncer_dir,
)

logger = get_logger(__name__)

STRIKE_TTL_SECONDS = 1200


def _find_state_dir(cwd: Optional[Union[str, Path]] = None) -> str:
    return str(get_tokenbouncer_dir(str(cwd) if cwd is not None else None))


_DEFAULT_SESSION_ID: str = f"session-{uuid.uuid4().hex[:12]}"


def _resolve_session_id(session_id: Optional[str]) -> str:
    return session_id or _DEFAULT_SESSION_ID


def _resolve_strike_session_id(session_id: Optional[str]) -> str:
    if session_id and session_id.strip():
        return session_id.strip()
    env_sid = os.environ.get("TOKENBOUNCER_SESSION_ID", "").strip()
    if env_sid:
        return env_sid
    return "default"


_IGNORED_FINGERPRINT_DIRS = frozenset({
    ".git",
    ".tokenbouncer",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
})
_MAX_UNTRACKED_FINGERPRINT_FILES = 200
_MAX_UNTRACKED_HASH_BYTES = 262_144
_LARGE_UNTRACKED_EDGE_BYTES = 65_536


def _is_ignored_fingerprint_relpath(rel_path: str) -> bool:
    norm = rel_path.strip().replace("\\", "/")
    if not norm:
        return True
    parts = [p for p in norm.split("/") if p and p != "."]
    return any(p in _IGNORED_FINGERPRINT_DIRS for p in parts)


def compute_working_tree_fingerprint(cwd: Optional[str] = None) -> str:
    """Return a 12-char sha256 digest of git status + diff + untracked file contents, or '' if not in a git repo."""
    target_cwd = str(cwd) if cwd else os.getcwd()
    try:
        status_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=target_cwd,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        )
        if status_proc.returncode != 0:
            return ""
        diff_proc = subprocess.run(
            ["git", "diff", "--no-ext-diff"],
            cwd=target_cwd,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        )
        if diff_proc.returncode != 0:
            return ""
        untracked_proc = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
            cwd=target_cwd,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=2.0,
        )
    except FileNotFoundError as exc:
        logger.debug("git executable unavailable for working-tree fingerprint: %s", exc)
        return ""
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        logger.warning("Failed to compute working-tree fingerprint in %s: %s", target_cwd, exc)
        return ""

    filtered_status_lines = []
    for line in status_proc.stdout.splitlines():
        rel_candidate = line[3:].strip().strip('"') if len(line) > 3 else line.strip()
        if " -> " in rel_candidate:
            rel_candidate = rel_candidate.split(" -> ", 1)[-1].strip().strip('"')
        if not _is_ignored_fingerprint_relpath(rel_candidate):
            filtered_status_lines.append(line)

    untracked_hashes = []
    if untracked_proc.returncode == 0 and untracked_proc.stdout:
        raw_paths = [
            entry.decode("utf-8", errors="replace")
            for entry in untracked_proc.stdout.split(b"\x00")
            if entry
        ]
        base_dir = Path(target_cwd)
        count = 0
        for rel_p in sorted(raw_paths):
            if _is_ignored_fingerprint_relpath(rel_p):
                continue
            full_p = base_dir / rel_p
            try:
                st = full_p.stat()
                if not full_p.is_file():
                    continue
                if st.st_size <= _MAX_UNTRACKED_HASH_BYTES:
                    with open(full_p, "rb") as fh:
                        sample = fh.read(_MAX_UNTRACKED_HASH_BYTES)
                    content_digest = hashlib.sha256(sample).hexdigest()[:16]
                    untracked_hashes.append(f"{rel_p}:{st.st_size}:{content_digest}")
                else:
                    with open(full_p, "rb") as fh:
                        head_bytes = fh.read(_LARGE_UNTRACKED_EDGE_BYTES)
                        fh.seek(max(0, st.st_size - _LARGE_UNTRACKED_EDGE_BYTES))
                        tail_bytes = fh.read(_LARGE_UNTRACKED_EDGE_BYTES)
                    h = hashlib.sha256()
                    h.update(head_bytes)
                    h.update(b"\x00TAIL\x00")
                    h.update(tail_bytes)
                    h.update(f":{st.st_size}:{st.st_mtime_ns}".encode("ascii"))
                    content_digest = h.hexdigest()[:16]
                    untracked_hashes.append(f"{rel_p}:{st.st_size}:{st.st_mtime_ns}:{content_digest}")
                count += 1
                if count >= _MAX_UNTRACKED_FINGERPRINT_FILES:
                    break
            except OSError:
                continue

    status_block = "\n".join(filtered_status_lines)
    untracked_block = "\n".join(untracked_hashes)
    combined = f"{status_block}\n---\n{diff_proc.stdout}\n---\n{untracked_block}"
    return hashlib.sha256(combined.encode("utf-8", errors="replace")).hexdigest()[:12]


class StateDB:
    def __init__(self, db_path: Optional[str] = None, cwd: Optional[Union[str, Path]] = None):
        self._explicit_db_path = db_path
        self._cwd = str(cwd) if cwd is not None else None
        self._initialized_paths: Set[str] = set()
        self._lock = threading.Lock()

    @property
    def db_path(self) -> str:
        if self._explicit_db_path is not None:
            return self._explicit_db_path
        return os.path.join(_find_state_dir(self._cwd), "state.db")

    def _resolve_db_path(self, cwd: Optional[Union[str, Path]] = None) -> str:
        if self._explicit_db_path is not None:
            return self._explicit_db_path
        effective_cwd = cwd if cwd is not None else self._cwd
        return os.path.join(_find_state_dir(effective_cwd), "state.db")

    def _resolve_worktree_cwd(self, cwd: Optional[Union[str, Path]] = None) -> Optional[str]:
        if cwd is not None:
            return str(cwd)
        if self._cwd is not None:
            return self._cwd
        if self._explicit_db_path is not None:
            parent = Path(self._explicit_db_path).resolve(strict=False).parent
            if parent.name == ".tokenbouncer":
                return str(parent.parent)
            return str(parent)
        return None

    def _resolve_config_cwd(self, cwd: Optional[Union[str, Path]] = None) -> Optional[str]:
        if cwd is not None:
            return str(cwd)
        if self._cwd is not None:
            return str(self._cwd)
        db_path = getattr(self, "_explicit_db_path", None) or getattr(self, "_db_path", None)
        if db_path is not None:
            parent = Path(db_path).resolve(strict=False).parent
            if parent.name == ".tokenbouncer":
                return str(parent.parent)
        return None

    @contextmanager
    def _get_connection(self, cwd: Optional[Union[str, Path]] = None) -> Iterator[sqlite3.Connection]:
        path = self._resolve_db_path(cwd)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            with self._lock:
                if path not in self._initialized_paths:
                    self._init_db(conn)
                    self._initialized_paths.add(path)
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self, conn: sqlite3.Connection):
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS session_reads (
                file_path TEXT PRIMARY KEY,
                turn_count INTEGER NOT NULL,
                mtime REAL NOT NULL,
                sha256 TEXT NOT NULL,
                exports TEXT DEFAULT '',
                last_read_ts REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS circuit_breaker (
                session_id TEXT NOT NULL DEFAULT 'default',
                cmd_normalized TEXT NOT NULL,
                strikes INTEGER NOT NULL DEFAULT 0,
                same_error_strikes INTEGER NOT NULL DEFAULT 0,
                same_error_edits INTEGER NOT NULL DEFAULT 0,
                error_hash TEXT NOT NULL DEFAULT '',
                error_signature TEXT NOT NULL DEFAULT '',
                worktree_hash TEXT NOT NULL DEFAULT '',
                last_seen REAL NOT NULL,
                PRIMARY KEY (session_id, cmd_normalized)
            );

            CREATE TABLE IF NOT EXISTS workspace_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS session_telemetry (
                session_id TEXT PRIMARY KEY,
                turn_count INTEGER NOT NULL DEFAULT 0,
                estimated_tokens INTEGER NOT NULL DEFAULT 0,
                last_command TEXT DEFAULT '',
                last_exit_code INTEGER DEFAULT 0,
                last_error_snippet TEXT DEFAULT '',
                hard_stop_tripped INTEGER NOT NULL DEFAULT 0,
                hard_stop_released INTEGER NOT NULL DEFAULT 0,
                last_updated REAL NOT NULL,
                created_at REAL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS poll_tracker (
                action TEXT PRIMARY KEY,
                last_poll_ts REAL NOT NULL,
                poll_count INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS cached_logs (
                hash_id TEXT PRIMARY KEY,
                log_path TEXT NOT NULL,
                command TEXT,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS session_turns (
                session_id TEXT PRIMARY KEY,
                turn_count INTEGER NOT NULL DEFAULT 0,
                est_context_tokens INTEGER NOT NULL DEFAULT 0,
                last_activity_ts REAL NOT NULL,
                last_marathon_warned INTEGER NOT NULL DEFAULT 0
            );
        """)
        try:
            cb_cols = {row["name"] for row in conn.execute("PRAGMA table_info(circuit_breaker)").fetchall()}
            if cb_cols and ("session_id" not in cb_cols or "worktree_hash" not in cb_cols):
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS circuit_breaker_v2 (
                        session_id TEXT NOT NULL DEFAULT 'default',
                        cmd_normalized TEXT NOT NULL,
                        strikes INTEGER NOT NULL DEFAULT 0,
                        same_error_strikes INTEGER NOT NULL DEFAULT 0,
                        same_error_edits INTEGER NOT NULL DEFAULT 0,
                        error_hash TEXT NOT NULL DEFAULT '',
                        error_signature TEXT NOT NULL DEFAULT '',
                        worktree_hash TEXT NOT NULL DEFAULT '',
                        last_seen REAL NOT NULL,
                        PRIMARY KEY (session_id, cmd_normalized)
                    );
                    INSERT OR REPLACE INTO circuit_breaker_v2
                        (session_id, cmd_normalized, strikes, same_error_strikes, same_error_edits, error_hash, error_signature, worktree_hash, last_seen)
                    SELECT 'default', cmd_normalized, strikes, strikes, 0, error_hash, error_signature, '', last_seen
                    FROM circuit_breaker;
                    DROP TABLE circuit_breaker;
                    ALTER TABLE circuit_breaker_v2 RENAME TO circuit_breaker;
                """)
        except sqlite3.Error as exc:
            logger.warning("circuit_breaker schema migration failed: %s", exc)

        try:
            cb_cols = {row["name"] for row in conn.execute("PRAGMA table_info(circuit_breaker)").fetchall()}
            if cb_cols and "same_error_strikes" not in cb_cols:
                conn.execute(
                    "ALTER TABLE circuit_breaker ADD COLUMN same_error_strikes INTEGER NOT NULL DEFAULT 0"
                )
                conn.execute(
                    "UPDATE circuit_breaker SET same_error_strikes = strikes "
                    "WHERE same_error_strikes = 0 AND strikes > 0"
                )
            if cb_cols and "same_error_edits" not in cb_cols:
                conn.execute(
                    "ALTER TABLE circuit_breaker ADD COLUMN same_error_edits INTEGER NOT NULL DEFAULT 0"
                )
        except sqlite3.Error as exc:
            logger.warning("circuit_breaker thrash-guard schema migration failed: %s", exc)

        try:
            st_cols = {row["name"] for row in conn.execute("PRAGMA table_info(session_telemetry)").fetchall()}
            if st_cols and "created_at" not in st_cols:
                conn.execute("ALTER TABLE session_telemetry ADD COLUMN created_at REAL DEFAULT 0")
        except sqlite3.Error as exc:
            logger.warning("session_telemetry schema migration failed: %s", exc)

        try:
            turn_cols = {row["name"] for row in conn.execute("PRAGMA table_info(session_turns)").fetchall()}
            if turn_cols:
                migrations = (
                    ("turn_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("est_context_tokens", "INTEGER NOT NULL DEFAULT 0"),
                    ("last_activity_ts", "REAL NOT NULL DEFAULT 0"),
                    ("last_marathon_warned", "INTEGER NOT NULL DEFAULT 0"),
                )
                for col_name, col_def in migrations:
                    if col_name not in turn_cols:
                        conn.execute(f"ALTER TABLE session_turns ADD COLUMN {col_name} {col_def}")
        except sqlite3.Error as exc:
            logger.warning("session_turns schema migration failed: %s", exc)

    # ==========================================
    # Turn Counter
    # ==========================================
    def get_current_turn(self) -> int:
        with self._get_connection() as conn:
            row = conn.execute("SELECT value FROM workspace_meta WHERE key = 'current_turn'").fetchone()
            if row:
                try:
                    return int(row["value"])
                except ValueError as exc:
                    logger.warning("Invalid current_turn value %r: %s", row["value"], exc)
                    return 1
            return 1

    def increment_turn(self) -> int:
        with self._get_connection() as conn:
            current = self.get_current_turn()
            next_turn = current + 1
            conn.execute(
                "INSERT INTO workspace_meta (key, value) VALUES ('current_turn', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(next_turn),)
            )
            return next_turn

    # ==========================================
    # Session Reads & Unchanged-File Blocker
    # ==========================================
    def record_read(self, file_path: str, mtime: float, sha256: str, exports: str = ""):
        current_turn = self.get_current_turn()
        now = time.time()
        abs_path = os.path.abspath(file_path)
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO session_reads (file_path, turn_count, mtime, sha256, exports, last_read_ts)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_path) DO UPDATE SET
                    turn_count = excluded.turn_count,
                    mtime = excluded.mtime,
                    sha256 = excluded.sha256,
                    exports = excluded.exports,
                    last_read_ts = excluded.last_read_ts
                """,
                (abs_path, current_turn, mtime, sha256, exports, now)
            )

    def get_read(self, file_path: str) -> Optional[Dict[str, Any]]:
        abs_path = os.path.abspath(file_path)
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT file_path, turn_count, mtime, sha256, exports, last_read_ts FROM session_reads WHERE file_path = ?",
                (abs_path,)
            ).fetchone()
            if row:
                return dict(row)
            return None

    def clear_reads(self):
        """Flushes session reads immediately (called on Claude Code PreCompact or manual reset)."""
        with self._get_connection() as conn:
            conn.execute("DELETE FROM session_reads")

    # ==========================================
    # Error Normalization & Circuit Breaker
    # ==========================================
    @staticmethod
    def normalize_command(command: str) -> str:
        """Sanitizes secrets and strips surrounding whitespace/verbosity flags for consistent key matching."""
        try:
            from tokenbouncer.meter import sanitize_secrets
            cmd = sanitize_secrets(command).strip()
        except Exception:
            cmd = command.strip()
        # Remove trailing flags like -v, --verbose, -q
        cmd = re.sub(r'\s+-(?:v+|q|s)\b', '', cmd)
        return cmd

    @staticmethod
    def normalize_error(error_text: str) -> str:
        """
        Strips non-deterministic jitter from error output before hashing:
        - Timestamps (ISO, HH:MM:SS)
        - Durations (1.42s, 12ms)
        - Hex memory addresses (0x7f8b9c)
        - Thread / PID numbers
        - Ephemeral pytest / temp directory segments (pytest-N, pytest-of-*, tmpXXXX in temp dirs)
        """
        text = error_text.strip()
        # ISO / Date timestamps
        text = re.sub(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?', '<TS>', text)
        text = re.sub(r'\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b', '<TIME>', text)
        # Durations
        text = re.sub(r'\b\d+(?:\.\d+)?\s*(?:seconds?|secs?|s|milliseconds?|ms)\b', '<DUR>', text, flags=re.IGNORECASE)
        # Hex addresses (e.g. at 0x7ffd98b3c000)
        text = re.sub(r'0x[0-9a-fA-F]+', '<HEX>', text)
        # Process / thread IDs
        text = re.sub(r'\[pid\s*\d+\]', '[pid <PID>]', text, flags=re.IGNORECASE)
        text = re.sub(r'\bthread\s*\d+\b', 'thread <TID>', text, flags=re.IGNORECASE)
        # Ephemeral pytest and temp directory segments
        text = re.sub(r'pytest-of-[^/\\\s"\'<>|]+', 'pytest-of-<USER>', text)
        text = re.sub(r'(?<![A-Za-z0-9_])pytest-\d+(?![A-Za-z0-9_])', 'pytest-<N>', text)
        tmp_seg_re = re.compile(
            r'((?:^|[/\\])(?:tmp|temp|t|pytest-<N>|<TMP>)[/\\])tmp[a-zA-Z0-9_-]{4,}(?=[/\\]|$|[\s:"\'\),;\]])',
            flags=re.IGNORECASE,
        )
        for _ in range(4):
            updated = tmp_seg_re.sub(r'\1<TMP>', text)
            if updated == text:
                break
            text = updated
        return text

    def compute_error_hash(self, command: str, error_text: str) -> Tuple[str, str]:
        """Computes deterministic 8-char hash from normalized command + normalized error."""
        cmd_norm = self.normalize_command(command)
        norm_error = self.normalize_error(error_text)
        error_hash = hashlib.sha256((cmd_norm + norm_error).encode("utf-8", errors="replace")).hexdigest()[:8]
        return error_hash, norm_error

    def record_command_attempt_state(
        self,
        command: str,
        exit_code: int,
        error_text: str,
        session_id: Optional[str] = None,
        worktree_hash: Optional[str] = None,
        cwd: Optional[str] = None,
        now: Optional[float] = None,
        pre_worktree_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Records command attempt in SQLite scoped by session, working-tree hash, and TTL.
        Tracks untouched repeat strikes (`strikes`) and cross-edit same-error streaks
        (`same_error_strikes`, `same_error_edits`).
        """
        sid = _resolve_strike_session_id(session_id)
        cmd_norm = self.normalize_command(command)
        current_ts = time.time() if now is None else float(now)

        if exit_code == 0:
            # Command succeeded: reset strikes for this (session, command) without spawning git
            with self._get_connection(cwd=cwd) as conn:
                conn.execute(
                    "DELETE FROM circuit_breaker WHERE session_id = ? AND cmd_normalized = ?",
                    (sid, cmd_norm),
                )
            return {
                "strikes": 0,
                "same_error_strikes": 0,
                "same_error_edits": 0,
                "error_hash": "",
                "tripped": False,
            }

        effective_cwd = self._resolve_worktree_cwd(cwd)
        wt_hash = (
            compute_working_tree_fingerprint(effective_cwd)
            if worktree_hash is None
            else str(worktree_hash)
        )
        compare_wt_hash = wt_hash if pre_worktree_hash is None else str(pre_worktree_hash)

        # Command failed: compute normalized error and stable hash
        error_hash, norm_error = self.compute_error_hash(command, error_text)

        with self._get_connection(cwd=cwd) as conn:
            row = conn.execute(
                """
                SELECT strikes, same_error_strikes, same_error_edits, error_hash, worktree_hash, last_seen
                FROM circuit_breaker
                WHERE session_id = ? AND cmd_normalized = ?
                """,
                (sid, cmd_norm),
            ).fetchone()

            if row:
                is_expired = (current_ts - float(row["last_seen"])) > STRIKE_TTL_SECONDS
                prev_same = int(row["same_error_strikes"] or row["strikes"] or 0)
                has_active_same_error = (
                    (not is_expired) and (prev_same > 0) and (row["error_hash"] == error_hash)
                )
                worktree_changed = (row["worktree_hash"] or "") != compare_wt_hash
                if has_active_same_error:
                    same_error_strikes = prev_same + 1
                    if worktree_changed:
                        strikes = 1
                        same_error_edits = int(row["same_error_edits"] or 0) + 1
                    else:
                        strikes = int(row["strikes"]) + 1
                        same_error_edits = int(row["same_error_edits"] or 0)
                else:
                    strikes = 1
                    same_error_strikes = 1
                    same_error_edits = 0
            else:
                strikes = 1
                same_error_strikes = 1
                same_error_edits = 0

            conn.execute(
                """
                INSERT INTO circuit_breaker
                    (session_id, cmd_normalized, strikes, same_error_strikes, same_error_edits,
                     error_hash, error_signature, worktree_hash, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, cmd_normalized) DO UPDATE SET
                    strikes = excluded.strikes,
                    same_error_strikes = excluded.same_error_strikes,
                    same_error_edits = excluded.same_error_edits,
                    error_hash = excluded.error_hash,
                    error_signature = excluded.error_signature,
                    worktree_hash = excluded.worktree_hash,
                    last_seen = excluded.last_seen
                """,
                (
                    sid,
                    cmd_norm,
                    strikes,
                    same_error_strikes,
                    same_error_edits,
                    error_hash,
                    norm_error[:500],
                    wt_hash,
                    current_ts,
                ),
            )

        tripped = (strikes >= 3) or (same_error_strikes >= 3)
        return {
            "strikes": strikes,
            "same_error_strikes": same_error_strikes,
            "same_error_edits": same_error_edits,
            "error_hash": error_hash,
            "tripped": tripped,
        }

    def record_command_attempt(
        self,
        command: str,
        exit_code: int,
        error_text: str,
        session_id: Optional[str] = None,
        worktree_hash: Optional[str] = None,
        cwd: Optional[str] = None,
        now: Optional[float] = None,
        pre_worktree_hash: Optional[str] = None,
    ) -> Tuple[int, str, bool]:
        """
        Records command attempt in SQLite scoped by session, working-tree hash, and TTL.
        Returns: (strikes: int, hash_id: str, tripped: bool)
        """
        state = self.record_command_attempt_state(
            command,
            exit_code,
            error_text,
            session_id=session_id,
            worktree_hash=worktree_hash,
            cwd=cwd,
            now=now,
            pre_worktree_hash=pre_worktree_hash,
        )
        return (int(state["strikes"]), str(state["error_hash"]), bool(state["tripped"]))

    def get_circuit_breaker_state(
        self,
        command: str,
        session_id: Optional[str] = None,
        worktree_hash: Optional[str] = None,
        cwd: Optional[str] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Returns structured circuit breaker state for (session_id, normalized_cmd)
        respecting TTL, worktree changes, and cross-edit same-error thrashing.

        Behavior:
        - Untouched repeat breaker ("repeat"): blocks before Attempt 3 when the workspace
          has NOT changed since the previous failure and >= 2 consecutive identical
          failures are already recorded.
        - Same-error Thrash Guard ("thrash"): when the user/agent makes a genuinely new
          code edit after 2 failures, Attempt 3 is ALLOWED to run so a valid fix can pass.
          If blind edits still produce 3 consecutive identical normalized failures
          (`same_error_strikes >= 3` and `same_error_edits >= 1`), blocks pre-execution
          before Attempt 4 until `bouncer_peek("#<hash>")` or `tokenbouncer reset`.
        """
        sid = _resolve_strike_session_id(session_id)
        normalized_cmd = self.normalize_command(command)
        current_ts = time.time() if now is None else float(now)
        empty_state: Dict[str, Any] = {
            "strikes": 0,
            "same_error_strikes": 0,
            "same_error_edits": 0,
            "hash_id": None,
            "error_snippet": None,
            "worktree_hash": None if worktree_hash is None else str(worktree_hash),
            "worktree_changed": False,
            "should_block": False,
            "block_reason": None,
        }
        with self._get_connection(cwd=cwd) as conn:
            row = conn.execute(
                """
                SELECT strikes, same_error_strikes, same_error_edits,
                       error_hash AS hash_id, error_signature AS error_snippet,
                       worktree_hash, last_seen
                FROM circuit_breaker
                WHERE session_id = ? AND cmd_normalized = ?
                LIMIT 1
                """,
                (sid, normalized_cmd),
            ).fetchone()
            if not row:
                return empty_state
            if (current_ts - float(row["last_seen"])) > STRIKE_TTL_SECONDS:
                return empty_state

            effective_cwd = self._resolve_worktree_cwd(cwd)
            wt_hash = (
                compute_working_tree_fingerprint(effective_cwd)
                if worktree_hash is None
                else str(worktree_hash)
            )
            empty_state["worktree_hash"] = wt_hash

            worktree_changed = (row["worktree_hash"] or "") != wt_hash
            untouched_strikes = 0 if worktree_changed else int(row["strikes"])
            same_error_strikes = int(row["same_error_strikes"] or row["strikes"] or 0)
            same_error_edits = int(row["same_error_edits"] or 0)

            if same_error_strikes == 0:
                return empty_state

            if same_error_strikes >= 3 and same_error_edits >= 1:
                should_block = True
                block_reason: Optional[str] = "thrash"
            elif not worktree_changed and (untouched_strikes >= 2 or same_error_strikes >= 2):
                should_block = True
                block_reason = "repeat"
            else:
                should_block = False
                block_reason = None

            return {
                "strikes": untouched_strikes,
                "same_error_strikes": same_error_strikes,
                "same_error_edits": same_error_edits,
                "hash_id": row["hash_id"] or None,
                "error_snippet": row["error_snippet"] or None,
                "worktree_hash": wt_hash,
                "worktree_changed": worktree_changed,
                "should_block": should_block,
                "block_reason": block_reason,
            }

    def get_command_strikes(
        self,
        command: str,
        session_id: Optional[str] = None,
        worktree_hash: Optional[str] = None,
        cwd: Optional[str] = None,
        now: Optional[float] = None,
    ) -> Tuple[int, Optional[str], Optional[str]]:
        """Returns (strikes, hash_id, error_snippet) for (session_id, normalized_cmd) respecting TTL & worktree."""
        sid = _resolve_strike_session_id(session_id)
        normalized_cmd = self.normalize_command(command)
        current_ts = time.time() if now is None else float(now)
        effective_cwd = self._resolve_worktree_cwd(cwd)
        wt_hash = (
            compute_working_tree_fingerprint(effective_cwd)
            if worktree_hash is None
            else str(worktree_hash)
        )
        with self._get_connection(cwd=cwd) as conn:
            row = conn.execute(
                """
                SELECT strikes, error_hash AS hash_id, error_signature AS error_snippet, worktree_hash, last_seen
                FROM circuit_breaker
                WHERE session_id = ? AND cmd_normalized = ?
                LIMIT 1
                """,
                (sid, normalized_cmd),
            ).fetchone()
            if not row:
                return (0, None, None)
            if (current_ts - float(row["last_seen"])) > STRIKE_TTL_SECONDS:
                return (0, None, None)
            if (row["worktree_hash"] or "") != wt_hash:
                return (0, None, None)
            return (int(row["strikes"]), row["hash_id"] or None, row["error_snippet"] or None)

    @staticmethod
    def _global_index_db_path() -> Optional[Path]:
        """Return the global home SQLite DB path (~/.tokenbouncer/state.db) for cross-cwd hash lookups."""
        try:
            return (Path.home() / ".tokenbouncer" / "state.db").resolve()
        except OSError:
            return None

    def record_cached_log(self, hash_id: str, log_path: str, command: str = "") -> None:
        """Upserts a cached log hash-to-path mapping locally and mirrors it to ~/.tokenbouncer/state.db."""
        clean_hash = hash_id.lstrip("#").lower()
        resolved_path = str(Path(log_path).resolve())
        now = time.time()
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO cached_logs (hash_id, log_path, command, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(hash_id) DO UPDATE SET
                    log_path = excluded.log_path,
                    command = excluded.command,
                    created_at = excluded.created_at
                """,
                (clean_hash, resolved_path, command, now),
            )

        # Mirror into global ~/.tokenbouncer/state.db so cold bouncer_peek("#<hash>") from cwd=~ resolves reliably
        global_db = self._global_index_db_path()
        if global_db is not None:
            try:
                current_db = Path(self.db_path).resolve()
                if current_db != global_db:
                    mirror_db = StateDB(db_path=str(global_db))
                    with mirror_db._get_connection() as gconn:
                        gconn.execute(
                            """
                            INSERT INTO cached_logs (hash_id, log_path, command, created_at)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(hash_id) DO UPDATE SET
                                log_path = excluded.log_path,
                                command = excluded.command,
                                created_at = excluded.created_at
                            """,
                            (clean_hash, resolved_path, command, now),
                        )
            except Exception as exc:
                logger.warning("Failed to mirror cached log #%s into global index %s: %s", clean_hash, global_db, exc)

    def get_cached_log_path(self, hash_id: str) -> Optional[str]:
        """Returns the recorded absolute log path for a hash_id, or None."""
        clean_hash = hash_id.lstrip("#").lower()
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT log_path FROM cached_logs WHERE hash_id = ?",
                (clean_hash,),
            ).fetchone()
            return row["log_path"] if row else None

    def reset_circuit_breaker(
        self,
        hash_id: Optional[str] = None,
        command: Optional[str] = None,
        session_id: Optional[str] = None,
        cwd: Optional[str] = None,
    ):
        """Resets strikes when bouncer_peek is called on that hash or manually reset."""
        clean_sid = session_id.strip() if session_id and session_id.strip() else None
        with self._get_connection(cwd=cwd) as conn:
            if hash_id:
                clean_hash = hash_id.lstrip("#").lower()
                if clean_sid is not None:
                    conn.execute(
                        "UPDATE circuit_breaker SET strikes = 0, same_error_strikes = 0, same_error_edits = 0 "
                        "WHERE LOWER(error_hash) = ? AND session_id = ?",
                        (clean_hash, clean_sid),
                    )
                else:
                    conn.execute(
                        "UPDATE circuit_breaker SET strikes = 0, same_error_strikes = 0, same_error_edits = 0 "
                        "WHERE LOWER(error_hash) = ?",
                        (clean_hash,),
                    )
            elif command:
                cmd_norm = self.normalize_command(command)
                if clean_sid is not None:
                    conn.execute(
                        "UPDATE circuit_breaker SET strikes = 0, same_error_strikes = 0, same_error_edits = 0 "
                        "WHERE cmd_normalized = ? AND session_id = ?",
                        (cmd_norm, clean_sid),
                    )
                else:
                    conn.execute(
                        "UPDATE circuit_breaker SET strikes = 0, same_error_strikes = 0, same_error_edits = 0 "
                        "WHERE cmd_normalized = ?",
                        (cmd_norm,),
                    )
            else:
                if clean_sid is not None:
                    conn.execute(
                        "UPDATE circuit_breaker SET strikes = 0, same_error_strikes = 0, same_error_edits = 0 "
                        "WHERE session_id = ?",
                        (clean_sid,),
                    )
                else:
                    conn.execute(
                        "UPDATE circuit_breaker SET strikes = 0, same_error_strikes = 0, same_error_edits = 0"
                    )

    # ==========================================
    # Session Telemetry
    # ==========================================
    def record_tool_turn(self, session_id: Optional[str] = None, estimated_tokens: int = 0) -> Tuple[int, int]:
        """
        Increments the tool turn count and adds estimated tokens for a session.
        Returns: (turn_count, total_estimated_tokens)
        """
        session_id = _resolve_session_id(session_id)
        now = time.time()
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT turn_count, estimated_tokens FROM session_telemetry WHERE session_id = ?",
                (session_id,)
            ).fetchone()

            if row:
                new_turns = row["turn_count"] + 1
                new_tokens = row["estimated_tokens"] + max(0, estimated_tokens)
                conn.execute(
                    """
                    UPDATE session_telemetry
                    SET turn_count = ?, estimated_tokens = ?, last_updated = ?
                    WHERE session_id = ?
                    """,
                    (new_turns, new_tokens, now, session_id)
                )
            else:
                new_turns = 1
                new_tokens = max(0, estimated_tokens)
                conn.execute(
                    """
                    INSERT INTO session_telemetry (session_id, turn_count, estimated_tokens, last_updated, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (session_id, new_turns, new_tokens, now, now)
                )
            return (new_turns, new_tokens)

    def record_execution_telemetry(
        self,
        command: str,
        exit_code: int,
        error_snippet: str = "",
        session_id: Optional[str] = None
    ):
        """Records last command execution status for pre-compact state extraction."""
        session_id = _resolve_session_id(session_id)
        now = time.time()
        snippet = (error_snippet or "")[:500]
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO session_telemetry (session_id, last_command, last_exit_code, last_error_snippet, last_updated)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    last_command = excluded.last_command,
                    last_exit_code = excluded.last_exit_code,
                    last_error_snippet = excluded.last_error_snippet,
                    last_updated = excluded.last_updated
                """,
                (session_id, command, exit_code, snippet, now)
            )

    def get_last_execution_state(self, session_id: Optional[str] = None) -> Dict[str, Any]:
        """Retrieves last command, exit code, and error snippet for session_state.md."""
        session_id = _resolve_session_id(session_id)
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT last_command, last_exit_code, last_error_snippet FROM session_telemetry WHERE session_id = ?",
                (session_id,)
            ).fetchone()
            if not row and session_id == "main":
                row = conn.execute(
                    "SELECT last_command, last_exit_code, last_error_snippet FROM session_telemetry ORDER BY last_updated DESC LIMIT 1"
                ).fetchone()
            if row:
                return dict(row)
            return {"last_command": "", "last_exit_code": 0, "last_error_snippet": ""}

    def get_session_stats(self, session_id: Optional[str] = None) -> Dict[str, Any]:
        """Returns turn count, estimated tokens, and hard stop flags for a session."""
        session_id = _resolve_session_id(session_id)
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT turn_count, estimated_tokens, hard_stop_tripped, hard_stop_released FROM session_telemetry WHERE session_id = ?",
                (session_id,)
            ).fetchone()
            if row:
                return dict(row)
            return {"turn_count": 0, "estimated_tokens": 0, "hard_stop_tripped": 0, "hard_stop_released": 0}

    def record_turn_and_check_guard(
        self,
        session_id: str,
        added_tokens: int,
        now_ts: Optional[float] = None,
        cwd: Optional[Union[str, Path]] = None,
    ) -> Optional[str]:
        """
        Records a turn in session_turns and evaluates pre-flight cache & marathon thread guards.
        Returns a warning string if one or more guards trigger, or None otherwise.
        Strictly fail-open on any error.
        """
        sid = session_id.strip() if isinstance(session_id, str) and session_id.strip() else _resolve_session_id(None)
        try:
            config_cwd = self._resolve_config_cwd(cwd)
            cfg = get_cache_guard_config(config_cwd)
            if not cfg["cache_guard_enabled"]:
                return None

            now = time.time() if now_ts is None else float(now_ts)
            delta_tokens = max(0, int(added_tokens))
            warnings = []

            with self._get_connection(cwd=cwd) as conn:
                row = conn.execute(
                    "SELECT turn_count, est_context_tokens, last_activity_ts, last_marathon_warned "
                    "FROM session_turns WHERE session_id = ?",
                    (sid,),
                ).fetchone()

                if row:
                    turn_count = int(row["turn_count"]) + 1
                    est_context_tokens = int(row["est_context_tokens"]) + delta_tokens
                    idle_seconds = max(0.0, now - float(row["last_activity_ts"]))
                    last_marathon_warned = int(row["last_marathon_warned"])
                else:
                    turn_count = 1
                    est_context_tokens = delta_tokens
                    idle_seconds = 0.0
                    last_marathon_warned = 0

                if (
                    idle_seconds > cfg["cache_ttl_seconds"]
                    and (
                        turn_count >= cfg["cache_cold_min_turns"]
                        or est_context_tokens >= cfg["cache_cold_min_tokens"]
                    )
                ):
                    idle_mins = max(1, int(round(idle_seconds / 60.0)))
                    k_tokens = max(1, int(round(est_context_tokens / 1000.0)))
                    warnings.append(
                        f"⏱️ [Cache Guard] Cache likely cold ({idle_mins}m idle on a "
                        f"{turn_count}-turn / ~{k_tokens}k-token thread). Starting a fresh chat "
                        f"or running /compact avoids paying full uncached input rates."
                    )

                if (
                    turn_count >= cfg["marathon_turn_limit"]
                    and (
                        last_marathon_warned == 0
                        or turn_count - last_marathon_warned >= 20
                    )
                ):
                    last_marathon_warned = turn_count
                    k_tokens = max(1, int(round(est_context_tokens / 1000.0)))
                    warnings.append(
                        f"🏃 [Thread Guard] Marathon session detected ({turn_count} turns / "
                        f"~{k_tokens}k est. tokens). Run /compact or start a fresh thread to "
                        f"keep context sharp and costs low."
                    )

                conn.execute(
                    """
                    INSERT INTO session_turns
                        (session_id, turn_count, est_context_tokens, last_activity_ts, last_marathon_warned)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        turn_count = excluded.turn_count,
                        est_context_tokens = excluded.est_context_tokens,
                        last_activity_ts = excluded.last_activity_ts,
                        last_marathon_warned = excluded.last_marathon_warned
                    """,
                    (sid, turn_count, est_context_tokens, now, last_marathon_warned),
                )

            return "\n".join(warnings) if warnings else None
        except Exception as exc:
            logger.warning("Cache/thread guard failed for session %s: %s", sid, exc)
            return None

    def get_session_turn_status(
        self,
        session_id: Optional[str] = None,
        now_ts: Optional[float] = None,
        cwd: Optional[Union[str, Path]] = None,
    ) -> Dict[str, Any]:
        """Return cache warm/cold status and turn/token telemetry from session_turns."""
        ttl = DEFAULT_CACHE_TTL_SECONDS
        try:
            cfg = get_cache_guard_config(self._resolve_config_cwd(cwd))
            ttl = cfg["cache_ttl_seconds"]
            now = time.time() if now_ts is None else float(now_ts)

            with self._get_connection(cwd=cwd) as conn:
                if session_id is not None:
                    row = conn.execute(
                        "SELECT session_id, turn_count, est_context_tokens, last_activity_ts "
                        "FROM session_turns WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT session_id, turn_count, est_context_tokens, last_activity_ts "
                        "FROM session_turns ORDER BY last_activity_ts DESC LIMIT 1"
                    ).fetchone()

            if row:
                idle_seconds = max(0.0, now - float(row["last_activity_ts"]))
                cache_status = "COLD" if idle_seconds > ttl else "WARM"
                return {
                    "session_id": row["session_id"],
                    "turn_count": int(row["turn_count"]),
                    "est_context_tokens": int(row["est_context_tokens"]),
                    "last_activity_ts": float(row["last_activity_ts"]),
                    "idle_seconds": idle_seconds,
                    "cache_status": cache_status,
                    "cache_ttl_seconds": ttl,
                }
        except Exception as exc:
            logger.warning("Failed to read session_turns status for %s: %s", session_id, exc)

        return {
            "session_id": session_id,
            "turn_count": 0,
            "est_context_tokens": 0,
            "last_activity_ts": 0.0,
            "idle_seconds": None,
            "cache_status": "COLD",
            "cache_ttl_seconds": ttl,
        }

    def reset_turn_count(self, session_id: Optional[str] = None):
        """
        Resets session turn counts, estimated tokens, and hard-stop flags.
        When session_id is None, resets ALL rows in session_telemetry and session_turns.
        """
        with self._get_connection() as conn:
            if session_id is not None:
                conn.execute(
                    "UPDATE session_telemetry SET turn_count = 0, estimated_tokens = 0, "
                    "hard_stop_tripped = 0, hard_stop_released = 0 WHERE session_id = ?",
                    (session_id,)
                )
                conn.execute(
                    "DELETE FROM session_turns WHERE session_id = ?",
                    (session_id,)
                )
            else:
                conn.execute(
                    "UPDATE session_telemetry SET turn_count = 0, estimated_tokens = 0, "
                    "hard_stop_tripped = 0, hard_stop_released = 0"
                )
                conn.execute("DELETE FROM session_turns")

    def reset_all(self) -> None:
        """Clears session reads, resets all circuit breakers, and resets all session turn counts."""
        self.clear_reads()
        self.reset_circuit_breaker()
        self.reset_turn_count(session_id=None)

    def record_poll(self, action: str = "status", min_interval: float = 15.0) -> Tuple[bool, float]:
        """
        Debounce Circuit Breaker: Detects if an action (e.g. status polling) is called
        repeatedly faster than min_interval seconds.
        Returns: (is_debounced: bool, sleep_needed: float)
        """
        now = time.time()
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT last_poll_ts, poll_count FROM poll_tracker WHERE action = ?",
                (action,)
            ).fetchone()

            if row:
                elapsed = now - row["last_poll_ts"]
                if elapsed < min_interval:
                    sleep_needed = min_interval - elapsed
                    conn.execute(
                        "UPDATE poll_tracker SET poll_count = poll_count + 1 WHERE action = ?",
                        (action,)
                    )
                    return (True, sleep_needed)
                else:
                    conn.execute(
                        "UPDATE poll_tracker SET last_poll_ts = ?, poll_count = 1 WHERE action = ?",
                        (now, action)
                    )
                    return (False, 0.0)
            else:
                conn.execute(
                    "INSERT INTO poll_tracker (action, last_poll_ts, poll_count) VALUES (?, ?, 1)",
                    (action, now)
                )
                return (False, 0.0)


GLOBAL_STATE_DB = StateDB()
