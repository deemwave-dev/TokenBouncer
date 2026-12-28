"""
TokenBouncer v3.2.0 — Pre-Flight Cache & Thread Guard Regression Suite
======================================================================
Covers all v3.2.0 Cache Guard, Marathon Thread Guard, UserPromptSubmit hook,
Cross-IDE MCP piggyback, CLI stats cache warmth, and diagnostics invariants
in fully isolated `tmp_path` workspaces with zero mutation of the repository
or real user home.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Tuple

import pytest

import tokenbouncer
import tokenbouncer.diagnostics as diagnostics_mod
from tokenbouncer.cli_interceptor import run_command_pruned
from tokenbouncer.config import (
    DEFAULT_CACHE_COLD_MIN_TOKENS,
    DEFAULT_CACHE_COLD_MIN_TURNS,
    DEFAULT_CACHE_GUARD_ENABLED,
    DEFAULT_CACHE_TTL_SECONDS,
    DEFAULT_MARATHON_TURN_LIMIT,
    _parse_bool,
    _parse_int,
    get_cache_guard_config,
    get_external_workspace_dir,
    is_cache_guard_enabled,
    reset_session_project_root,
)
from tokenbouncer.server import bouncer_peek, bouncer_run, bouncer_scout, mcp
from tokenbouncer.state_db import StateDB

REPO_ROOT = Path(__file__).resolve().parent.parent
USERPROMPTSUBMIT_SCRIPT = REPO_ROOT / "tokenbouncer" / "hooks" / "tokenbouncer_userpromptsubmit.py"


def _clean_subproc_env(home_dir: Path) -> Dict[str, str]:
    env = dict(os.environ)
    for key in (
        "TOKENBOUNCER_DISABLE",
        "TOKENBOUNCER_DIR",
        "TOKENBOUNCER_STATE_DIR",
        "TOKENBOUNCER_ROOT",
        "TOKENBOUNCER_CACHE_GUARD_ENABLED",
        "TOKENBOUNCER_AUTO_UPDATE",
    ):
        env.pop(key, None)
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    return env


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    for key in (
        "TOKENBOUNCER_DISABLE",
        "TOKENBOUNCER_DIR",
        "TOKENBOUNCER_STATE_DIR",
        "TOKENBOUNCER_ROOT",
        "TOKENBOUNCER_CACHE_GUARD_ENABLED",
        "TOKENBOUNCER_OBSIDIAN_ENABLED",
        "TOKENBOUNCER_OLLAMA_ENABLED",
        "TOKENBOUNCER_BAND_ENABLED",
        "TOKENBOUNCER_AUTO_UPDATE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    reset_session_project_root()
    return fake_home


def _make_opted_in_repo(tmp_path: Path, name: str = "opted_in_repo") -> Path:
    repo = tmp_path / name
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / ".tokenbouncer").mkdir(parents=True, exist_ok=True)
    return repo


def _make_non_opted_in_repo(tmp_path: Path, name: str = "plain_repo") -> Path:
    repo = tmp_path / name
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    return repo


def _seed_session_turn(
    db_path: Path,
    session_id: str,
    turn_count: int,
    est_context_tokens: int,
    last_activity_ts: float,
    last_marathon_warned: int = 0,
) -> None:
    StateDB(db_path=str(db_path)).get_session_turn_status(session_id=session_id)
    conn = sqlite3.connect(str(db_path))
    try:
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
            (session_id, turn_count, est_context_tokens, last_activity_ts, last_marathon_warned),
        )
        conn.commit()
    finally:
        conn.close()


def _read_session_turn_row(db_path: Path, session_id: str) -> Tuple[int, int, float, int]:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT turn_count, est_context_tokens, last_activity_ts, last_marathon_warned "
            "FROM session_turns WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        assert row is not None, f"Missing session_turns row for {session_id}"
        return int(row[0]), int(row[1]), float(row[2]), int(row[3])
    finally:
        conn.close()


def _run_userpromptsubmit_hook(
    stdin_text: str,
    home_dir: Path,
    cwd: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(USERPROMPTSUBMIT_SCRIPT)],
        input=stdin_text,
        cwd=str(cwd),
        env=_clean_subproc_env(home_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )


# ---------------------------------------------------------------------------
# 0. Version check
# ---------------------------------------------------------------------------


def test_package_version_is_3_2_0() -> None:
    parsed = tuple(int(part) for part in tokenbouncer.__version__.split(".")[:3])
    assert parsed >= (3, 2, 0), f"Expected version >= 3.2.0, got {tokenbouncer.__version__}"


# ---------------------------------------------------------------------------
# 1. Config defaults & strict bool/int parsing
# ---------------------------------------------------------------------------


def test_cache_guard_config_defaults_and_override_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path)

    defaults = get_cache_guard_config(str(repo))
    assert defaults == {
        "cache_guard_enabled": True,
        "cache_ttl_seconds": 300,
        "cache_cold_min_turns": 15,
        "cache_cold_min_tokens": 35000,
        "marathon_turn_limit": 40,
    }
    assert defaults["cache_guard_enabled"] is DEFAULT_CACHE_GUARD_ENABLED
    assert defaults["cache_ttl_seconds"] == DEFAULT_CACHE_TTL_SECONDS
    assert defaults["cache_cold_min_turns"] == DEFAULT_CACHE_COLD_MIN_TURNS
    assert defaults["cache_cold_min_tokens"] == DEFAULT_CACHE_COLD_MIN_TOKENS
    assert defaults["marathon_turn_limit"] == DEFAULT_MARATHON_TURN_LIMIT

    # Global ~/.tokenbouncer/config.json sets custom baseline
    global_cfg = fake_home / ".tokenbouncer" / "config.json"
    global_cfg.parent.mkdir(parents=True, exist_ok=True)
    global_cfg.write_text(
        json.dumps(
            {
                "cache_guard_enabled": True,
                "cache_ttl_seconds": 600,
                "cache_cold_min_turns": 20,
                "cache_cold_min_tokens": 50000,
                "marathon_turn_limit": 50,
            }
        ),
        encoding="utf-8",
    )
    from_global = get_cache_guard_config(str(repo))
    assert from_global == {
        "cache_guard_enabled": True,
        "cache_ttl_seconds": 600,
        "cache_cold_min_turns": 20,
        "cache_cold_min_tokens": 50000,
        "marathon_turn_limit": 50,
    }

    # Project .tokenbouncer/config.json overrides selected keys over global config
    project_cfg = repo / ".tokenbouncer" / "config.json"
    project_cfg.write_text(
        json.dumps(
            {
                "cache_ttl_seconds": 180,
                "marathon_turn_limit": 25,
            }
        ),
        encoding="utf-8",
    )
    merged = get_cache_guard_config(str(repo))
    assert merged == {
        "cache_guard_enabled": True,
        "cache_ttl_seconds": 180,
        "cache_cold_min_turns": 20,
        "cache_cold_min_tokens": 50000,
        "marathon_turn_limit": 25,
    }


def test_cache_guard_config_strict_int_and_bool_parsing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path)

    # Direct unit assertions on _parse_int and _parse_bool
    for bad_int in (True, False, 3.14, "abc", 0, -10, None, []):
        assert _parse_int(bad_int, default=300, min_value=1) == 300
    assert _parse_int(45, default=300, min_value=1) == 45
    assert _parse_int("120", default=300, min_value=1) == 120

    assert _parse_bool("not-a-bool", default=True) is True
    assert _parse_bool("not-a-bool", default=False) is False
    assert _parse_bool("false", default=True) is False
    assert _parse_bool(False, default=True) is False

    # Config file with invalid int types and invalid bool string falls back cleanly
    project_cfg = repo / ".tokenbouncer" / "config.json"
    project_cfg.write_text(
        json.dumps(
            {
                "cache_guard_enabled": "maybe",
                "cache_ttl_seconds": True,
                "cache_cold_min_turns": 3.14,
                "cache_cold_min_tokens": "abc",
                "marathon_turn_limit": -10,
            }
        ),
        encoding="utf-8",
    )
    cfg = get_cache_guard_config(str(repo))
    assert cfg["cache_guard_enabled"] is True
    assert cfg["cache_ttl_seconds"] == 300
    assert cfg["cache_cold_min_turns"] == 15
    assert cfg["cache_cold_min_tokens"] == 35000
    assert cfg["marathon_turn_limit"] == 40

    # Zero and False also safely fall back for ints
    project_cfg.write_text(
        json.dumps(
            {
                "cache_ttl_seconds": False,
                "cache_cold_min_turns": 0,
            }
        ),
        encoding="utf-8",
    )
    cfg_zero = get_cache_guard_config(str(repo))
    assert cfg_zero["cache_ttl_seconds"] == 300
    assert cfg_zero["cache_cold_min_turns"] == 15

    # String "false" and literal False disable cache_guard_enabled
    for disable_val in ("false", False):
        project_cfg.write_text(json.dumps({"cache_guard_enabled": disable_val}), encoding="utf-8")
        assert is_cache_guard_enabled(str(repo)) is False

    # Env var overrides config file
    monkeypatch.setenv("TOKENBOUNCER_CACHE_GUARD_ENABLED", "1")
    assert is_cache_guard_enabled(str(repo)) is True
    monkeypatch.setenv("TOKENBOUNCER_CACHE_GUARD_ENABLED", "0")
    assert is_cache_guard_enabled(str(repo)) is False


# ---------------------------------------------------------------------------
# 2. StateDB session_turns schema & migration
# ---------------------------------------------------------------------------


def test_state_db_migrates_preexisting_db_without_session_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path)
    db_path = repo / ".tokenbouncer" / "state.db"

    # Create a legacy SQLite DB containing only an older table and NO session_turns
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE session_telemetry (session_id TEXT PRIMARY KEY, turn_count INTEGER DEFAULT 0)"
        )
        conn.commit()
    finally:
        conn.close()

    db = StateDB(db_path=str(db_path), cwd=str(repo))
    base_ts = 1_700_000_000.0
    for idx in range(5):
        warn = db.record_turn_and_check_guard(
            "legacy-sess",
            added_tokens=500,
            now_ts=base_ts + idx * 10.0,
            cwd=str(repo),
        )
        assert warn is None

    conn = sqlite3.connect(str(db_path))
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(session_turns)").fetchall()}
        assert {
            "session_id",
            "turn_count",
            "est_context_tokens",
            "last_activity_ts",
            "last_marathon_warned",
        }.issubset(cols)
    finally:
        conn.close()

    turn_count, est_tokens, _, last_marathon_warned = _read_session_turn_row(db_path, "legacy-sess")
    assert turn_count == 5
    assert est_tokens == 2500
    assert last_marathon_warned == 0


# ---------------------------------------------------------------------------
# 3. Cold-cache trigger
# ---------------------------------------------------------------------------


def test_cold_cache_trigger_conditions_and_disable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path)
    db = StateDB(db_path=str(repo / ".tokenbouncer" / "state.db"), cwd=str(repo))
    t0 = 1_700_010_000.0

    # (a) Idle > cache_ttl_seconds on short thread (turn_count < 15 AND est_tokens < 35000) -> None
    assert db.record_turn_and_check_guard("short-idle", 200, now_ts=t0, cwd=str(repo)) is None
    assert db.record_turn_and_check_guard("short-idle", 200, now_ts=t0 + 600.0, cwd=str(repo)) is None

    # (b) Warm thread (idle <= 300s) on long/heavy thread (>= 15 turns and >= 35k tokens) -> None
    for i in range(16):
        warn = db.record_turn_and_check_guard(
            "warm-heavy",
            3000,
            now_ts=t0 + i * 30.0,
            cwd=str(repo),
        )
        assert warn is None
    # Exact boundary idle == 300.0 is still warm (strictly > TTL required)
    assert (
        db.record_turn_and_check_guard("warm-heavy", 500, now_ts=t0 + 15 * 30.0 + 300.0, cwd=str(repo))
        is None
    )

    # (c) Idle > 300s AND turn_count >= 15 (even with low token estimate) -> cold-cache warning
    for i in range(14):
        assert db.record_turn_and_check_guard("cold-by-turns", 100, now_ts=t0 + i * 5.0, cwd=str(repo)) is None
    cold_turn_warn = db.record_turn_and_check_guard(
        "cold-by-turns",
        100,
        now_ts=t0 + 13 * 5.0 + 400.0,
        cwd=str(repo),
    )
    assert cold_turn_warn is not None
    assert "Cache Guard" in cold_turn_warn
    assert "/compact" in cold_turn_warn

    # (d) Idle > 300s AND est_context_tokens >= 35000 even with turn_count < 15 (3 turns of 15,000 tokens)
    assert db.record_turn_and_check_guard("cold-by-tokens", 15000, now_ts=t0, cwd=str(repo)) is None
    assert db.record_turn_and_check_guard("cold-by-tokens", 15000, now_ts=t0 + 20.0, cwd=str(repo)) is None
    cold_tok_warn = db.record_turn_and_check_guard(
        "cold-by-tokens",
        15000,
        now_ts=t0 + 20.0 + 420.0,
        cwd=str(repo),
    )
    assert cold_tok_warn is not None
    assert "Cache Guard" in cold_tok_warn
    assert "/compact" in cold_tok_warn

    # (e) Disabled via project config -> returns None even when cold & long
    (repo / ".tokenbouncer" / "config.json").write_text(
        json.dumps({"cache_guard_enabled": False}),
        encoding="utf-8",
    )
    disabled_warn = db.record_turn_and_check_guard(
        "cold-by-turns",
        5000,
        now_ts=t0 + 2000.0,
        cwd=str(repo),
    )
    assert disabled_warn is None


# ---------------------------------------------------------------------------
# 4. Marathon trigger cadence (40, 60, 80 — zero spam in between)
# ---------------------------------------------------------------------------


def test_marathon_trigger_cadence_40_60_80(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path)
    db = StateDB(db_path=str(repo / ".tokenbouncer" / "state.db"), cwd=str(repo))
    base_ts = 1_700_020_000.0

    fired_turns = []
    for turn in range(1, 81):
        warn = db.record_turn_and_check_guard(
            "marathon-sess",
            added_tokens=300,
            now_ts=base_ts + turn * 5.0,  # always warm (5s interval)
            cwd=str(repo),
        )
        if warn is not None:
            fired_turns.append((turn, warn))

    assert [t for t, _ in fired_turns] == [40, 60, 80]
    for turn_num, msg in fired_turns:
        assert "Thread Guard" in msg
        assert f"{turn_num} turns" in msg
        assert "/compact" in msg
        assert "fresh thread" in msg


# ---------------------------------------------------------------------------
# 5. Fail-open on DB errors + errors.log logging
# ---------------------------------------------------------------------------


def test_record_turn_fails_open_and_logs_to_errors_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path)
    corrupt_db_path = repo / ".tokenbouncer" / "state.db"
    corrupt_db_path.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_HEADER\x00\xff\xfe")

    db = StateDB(db_path=str(corrupt_db_path), cwd=str(repo))
    result = db.record_turn_and_check_guard("broken-sess", added_tokens=500, cwd=str(repo))
    assert result is None

    errors_log = fake_home / ".tokenbouncer" / "errors.log"
    assert errors_log.is_file()
    log_text = errors_log.read_text(encoding="utf-8")
    assert "Cache/thread guard failed for session broken-sess" in log_text


# ---------------------------------------------------------------------------
# 6. Subprocess tests of tokenbouncer/hooks/tokenbouncer_userpromptsubmit.py
# ---------------------------------------------------------------------------


def test_userpromptsubmit_hook_short_warm_thread_is_silent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path)

    payload = json.dumps({"session_id": "hook-warm", "prompt": "List tests", "cwd": str(repo)})
    proc = _run_userpromptsubmit_hook(payload, fake_home, repo)
    assert proc.returncode == 0
    assert proc.stdout.strip() == ""

    turn_count, _, _, _ = _read_session_turn_row(repo / ".tokenbouncer" / "state.db", "hook-warm")
    assert turn_count == 1


def test_userpromptsubmit_hook_cold_cache_nested_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path)
    db_path = repo / ".tokenbouncer" / "state.db"

    _seed_session_turn(
        db_path,
        session_id="hook-cold",
        turn_count=15,
        est_context_tokens=18000,
        last_activity_ts=time.time() - 900.0,
    )

    payload = json.dumps({"session_id": "hook-cold", "prompt": "Continue refactor", "cwd": str(repo)})
    proc = _run_userpromptsubmit_hook(payload, fake_home, repo)
    assert proc.returncode == 0
    assert proc.stdout.strip() != ""

    data = json.loads(proc.stdout)
    assert isinstance(data.get("systemMessage"), str) and data["systemMessage"].strip()
    assert "additionalContext" not in data  # strictly nested, NEVER top-level
    assert "hookSpecificOutput" in data
    assert data["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert data["hookSpecificOutput"]["additionalContext"] == data["systemMessage"]
    assert "Cache Guard" in data["systemMessage"]
    assert "/compact" in data["systemMessage"]


def test_userpromptsubmit_hook_marathon_alert_nested_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path)
    db_path = repo / ".tokenbouncer" / "state.db"

    _seed_session_turn(
        db_path,
        session_id="hook-marathon",
        turn_count=39,
        est_context_tokens=22000,
        last_activity_ts=time.time() - 5.0,
        last_marathon_warned=0,
    )

    payload = json.dumps({"session_id": "hook-marathon", "prompt": "One more tweak", "cwd": str(repo)})
    proc = _run_userpromptsubmit_hook(payload, fake_home, repo)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert "additionalContext" not in data
    assert data["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert data["hookSpecificOutput"]["additionalContext"] == data["systemMessage"]
    assert "Thread Guard" in data["systemMessage"]
    assert "40 turns" in data["systemMessage"]


def test_userpromptsubmit_hook_non_opted_in_repo_zero_disk_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = _isolate_home(tmp_path, monkeypatch)
    plain_repo = _make_non_opted_in_repo(tmp_path)
    before_entries = sorted(p.name for p in plain_repo.iterdir())

    payload = json.dumps({"session_id": "hook-plain", "prompt": "Check status", "cwd": str(plain_repo)})
    proc = _run_userpromptsubmit_hook(payload, fake_home, plain_repo)
    assert proc.returncode == 0
    assert proc.stdout.strip() == ""
    assert not (plain_repo / ".tokenbouncer").exists()
    assert sorted(p.name for p in plain_repo.iterdir()) == before_entries


def test_userpromptsubmit_hook_fail_open_on_corrupt_stdin_corrupt_db_and_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path)

    # 1. Corrupt stdin JSON -> exit 0, empty stdout
    proc_bad_json = _run_userpromptsubmit_hook("{not-valid-json", fake_home, repo)
    assert proc_bad_json.returncode == 0
    assert proc_bad_json.stdout.strip() == ""

    # 2. Corrupt SQLite DB -> exit 0, empty stdout
    db_path = repo / ".tokenbouncer" / "state.db"
    db_path.write_bytes(b"CORRUPT_BYTES_NOT_SQLITE" * 20)
    payload = json.dumps({"session_id": "hook-corrupt-db", "prompt": "Hello", "cwd": str(repo)})
    proc_corrupt_db = _run_userpromptsubmit_hook(payload, fake_home, repo)
    assert proc_corrupt_db.returncode == 0
    assert proc_corrupt_db.stdout.strip() == ""

    # 3. Disabled via project .tokenbouncer/config.json -> exit 0, empty stdout even on cold thread
    db_path.unlink()
    _seed_session_turn(
        db_path,
        session_id="hook-disabled",
        turn_count=20,
        est_context_tokens=50000,
        last_activity_ts=time.time() - 900.0,
    )
    (repo / ".tokenbouncer" / "config.json").write_text(
        json.dumps({"cache_guard_enabled": False}),
        encoding="utf-8",
    )
    payload_disabled = json.dumps({"session_id": "hook-disabled", "prompt": "Still going", "cwd": str(repo)})
    proc_disabled = _run_userpromptsubmit_hook(payload_disabled, fake_home, repo)
    assert proc_disabled.returncode == 0
    assert proc_disabled.stdout.strip() == ""


# ---------------------------------------------------------------------------
# 7. Cross-IDE MCP piggyback (server.py & cli_interceptor.py)
# ---------------------------------------------------------------------------


def test_mcp_tool_surface_remains_strictly_three_tools() -> None:
    tools = asyncio.run(mcp.list_tools())
    tool_names = {tool.name for tool in tools}
    assert tool_names == {"bouncer_run", "bouncer_scout", "bouncer_peek"}


def test_mcp_piggyback_opted_in_and_non_opted_in_and_no_double_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = _isolate_home(tmp_path, monkeypatch)

    # --- Opted-in repo ---
    opted_repo = _make_opted_in_repo(tmp_path, "mcp_opted")
    sample_py = opted_repo / "sample.py"
    sample_py.write_text(
        "def alpha(x: int) -> int:\n    return x + 1\n\ndef beta(y: int) -> int:\n    return y * 2\n",
        encoding="utf-8",
    )
    opted_db = opted_repo / ".tokenbouncer" / "state.db"

    # Seed cold-cache condition for scout
    _seed_session_turn(opted_db, "sess-scout", 15, 20000, time.time() - 600.0)
    scout_out = bouncer_scout("sample.py", scale="structural", cwd=str(opted_repo), session_id="sess-scout")
    assert "\n\n⏱️ [Cache Guard]" in scout_out
    assert _read_session_turn_row(opted_db, "sess-scout")[0] == 16

    # Seed cold-cache condition for peek
    _seed_session_turn(opted_db, "sess-peek", 15, 20000, time.time() - 600.0)
    peek_out = bouncer_peek("sample.py", lines=[1, 5], cwd=str(opted_repo), session_id="sess-peek")
    assert "\n\n⏱️ [Cache Guard]" in peek_out
    assert _read_session_turn_row(opted_db, "sess-peek")[0] == 16

    # Verify bouncer_run increments session_turns.turn_count by strictly 1 (no double-counting)
    _seed_session_turn(opted_db, "sess-run", 15, 20000, time.time() - 600.0)
    run_out = bouncer_run(
        f'"{sys.executable}" -c "print(\'ok-run\')"',
        cwd=str(opted_repo),
        session_id="sess-run",
    )
    assert "ok-run" in run_out
    assert "\n\n⏱️ [Cache Guard]" in run_out
    assert run_out.count("[Cache Guard]") == 1
    assert _read_session_turn_row(opted_db, "sess-run")[0] == 16

    # --- Non-opted-in repo uses external ~/.tokenbouncer/workspaces/<hash>/ ---
    plain_repo = _make_non_opted_in_repo(tmp_path, "mcp_plain")
    plain_py = plain_repo / "mod.py"
    plain_py.write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    ext_dir = get_external_workspace_dir(plain_repo)
    ext_db = ext_dir / "state.db"
    assert str(ext_dir).startswith(str(fake_home / ".tokenbouncer" / "workspaces"))

    _seed_session_turn(ext_db, "plain-scout", 39, 10000, time.time() - 5.0)
    plain_scout_out = bouncer_scout("mod.py", scale="structural", cwd=str(plain_repo), session_id="plain-scout")
    assert "\n\n🏃 [Thread Guard]" in plain_scout_out
    assert _read_session_turn_row(ext_db, "plain-scout")[0] == 40
    assert not (plain_repo / ".tokenbouncer").exists()

    _seed_session_turn(ext_db, "plain-peek", 15, 20000, time.time() - 600.0)
    plain_peek_out = bouncer_peek("mod.py", lines=[1, 2], cwd=str(plain_repo), session_id="plain-peek")
    assert "\n\n⏱️ [Cache Guard]" in plain_peek_out
    assert _read_session_turn_row(ext_db, "plain-peek")[0] == 16
    assert not (plain_repo / ".tokenbouncer").exists()

    _seed_session_turn(ext_db, "plain-run", 15, 20000, time.time() - 600.0)
    plain_run_out = bouncer_run(
        f'"{sys.executable}" -c "print(\'plain-ok\')"',
        cwd=str(plain_repo),
        session_id="plain-run",
    )
    assert "plain-ok" in plain_run_out
    assert "\n\n⏱️ [Cache Guard]" in plain_run_out
    assert _read_session_turn_row(ext_db, "plain-run")[0] == 16
    assert not (plain_repo / ".tokenbouncer").exists()


def test_cli_interceptor_direct_call_appends_cache_and_marathon_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path, "cli_direct_repo")
    db_path = repo / ".tokenbouncer" / "state.db"

    # Cold-cache trigger via direct run_command_pruned call
    _seed_session_turn(db_path, "direct-cold", 15, 25000, time.time() - 600.0)
    out_cold, rc_cold = run_command_pruned(
        [sys.executable, "-c", "print('hello-cold')"],
        cwd=str(repo),
        session_id="direct-cold",
    )
    assert rc_cold == 0
    assert "hello-cold" in out_cold
    assert "\n\n⏱️ [Cache Guard]" in out_cold
    assert _read_session_turn_row(db_path, "direct-cold")[0] == 16

    # Marathon trigger via direct run_command_pruned call
    _seed_session_turn(db_path, "direct-marathon", 39, 12000, time.time() - 5.0)
    out_mar, rc_mar = run_command_pruned(
        [sys.executable, "-c", "print('hello-marathon')"],
        cwd=str(repo),
        session_id="direct-marathon",
    )
    assert rc_mar == 0
    assert "hello-marathon" in out_mar
    assert "\n\n🏃 [Thread Guard]" in out_mar
    assert _read_session_turn_row(db_path, "direct-marathon")[0] == 40


# ---------------------------------------------------------------------------
# 8. CLI `stats` cache warmth & `diagnostics` checks
# ---------------------------------------------------------------------------


def test_cli_stats_displays_warm_and_cold_cache_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = _make_opted_in_repo(tmp_path, "stats_repo")
    db_path = repo / ".tokenbouncer" / "state.db"
    env = _clean_subproc_env(fake_home)

    # Recent activity -> WARM
    _seed_session_turn(db_path, "stats-sess", 12, 14500, time.time() - 15.0)
    proc_warm = subprocess.run(
        [sys.executable, "-m", "tokenbouncer.cli", "stats"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert proc_warm.returncode == 0
    assert "Session Cache Status: WARM" in proc_warm.stdout
    assert "Turns: 12" in proc_warm.stdout

    # Stale activity (idle > 300s TTL) -> COLD
    _seed_session_turn(db_path, "stats-sess", 18, 42000, time.time() - 600.0)
    proc_cold = subprocess.run(
        [sys.executable, "-m", "tokenbouncer.cli", "stats"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert proc_cold.returncode == 0
    assert "Session Cache Status: COLD" in proc_cold.stdout
    assert "Turns: 18" in proc_cold.stdout


def test_diagnostics_checks_require_userpromptsubmit_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = _isolate_home(tmp_path, monkeypatch)
    claude_dir = fake_home / ".claude"
    hooks_dir = claude_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    settings_file = claude_dir / "settings.json"

    # Missing UserPromptSubmit registration -> fails
    settings_file.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"matcher": "Bash", "hooks": []}],
                    "PreCompact": [{"matcher": "*", "hooks": []}],
                }
            }
        ),
        encoding="utf-8",
    )
    ok_reg_missing, msg_reg_missing = diagnostics_mod.check_hook_registrations()
    assert ok_reg_missing is False
    assert "UserPromptSubmit" in msg_reg_missing

    # Adding all 5 hook registrations -> passes
    settings_file.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"matcher": "Bash", "hooks": []}],
                    "PostToolUse": [{"matcher": "Bash", "hooks": []}],
                    "PostToolUseFailure": [{"matcher": "Bash", "hooks": []}],
                    "PreCompact": [{"matcher": "*", "hooks": []}],
                    "UserPromptSubmit": [{"matcher": "*", "hooks": []}],
                }
            }
        ),
        encoding="utf-8",
    )
    ok_reg_present, msg_reg_present = diagnostics_mod.check_hook_registrations()
    assert ok_reg_present is True
    assert "UserPromptSubmit" in msg_reg_present

    # Missing tokenbouncer_userpromptsubmit.py script -> fails
    (hooks_dir / "tokenbouncer_pretooluse.py").write_text("# stub\n", encoding="utf-8")
    (hooks_dir / "tokenbouncer_posttooluse.py").write_text("# stub\n", encoding="utf-8")
    (hooks_dir / "tokenbouncer_posttooluse_failure.py").write_text("# stub\n", encoding="utf-8")
    (hooks_dir / "tokenbouncer_precompact.py").write_text("# stub\n", encoding="utf-8")
    ok_scripts_missing, msg_scripts_missing = diagnostics_mod.check_hook_scripts()
    assert ok_scripts_missing is False
    assert "tokenbouncer_userpromptsubmit.py" in msg_scripts_missing

    # Adding tokenbouncer_userpromptsubmit.py script -> passes
    (hooks_dir / "tokenbouncer_userpromptsubmit.py").write_text("# stub\n", encoding="utf-8")
    ok_scripts_present, _ = diagnostics_mod.check_hook_scripts()
    assert ok_scripts_present is True
