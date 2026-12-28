"""
TokenBouncer — Same-Error Thrash Guard Unit & End-to-End Regression Tests
==========================================================================
Verifies the zero-AI same-error thrash guard in `state_db.py` and
`cli_interceptor.py`:
1. StateDB cross-edit streak tracking (`same_error_strikes`, `same_error_edits`),
   jitter normalization, error-change reset, success reset, manual/peek reset,
   TTL expiry, session scoping, SQLite schema migration, and same-line-count
   git diff fingerprinting.
2. End-to-end git repo: editing the wrong file 5 times with the same error
   halts before Attempt 3, stays halted on Attempts 4 & 5, and resets on
   `bouncer_peek("#<hash>")`.
3. End-to-end git repo: normal "edit -> error changes -> fix -> pass" workflow
   executes all 5 attempts with zero false-positive blocks.
4. Flaky test non-regression: untouched repo failing once (Strike 1) is NOT
   blocked on Attempt 2 and clears state on pass.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest

import tokenbouncer.cli_interceptor as cli_interceptor
import tokenbouncer.local_scout as local_scout
import tokenbouncer.server as server_mod
import tokenbouncer.state_db as state_db_mod
from tokenbouncer.cli_interceptor import peek_target, run_command_pruned
from tokenbouncer.config import reset_session_project_root
from tokenbouncer.state_db import (
    STRIKE_TTL_SECONDS,
    StateDB,
    compute_working_tree_fingerprint,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _clean_subproc_env(home_dir: Path) -> Dict[str, str]:
    env = dict(os.environ)
    for key in ("TOKENBOUNCER_DISABLE", "TOKENBOUNCER_DIR", "TOKENBOUNCER_STATE_DIR", "TOKENBOUNCER_ROOT"):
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
        "TOKENBOUNCER_OBSIDIAN",
        "TOKENBOUNCER_OLLAMA",
        "TOKENBOUNCER_BAND",
        "TOKENBOUNCER_AUTO_UPDATE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    reset_session_project_root()
    return fake_home


def _bind_isolated_state_db(db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_db_mod, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(cli_interceptor, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(local_scout, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(server_mod, "GLOBAL_STATE_DB", db, raising=False)


def _init_temp_git_repo(repo: Path, env: Dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), env=env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), env=env, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), env=env, check=True)


# ---------------------------------------------------------------------------
# 1. StateDB Unit Tests & Schema Migration
# ---------------------------------------------------------------------------


def test_state_db_thrash_tracking_resets_ttl_and_session_scoping(tmp_path: Path) -> None:
    """StateDB tracks cross-edit same-error streaks, resets cleanly, respects TTL and session_id."""
    db = StateDB(str(tmp_path / "state.db"))
    cmd = "pytest tests/test_core.py"
    base_ts = 1_700_000_000.0

    err_jitter_1 = "2026-12-19T20:01:10Z [pid 1001] ValueError: bad config at 0x7ff00010 after 1.12s"
    err_jitter_2 = "2026-12-19T20:02:45Z [pid 2049] ValueError: bad config at 0x7ff0dead after 2.89s"
    err_different = "2026-12-19T20:03:00Z KeyError: missing 'timeout'"

    # Attempt 1 on wt1
    s1 = db.record_command_attempt_state(cmd, 1, err_jitter_1, session_id="sA", worktree_hash="wt1", now=base_ts)
    assert s1["strikes"] == 1
    assert s1["same_error_strikes"] == 1
    assert s1["same_error_edits"] == 0
    assert s1["tripped"] is False
    cb1 = db.get_circuit_breaker_state(cmd, session_id="sA", worktree_hash="wt2", now=base_ts + 5)
    assert cb1["should_block"] is False
    assert cb1["block_reason"] is None

    # Attempt 2 on wt2 with same normalized error (despite timestamp/PID/hex/duration jitter)
    s2 = db.record_command_attempt_state(cmd, 1, err_jitter_2, session_id="sA", worktree_hash="wt2", now=base_ts + 10)
    assert s2["strikes"] == 1
    assert s2["same_error_strikes"] == 2
    assert s2["same_error_edits"] == 1
    assert s2["error_hash"] == s1["error_hash"]
    assert s2["tripped"] is False

    # Pre-check before Attempt 3 on wt3 (genuinely new edit after 2 failures) MUST NOT block!
    cb2_new_edit = db.get_circuit_breaker_state(cmd, session_id="sA", worktree_hash="wt3", now=base_ts + 20)
    assert cb2_new_edit["should_block"] is False
    assert cb2_new_edit["block_reason"] is None
    assert cb2_new_edit["same_error_strikes"] == 2
    assert cb2_new_edit["same_error_edits"] == 1
    assert cb2_new_edit["strikes"] == 0
    assert cb2_new_edit["worktree_changed"] is True

    # Re-running on wt2 WITHOUT a new edit after 2 failures DOES block as repeat
    cb2_untouched = db.get_circuit_breaker_state(cmd, session_id="sA", worktree_hash="wt2", now=base_ts + 20)
    assert cb2_untouched["should_block"] is True
    assert cb2_untouched["block_reason"] == "repeat"

    # Attempt 3 on wt3 also fails with same normalized error (3 consecutive identical failures across 2 edits)
    s3 = db.record_command_attempt_state(cmd, 1, err_jitter_1, session_id="sA", worktree_hash="wt3", now=base_ts + 22)
    assert s3["same_error_strikes"] == 3
    assert s3["same_error_edits"] == 2
    assert s3["tripped"] is True

    # Pre-check before Attempt 4 on wt4 MUST block with reason "thrash"
    cb3 = db.get_circuit_breaker_state(cmd, session_id="sA", worktree_hash="wt4", now=base_ts + 24)
    assert cb3["should_block"] is True
    assert cb3["block_reason"] == "thrash"
    assert cb3["same_error_strikes"] == 3
    assert cb3["same_error_edits"] == 2
    assert cb3["strikes"] == 0
    assert cb3["worktree_changed"] is True
    assert cb3["hash_id"] == s1["error_hash"]

    # Backwards-compatible get_command_strikes still reports 0 when worktree changed
    legacy_strikes, _, _ = db.get_command_strikes(cmd, session_id="sA", worktree_hash="wt4", now=base_ts + 24)
    assert legacy_strikes == 0

    # Session scoping: another session is completely unaffected
    cb_other = db.get_circuit_breaker_state(cmd, session_id="sB", worktree_hash="wt4", now=base_ts + 24)
    assert cb_other["should_block"] is False
    assert cb_other["same_error_strikes"] == 0

    # TTL expiry: after STRIKE_TTL_SECONDS, breaker does not block
    cb_expired = db.get_circuit_breaker_state(
        cmd, session_id="sA", worktree_hash="wt4", now=base_ts + 22 + STRIKE_TTL_SECONDS + 1
    )
    assert cb_expired["should_block"] is False
    assert cb_expired["same_error_strikes"] == 0

    # Manual / peek reset by hash clears both strikes and thrash counters
    db.reset_circuit_breaker(hash_id=s1["error_hash"], session_id="sA")
    cb_after_reset = db.get_circuit_breaker_state(cmd, session_id="sA", worktree_hash="wt4", now=base_ts + 25)
    assert cb_after_reset["should_block"] is False
    assert cb_after_reset["same_error_strikes"] == 0
    assert cb_after_reset["same_error_edits"] == 0

    # Re-establish streak then change error -> resets to 1 / 0
    db.record_command_attempt_state(cmd, 1, err_jitter_1, session_id="sA", worktree_hash="wt10", now=base_ts + 30)
    db.record_command_attempt_state(cmd, 1, err_jitter_2, session_id="sA", worktree_hash="wt11", now=base_ts + 35)
    s_diff = db.record_command_attempt_state(cmd, 1, err_different, session_id="sA", worktree_hash="wt12", now=base_ts + 40)
    assert s_diff["strikes"] == 1
    assert s_diff["same_error_strikes"] == 1
    assert s_diff["same_error_edits"] == 0
    cb_diff = db.get_circuit_breaker_state(cmd, session_id="sA", worktree_hash="wt13", now=base_ts + 45)
    assert cb_diff["should_block"] is False

    # Exit code 0 clears row completely
    s_ok = db.record_command_attempt_state(cmd, 0, "1 passed", session_id="sA", worktree_hash="wt13", now=base_ts + 50)
    assert s_ok["strikes"] == 0
    assert s_ok["same_error_strikes"] == 0
    assert s_ok["same_error_edits"] == 0
    assert s_ok["tripped"] is False
    cb_ok = db.get_circuit_breaker_state(cmd, session_id="sA", worktree_hash="wt13", now=base_ts + 55)
    assert cb_ok["should_block"] is False
    assert cb_ok["same_error_strikes"] == 0


def test_state_db_migrates_legacy_circuit_breaker_schema(tmp_path: Path) -> None:
    """Opening StateDB on an older DB lacking thrash columns adds them and backfills same_error_strikes."""
    db_file = tmp_path / "legacy_state.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE circuit_breaker (
            session_id TEXT NOT NULL DEFAULT 'default',
            cmd_normalized TEXT NOT NULL,
            strikes INTEGER NOT NULL DEFAULT 0,
            error_hash TEXT NOT NULL DEFAULT '',
            error_signature TEXT NOT NULL DEFAULT '',
            worktree_hash TEXT NOT NULL DEFAULT '',
            last_seen REAL NOT NULL,
            PRIMARY KEY (session_id, cmd_normalized)
        );
        INSERT INTO circuit_breaker
            (session_id, cmd_normalized, strikes, error_hash, error_signature, worktree_hash, last_seen)
        VALUES
            ('legacy_s', 'pytest', 2, 'deadbeef', 'AssertionError: boom', 'wt_old', 1700000000.0);
        """
    )
    conn.commit()
    conn.close()

    # Initialize StateDB (triggers migration) and run a second init to confirm idempotency
    db = StateDB(str(db_file))
    state = db.get_circuit_breaker_state(
        "pytest", session_id="legacy_s", worktree_hash="wt_old", now=1700000010.0
    )
    assert state["strikes"] == 2
    assert state["same_error_strikes"] == 2
    assert state["same_error_edits"] == 0
    assert state["should_block"] is True
    assert state["block_reason"] == "repeat"

    # Re-open to verify idempotency and columns exist
    db2 = StateDB(str(db_file))
    with sqlite3.connect(str(db_file)) as verify_conn:
        cols = {row[1] for row in verify_conn.execute("PRAGMA table_info(circuit_breaker)").fetchall()}
    assert "same_error_strikes" in cols
    assert "same_error_edits" in cols
    state2 = db2.get_circuit_breaker_state(
        "pytest", session_id="legacy_s", worktree_hash="wt_new", now=1700000020.0
    )
    assert state2["should_block"] is False
    assert state2["same_error_strikes"] == 2
    assert state2["same_error_edits"] == 0


def test_working_tree_fingerprint_changes_on_same_line_count_edits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`git diff --no-ext-diff` produces distinct fingerprints even when line counts stay identical."""
    if shutil.which("git") is None:
        pytest.skip("git executable not available")

    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = tmp_path / "fp_repo"
    git_env = _clean_subproc_env(fake_home)
    _init_temp_git_repo(repo, git_env)

    target = repo / "config.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "config.py"], cwd=str(repo), env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), env=git_env, check=True, capture_output=True)

    fp_clean = compute_working_tree_fingerprint(str(repo))
    target.write_text("VALUE = 2\n", encoding="utf-8")
    fp_edit_1 = compute_working_tree_fingerprint(str(repo))
    target.write_text("VALUE = 3\n", encoding="utf-8")
    fp_edit_2 = compute_working_tree_fingerprint(str(repo))

    assert fp_clean and fp_edit_1 and fp_edit_2
    assert len({fp_clean, fp_edit_1, fp_edit_2}) == 3


# ---------------------------------------------------------------------------
# 2. End-to-End Git Repo: Edit Wrong File 5 Times -> Halts Before Attempt 3
# ---------------------------------------------------------------------------


def test_e2e_edit_wrong_file_five_times_halts_before_attempt_3_and_resets_on_peek(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Editing an unrelated file 5 times with the same normalized failure halts before Attempt 3."""
    if shutil.which("git") is None:
        pytest.skip("git executable not available")

    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = tmp_path / "thrash_repo"
    git_env = _clean_subproc_env(fake_home)
    _init_temp_git_repo(repo, git_env)

    wrong_file = repo / "wrong_file.py"
    wrong_file.write_text("UNRELATED = 0\n", encoding="utf-8")
    counter = repo / "runs.txt"
    fail_script = repo / "fail_task.py"
    fail_script.write_text(
        "import pathlib, sys\n"
        "p = pathlib.Path('runs.txt')\n"
        "n = int(p.read_text()) + 1 if p.exists() else 1\n"
        "p.write_text(str(n))\n"
        "print(\n"
        "    f'2026-12-19T20:{n:02d}:15Z [pid {1000 + n}] '\n"
        "    f'AssertionError: expected 42 at 0x7ff0000{n}a after {n}.25s',\n"
        "    file=sys.stderr,\n"
        ")\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "wrong_file.py", "fail_task.py"], cwd=str(repo), env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), env=git_env, check=True, capture_output=True)

    (repo / ".tokenbouncer").mkdir()
    db = StateDB(str(repo / ".tokenbouncer" / "state.db"))
    _bind_isolated_state_db(db, monkeypatch)

    cmd = [sys.executable, str(fail_script)]
    outputs = []
    rcs = []

    for attempt in range(1, 6):
        # Same-line-count edit to wrong_file.py before every attempt
        wrong_file.write_text(f"UNRELATED = {attempt}\n", encoding="utf-8")
        out, rc = run_command_pruned(cmd, cwd=str(repo), session_id="thrash_sess")
        outputs.append(out)
        rcs.append(rc)

        if attempt == 1:
            assert rc == 1
            assert int(counter.read_text()) == 1
            assert "CIRCUIT BREAKER TRIPPED" not in out
        elif attempt == 2:
            assert rc == 1
            assert int(counter.read_text()) == 2
            assert "Your edit did not change the error signature (2/3 thrash strikes)" in out
            assert "CIRCUIT BREAKER TRIPPED" not in out
        elif attempt == 3:
            # Attempt 3 runs because wt changed (could be a valid fix), then hits 3/3 thrash strikes
            assert rc == 1
            assert int(counter.read_text()) == 3
            assert "Your edits did not change the error signature (3/3 thrash strikes)" in out
            assert "CIRCUIT BREAKER TRIPPED" not in out
        else:
            # Attempts 4 and 5 must halt BEFORE spawning child process
            assert rc == 1
            assert int(counter.read_text()) == 3
            assert "CIRCUIT BREAKER TRIPPED: Same-error thrash blocked before Attempt 4" in out
            assert "Your edits did not change this failure" in out
            assert "bouncer_peek(" in out

    # Extract cached log hash from Attempt 4 halt output and peek it
    match = re.search(r'bouncer_peek\("#([0-9a-fA-F]{8})"\)', outputs[3])
    assert match is not None, f"Expected bouncer_peek hash pointer in:\n{outputs[3]}"
    hash_id = match.group(1)

    peek_out = peek_target(f"#{hash_id}", cwd=str(repo))
    assert "AssertionError: expected 42" in peek_out

    # After peeking cached error log, breaker resets and next run executes
    wrong_file.write_text("UNRELATED = 6\n", encoding="utf-8")
    out_after_peek, rc_after_peek = run_command_pruned(cmd, cwd=str(repo), session_id="thrash_sess")
    assert rc_after_peek == 1
    assert "CIRCUIT BREAKER TRIPPED" not in out_after_peek
    assert int(counter.read_text()) == 4


# ---------------------------------------------------------------------------
# 3. End-to-End Git Repo: Edit -> Error Changes -> Fix -> Pass (No False Block)
# ---------------------------------------------------------------------------


def test_e2e_progressing_edits_with_changing_errors_not_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Normal iterative debugging (error changes on each edit, then passes) is never falsely blocked."""
    if shutil.which("git") is None:
        pytest.skip("git executable not available")

    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = tmp_path / "progress_repo"
    git_env = _clean_subproc_env(fake_home)
    _init_temp_git_repo(repo, git_env)

    app_file = repo / "app.py"
    app_file.write_text("STAGE = 1\n", encoding="utf-8")
    counter = repo / "runs.txt"
    task_script = repo / "check_stage.py"
    task_script.write_text(
        "import pathlib, sys\n"
        "p = pathlib.Path('runs.txt')\n"
        "n = int(p.read_text()) + 1 if p.exists() else 1\n"
        "p.write_text(str(n))\n"
        "ns = {}\n"
        "exec(pathlib.Path('app.py').read_text(encoding='utf-8'), ns)\n"
        "stage = ns['STAGE']\n"
        "if stage < 5:\n"
        "    print(f'Stage{stage}Error: step {stage} still needs work', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "print('ALL CHECKS PASSED')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "app.py", "check_stage.py"], cwd=str(repo), env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), env=git_env, check=True, capture_output=True)

    (repo / ".tokenbouncer").mkdir()
    db = StateDB(str(repo / ".tokenbouncer" / "state.db"))
    _bind_isolated_state_db(db, monkeypatch)

    cmd = [sys.executable, str(task_script)]
    display_cmd = subprocess.list2cmdline(cmd)

    for stage in range(1, 6):
        app_file.write_text(f"STAGE = {stage}\n", encoding="utf-8")
        out, rc = run_command_pruned(cmd, cwd=str(repo), session_id="progress_sess")
        assert "CIRCUIT BREAKER TRIPPED" not in out
        if stage < 5:
            assert rc == 1
        else:
            assert rc == 0

    assert int(counter.read_text()) == 5
    final_state = db.get_circuit_breaker_state(display_cmd, session_id="progress_sess", cwd=str(repo))
    assert final_state["strikes"] == 0
    assert final_state["same_error_strikes"] == 0
    assert final_state["same_error_edits"] == 0
    assert final_state["should_block"] is False


# ---------------------------------------------------------------------------
# 4. Flaky Test Non-Regression: Single Untouched Failure -> Retry Allowed
# ---------------------------------------------------------------------------


def test_flaky_test_untouched_repo_allows_attempt_2_and_clears_on_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An untouched repo failing once (Strike 1) is NOT blocked on Attempt 2 and resets on pass."""
    if shutil.which("git") is None:
        pytest.skip("git executable not available")

    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = tmp_path / "flaky_repo"
    git_env = _clean_subproc_env(fake_home)
    _init_temp_git_repo(repo, git_env)

    counter = repo / "runs.txt"
    flaky_script = repo / "flaky_task.py"
    flaky_script.write_text(
        "import pathlib, sys\n"
        "p = pathlib.Path('runs.txt')\n"
        "n = int(p.read_text()) + 1 if p.exists() else 1\n"
        "p.write_text(str(n))\n"
        "if n == 1:\n"
        "    print('TimeoutError: transient network flake', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "print('OK on retry')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "flaky_task.py"], cwd=str(repo), env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), env=git_env, check=True, capture_output=True)

    (repo / ".tokenbouncer").mkdir()
    db = StateDB(str(repo / ".tokenbouncer" / "state.db"))
    _bind_isolated_state_db(db, monkeypatch)

    cmd = [sys.executable, str(flaky_script)]
    display_cmd = subprocess.list2cmdline(cmd)

    # Attempt 1 fails (Strike 1)
    out1, rc1 = run_command_pruned(cmd, cwd=str(repo), session_id="flaky_sess")
    assert rc1 == 1
    assert "CIRCUIT BREAKER TRIPPED" not in out1
    assert int(counter.read_text()) == 1

    state1 = db.get_circuit_breaker_state(display_cmd, session_id="flaky_sess", cwd=str(repo))
    assert state1["strikes"] == 1
    assert state1["same_error_strikes"] == 1
    assert state1["same_error_edits"] == 0
    assert state1["should_block"] is False

    # Attempt 2 on untouched repo is NOT blocked and passes
    out2, rc2 = run_command_pruned(cmd, cwd=str(repo), session_id="flaky_sess")
    assert rc2 == 0
    assert "CIRCUIT BREAKER TRIPPED" not in out2
    assert int(counter.read_text()) == 2

    state2 = db.get_circuit_breaker_state(display_cmd, session_id="flaky_sess", cwd=str(repo))
    assert state2["strikes"] == 0
    assert state2["same_error_strikes"] == 0
    assert state2["should_block"] is False
