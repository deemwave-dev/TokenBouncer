"""
TokenBouncer v3.0.2 — Isolated Regression Suite
================================================
Covers all v3.0.2 fixes in fully isolated `tmp_path` workspaces:
1. Cross-process `cli stats` reads persisted `current_session` from disk,
   and `tokenbouncer reset` / server boot reset `current_session` while keeping lifetime stats.
2. `ensure_git_info_exclude()` runs via `get_tokenbouncer_dir()` even when
   `.tokenbouncer/` already exists from v3.0.0, guarded per process.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest

import tokenbouncer.config as config_mod
import tokenbouncer.meter as meter_mod
import tokenbouncer.server as server_mod
from tokenbouncer.config import (
    get_external_workspace_dir,
    get_tokenbouncer_dir,
    reset_session_project_root,
)
from tokenbouncer.meter import TokenMeter

REPO_ROOT = Path(__file__).resolve().parent.parent


def _clean_subproc_env(home_dir: Path) -> Dict[str, str]:
    """Return an isolated subprocess environment pointing at the local repo package."""
    env = dict(os.environ)
    env.pop("TOKENBOUNCER_DISABLE", None)
    env.pop("TOKENBOUNCER_DIR", None)
    env.pop("TOKENBOUNCER_ROOT", None)
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    existing_pp = env.get("PYTHONPATH", "")
    repo_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{repo_str}{os.pathsep}{existing_pp}" if existing_pp else repo_str
    return env


def test_cli_stats_reads_persisted_current_session_and_resets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Separate-process `cli stats` displays persisted `current_session` and `reset` zeroes it."""
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True)
    proj = tmp_path / "sample_proj"
    (proj / ".git").mkdir(parents=True)

    monkeypatch.delenv("TOKENBOUNCER_DISABLE", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_DIR", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    reset_session_project_root()

    meter = TokenMeter()
    meter.record(chars_in=40000, chars_out=10000, tool="bouncer_scout", target="app.py", cwd=proj)
    meter.record(chars_in=20000, chars_out=5000, tool="bouncer_run", target="pytest", cwd=proj)

    assert not (proj / ".tokenbouncer").exists(), "Non-opted-in repo must not receive unsolicited .tokenbouncer/"
    stats_file = get_external_workspace_dir(proj) / "stats.json"
    assert stats_file.is_file()
    disk_data = json.loads(stats_file.read_text(encoding="utf-8"))
    cs = disk_data.get("current_session")
    assert isinstance(cs, dict)
    assert cs["calls"] == 2
    assert cs["tokens_saved"] == (30000 + 15000) // 4
    assert cs["session_id"]
    assert cs["updated_at"]

    sub_env = _clean_subproc_env(fake_home)
    proc = subprocess.run(
        [sys.executable, "-m", "tokenbouncer.cli", "stats"],
        cwd=str(proj),
        env=sub_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, f"cli stats failed: {proc.stderr}"
    session_lines = [ln for ln in proc.stdout.splitlines() if "Session savings:" in ln]
    lifetime_lines = [ln for ln in proc.stdout.splitlines() if "Lifetime savings:" in ln]
    assert session_lines and lifetime_lines, proc.stdout
    assert "across 2 calls" in session_lines[0], session_lines[0]
    assert "~11,250 tokens prevented" in session_lines[0], session_lines[0]
    assert "across 2 calls" in lifetime_lines[0], lifetime_lines[0]

    reset_proc = subprocess.run(
        [sys.executable, "-m", "tokenbouncer.cli", "reset"],
        cwd=str(proj),
        env=sub_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert reset_proc.returncode == 0, f"cli reset failed: {reset_proc.stderr}"

    proc_after = subprocess.run(
        [sys.executable, "-m", "tokenbouncer.cli", "stats"],
        cwd=str(proj),
        env=sub_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc_after.returncode == 0, f"cli stats after reset failed: {proc_after.stderr}"
    session_after = [ln for ln in proc_after.stdout.splitlines() if "Session savings:" in ln][0]
    lifetime_after = [ln for ln in proc_after.stdout.splitlines() if "Lifetime savings:" in ln][0]
    assert "~0 tokens prevented across 0 calls" in session_after, session_after
    assert "~11,250 tokens prevented across 2 calls" in lifetime_after, lifetime_after

    # Also verify server boot reset clears current_session while keeping lifetime stats
    meter2 = TokenMeter()
    meter2.record(chars_in=8000, chars_out=4000, tool="bouncer_peek", target="app.py", cwd=proj)
    monkeypatch.setattr(meter_mod, "GLOBAL_METER", meter2)
    monkeypatch.chdir(proj)
    server_mod._reset_default_sessions_on_boot()

    disk_after_boot = json.loads(stats_file.read_text(encoding="utf-8"))
    assert disk_after_boot["current_session"]["calls"] == 0
    assert disk_after_boot["current_session"]["tokens_saved"] == 0
    assert disk_after_boot["calls"] == 3


def test_git_info_exclude_runs_for_preexisting_tokenbouncer_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-existing v3.0.0 `.tokenbouncer/` dir still gets excluded in `.git/info/exclude` once per process."""
    if shutil.which("git") is None:
        pytest.skip("git executable not available")

    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True)
    monkeypatch.delenv("TOKENBOUNCER_DIR", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    reset_session_project_root()
    config_mod._GIT_EXCLUDE_CHECKED_ROOTS.clear()

    repo = tmp_path / "legacy_repo"
    repo.mkdir()
    git_env = _clean_subproc_env(fake_home)
    subprocess.run(["git", "init"], cwd=str(repo), env=git_env, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")

    # Simulate a v3.0.0 repo that already has .tokenbouncer/ without .git/info/exclude entry
    legacy_tb = repo / ".tokenbouncer"
    legacy_tb.mkdir()
    (legacy_tb / "stats.json").write_text("{}", encoding="utf-8")

    exclude_file = repo / ".git" / "info" / "exclude"
    if exclude_file.exists():
        assert ".tokenbouncer" not in exclude_file.read_text(encoding="utf-8")

    calls = 0
    orig_ensure = config_mod.ensure_git_info_exclude

    def _counting_ensure(bouncer_dir: Path) -> bool:
        nonlocal calls
        calls += 1
        return orig_ensure(bouncer_dir)

    monkeypatch.setattr(config_mod, "ensure_git_info_exclude", _counting_ensure)

    resolved_1 = get_tokenbouncer_dir(str(repo))
    resolved_2 = get_tokenbouncer_dir(str(repo))
    assert resolved_1 == legacy_tb.resolve()
    assert resolved_2 == legacy_tb.resolve()
    assert calls == 1, f"Expected ensure_git_info_exclude to run once per process, got {calls}"

    exclude_lines = [ln.strip() for ln in exclude_file.read_text(encoding="utf-8").splitlines()]
    assert exclude_lines.count(".tokenbouncer/") == 1

    status_proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo),
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert ".tokenbouncer" not in status_proc.stdout, status_proc.stdout
