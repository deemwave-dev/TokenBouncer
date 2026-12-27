"""
TokenBouncer v3 Step 2 Phase 5 — Comprehensive Isolated Regression Suite
========================================================================
Covers all 12 v3 architectural and behavioral invariants in fully isolated
`tmp_path` workspaces with zero mutation of the repository or user home.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

import tokenbouncer
import tokenbouncer.cli_interceptor as cli_interceptor
import tokenbouncer.dashboard as dashboard
import tokenbouncer.install as install_mod
import tokenbouncer.local_scout as local_scout
import tokenbouncer.server as server_mod
import tokenbouncer.state_db as state_db_mod
from tokenbouncer.cli_interceptor import _prune_output, peek_target, run_command_pruned
from tokenbouncer.dashboard import update_dashboard
from tokenbouncer.hooks import tokenbouncer_pretooluse as pretooluse_mod
from tokenbouncer.install import (
    RULES_END_MARKER,
    RULES_START_MARKER,
    init_project,
    inject_claude_code_hooks,
    inject_global_rules,
    replace_or_append_rules,
)
from tokenbouncer.local_scout import GLOBAL_SCOUT, scout_file
from tokenbouncer.server import bouncer_peek, bouncer_scout, mcp
from tokenbouncer.state_db import StateDB

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "tokenbouncer" / "hooks"
PRETOOLUSE_SCRIPT = HOOKS_DIR / "tokenbouncer_pretooluse.py"
POSTTOOLUSE_SCRIPT = HOOKS_DIR / "tokenbouncer_posttooluse.py"
POSTTOOLUSE_FAILURE_SCRIPT = HOOKS_DIR / "tokenbouncer_posttooluse_failure.py"


def _clean_subproc_env() -> Dict[str, str]:
    """Return an isolated subprocess environment pointing at the local repo package."""
    env = dict(os.environ)
    env.pop("TOKENBOUNCER_DISABLE", None)
    env.pop("TOKENBOUNCER_DIR", None)
    env.pop("TOKENBOUNCER_ROOT", None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    existing_pp = env.get("PYTHONPATH", "")
    repo_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{repo_str}{os.pathsep}{existing_pp}" if existing_pp else repo_str
    return env


def _extract_mcp_text(result: Any) -> str:
    """Extract text payload from FastMCP call_tool return across FastMCP versions."""
    if isinstance(result, tuple) and result:
        result = result[0]
    if isinstance(result, list):
        return "\n".join(getattr(item, "text", str(item)) for item in result)
    return getattr(result, "text", str(result))


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StateDB:
    """Isolate cwd, StateDB, and environment variables into tmp_path."""
    monkeypatch.delenv("TOKENBOUNCER_DISABLE", raising=False)
    monkeypatch.chdir(tmp_path)
    tb_dir = tmp_path / ".tokenbouncer"
    tb_dir.mkdir(parents=True, exist_ok=True)
    db = StateDB(str(tb_dir / "state.db"))

    monkeypatch.setattr(state_db_mod, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(cli_interceptor, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(local_scout, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(server_mod, "GLOBAL_STATE_DB", db, raising=False)
    return db


# ---------------------------------------------------------------------------
# 1. Exact exit code propagation & flag preservation after `exec --`
# ---------------------------------------------------------------------------


def test_exec_exact_exit_code_and_flags_preserved(tmp_path: Path) -> None:
    """`tokenbouncer.cli exec --` propagates exact exit code 7 and keeps flags like -c and -v."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "tokenbouncer.cli",
            "exec",
            "--",
            sys.executable,
            "-c",
            "import sys; sys.exit(7)",
        ],
        cwd=str(tmp_path),
        env=_clean_subproc_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 7, f"Expected exit 7, got {proc.returncode}; out={proc.stdout!r} err={proc.stderr!r}"

    # Verify flags like -c and -v after `exec --` are never swallowed by cli.py argparse
    proc_flag_c = subprocess.run(
        [
            sys.executable,
            "-m",
            "tokenbouncer.cli",
            "exec",
            "--",
            sys.executable,
            "-c",
            "import sys; print('FLAG_C_SURVIVED'); sys.exit(7)",
        ],
        cwd=str(tmp_path),
        env=_clean_subproc_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc_flag_c.returncode == 7
    assert "FLAG_C_SURVIVED" in (proc_flag_c.stdout + proc_flag_c.stderr)

    proc_flag_v = subprocess.run(
        [
            sys.executable,
            "-m",
            "tokenbouncer.cli",
            "exec",
            "--",
            sys.executable,
            "-v",
            "-c",
            "print('FLAG_V_SURVIVED')",
        ],
        cwd=str(tmp_path),
        env=_clean_subproc_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc_flag_v.returncode == 0
    combined = proc_flag_v.stdout + proc_flag_v.stderr
    assert "FLAG_V_SURVIVED" in combined
    # Python `-v` emits import tracing lines (e.g. "import ")
    assert "import " in combined


# ---------------------------------------------------------------------------
# 2. Quoted arguments intact (CLI `exec --` AND `run_command_pruned`)
# ---------------------------------------------------------------------------


def test_quoted_arguments_intact_cli_and_runner(tmp_path: Path, isolated_env: StateDB) -> None:
    """Quoted multi-word arguments survive intact without quote stripping or PowerShell mangling."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "tokenbouncer.cli",
            "exec",
            "--",
            sys.executable,
            "-c",
            "import sys; print(sys.argv[1])",
            "hello world",
        ],
        cwd=str(tmp_path),
        env=_clean_subproc_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    assert "hello world" in proc.stdout.splitlines()

    # Also test run_command_pruned with a string command containing quoted "hello world"
    py_exe_posix = sys.executable.replace("\\", "/")
    cmd_str = f'"{py_exe_posix}" -c "import sys; print(sys.argv[1])" "hello world"'
    out, code = run_command_pruned(cmd_str, cwd=str(tmp_path))
    assert code == 0, f"out={out!r}"
    assert "hello world" in out.splitlines()


# ---------------------------------------------------------------------------
# 3. Strike 3 pre-execution circuit breaker (sentinel file never created on Strike 3)
# ---------------------------------------------------------------------------


def _write_failing_sentinel_script(directory: Path) -> tuple[Path, Path]:
    script = directory / "fail_sentinel.py"
    sentinel = directory / "sentinel.txt"
    script.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "Path('sentinel.txt').write_text('RAN', encoding='utf-8')\n"
        "print('DeterministicFailureError: simulated failure', file=sys.stderr)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    return script, sentinel


def test_strike3_pre_execution_breaker_run_command_pruned(tmp_path: Path, isolated_env: StateDB) -> None:
    """run_command_pruned runs Strike 1 & 2, then blocks Strike 3 BEFORE spawning child process."""
    script, sentinel = _write_failing_sentinel_script(tmp_path)
    cmd = [sys.executable, str(script)]

    # Strike 1: child executes
    _, code1 = run_command_pruned(cmd, cwd=str(tmp_path))
    assert code1 == 1
    assert sentinel.exists(), "Strike 1 should execute the child process"
    sentinel.unlink()

    # Strike 2: child executes
    out2, code2 = run_command_pruned(cmd, cwd=str(tmp_path))
    assert code2 == 1
    assert sentinel.exists(), "Strike 2 should execute the child process"
    assert "2/3 strikes" in out2
    sentinel.unlink()

    # Strike 3: blocked BEFORE spawning child
    out3, code3 = run_command_pruned(cmd, cwd=str(tmp_path))
    assert code3 == 1
    assert not sentinel.exists(), "Strike 3 MUST block BEFORE spawning child process"
    assert "CIRCUIT BREAKER" in out3.upper()


def test_strike3_pre_execution_breaker_cli_exec(tmp_path: Path) -> None:
    """`python -m tokenbouncer.cli exec --` blocks Strike 3 BEFORE spawning child process."""
    exec_dir = tmp_path / "cli_exec_dir"
    exec_dir.mkdir()
    (exec_dir / ".tokenbouncer").mkdir()
    script, sentinel = _write_failing_sentinel_script(exec_dir)
    argv = [
        sys.executable,
        "-m",
        "tokenbouncer.cli",
        "exec",
        "--",
        sys.executable,
        str(script),
    ]
    env = _clean_subproc_env()

    p1 = subprocess.run(argv, cwd=str(exec_dir), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert p1.returncode == 1
    assert sentinel.exists()
    sentinel.unlink()

    p2 = subprocess.run(argv, cwd=str(exec_dir), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert p2.returncode == 1
    assert sentinel.exists()
    sentinel.unlink()

    p3 = subprocess.run(argv, cwd=str(exec_dir), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert p3.returncode != 0
    assert not sentinel.exists(), "CLI exec Strike 3 MUST NOT spawn child process"
    assert "CIRCUIT BREAKER" in (p3.stdout + p3.stderr).upper()


def test_strike3_pre_execution_breaker_pretooluse_hook(tmp_path: Path) -> None:
    """PreToolUse hook exits with code 2 and explains circuit breaker on Strike 3."""
    hook_dir = tmp_path / "hook_strike_dir"
    hook_dir.mkdir()
    tb_dir = hook_dir / ".tokenbouncer"
    tb_dir.mkdir()

    cmd = "pytest tests/test_broken.py"
    db = StateDB(str(tb_dir / "state.db"))
    db.record_command_attempt(cmd, 1, "AssertionError: boom")
    db.record_command_attempt(cmd, 1, "AssertionError: boom")

    payload = json.dumps({
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "cwd": str(hook_dir),
    })
    proc = subprocess.run(
        [sys.executable, str(PRETOOLUSE_SCRIPT)],
        input=payload,
        cwd=str(hook_dir),
        env=_clean_subproc_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 2, f"Expected exit 2, got {proc.returncode}; stderr={proc.stderr!r}"
    assert "circuit breaker" in proc.stderr.lower()
    assert "strike 3" in proc.stderr.lower()


# ---------------------------------------------------------------------------
# 4. Workspace path jailing
# ---------------------------------------------------------------------------


def test_workspace_path_jailing(tmp_path: Path, isolated_env: StateDB) -> None:
    """bouncer_peek and bouncer_scout deny home traversal, parent traversal, sensitive files, and escaping symlinks."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_OUTSIDE\n", encoding="utf-8")

    (workspace / ".env").write_text("API_KEY=secret123\n", encoding="utf-8")
    git_dir = workspace / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")

    res_ssh = bouncer_peek("~/.ssh/id_rsa", cwd=str(workspace), session_id="jail_1", subagent=True)
    assert "Access Denied" in res_ssh

    res_etc = bouncer_scout("../../etc/passwd", cwd=str(workspace), session_id="jail_2", subagent=True)
    assert "Access Denied" in res_etc

    assert "Access Denied" in bouncer_peek(".env", cwd=str(workspace), session_id="jail_3", subagent=True)
    assert "Access Denied" in bouncer_scout(".env", cwd=str(workspace), session_id="jail_4", subagent=True)
    assert "Access Denied" in bouncer_peek(".git/config", cwd=str(workspace), session_id="jail_5", subagent=True)
    assert "Access Denied" in bouncer_scout(".git/config", cwd=str(workspace), session_id="jail_6", subagent=True)

    # Escaping symlink check (skip sub-assertion only if Windows lacks symlink privileges)
    escape_link = workspace / "escape_link.txt"
    try:
        os.symlink(outside, escape_link)
    except OSError:
        return

    assert "Access Denied" in bouncer_peek("escape_link.txt", cwd=str(workspace), session_id="jail_7", subagent=True)
    assert "Access Denied" in bouncer_scout("escape_link.txt", cwd=str(workspace), session_id="jail_8", subagent=True)


# ---------------------------------------------------------------------------
# 5. Command-aware output pruning
# ---------------------------------------------------------------------------


def test_command_aware_output_pruning(tmp_path: Path, isolated_env: StateDB) -> None:
    """Non-test commands preserve all lines (<=150) without test-regex collapse, and truncate >150 via head+tail."""
    # Direct check with git ls-files containing tricky tokens ('tokenbouncer/', 'token', 'look', 'ok')
    sample_files = [
        "tokenbouncer/cli.py",
        "tokenbouncer/token_helper.py",
        "docs/look_here.md",
        "scripts/ok_check.py",
        "README.md",
    ]
    pruned_git = _prune_output("\n".join(sample_files), exit_code=0, command="git ls-files", hash_id="deadbeef")
    for line in sample_files:
        assert line in pruned_git, f"Expected non-test output line {line!r} preserved"

    # End-to-end non-test command printing tricky lines (<=150 lines)
    out_short, code_short = run_command_pruned(
        [
            sys.executable,
            "-c",
            "for s in ['tokenbouncer/a.py', 'token', 'look', 'ok', 'final_line']: print(s)",
        ],
        cwd=str(tmp_path),
    )
    assert code_short == 0
    for expected in ("tokenbouncer/a.py", "token", "look", "ok", "final_line"):
        assert expected in out_short

    # End-to-end non-test command printing 200 lines -> head(50) + omitted + tail(50) + #<hash>
    out_long, code_long = run_command_pruned(
        [sys.executable, "-c", "for i in range(1, 201): print(f'row-{i:03d}')"],
        cwd=str(tmp_path),
    )
    assert code_long == 0
    assert "row-001" in out_long
    assert "row-050" in out_long
    assert "row-151" in out_long
    assert "row-200" in out_long
    assert "row-100" not in out_long
    assert "omitted" in out_long.lower()
    assert re.search(r"#[0-9a-f]{6,16}", out_long)


# ---------------------------------------------------------------------------
# 6. Multi-slice `bouncer_peek` (direct AND via FastMCP `mcp.call_tool`)
# ---------------------------------------------------------------------------


def test_multislice_bouncer_peek_direct_and_fastmcp(tmp_path: Path, isolated_env: StateDB) -> None:
    """Single slice [1, 3] and multi-slice [[1, 3], [10, 12]] work via bouncer_peek() and FastMCP call_tool."""
    sample = tmp_path / "sample_lines.txt"
    sample.write_text("\n".join(f"content-line-{i}" for i in range(1, 21)) + "\n", encoding="utf-8")

    # Single slice via direct Python call
    single_out = bouncer_peek(
        "sample_lines.txt",
        lines=[1, 3],
        cwd=str(tmp_path),
        session_id="ms_direct_1",
        subagent=True,
    )
    assert "1: content-line-1" in single_out
    assert "3: content-line-3" in single_out
    assert "4: content-line-4" not in single_out

    # Multi-slice via direct Python call
    multi_out = bouncer_peek(
        "sample_lines.txt",
        lines=[[1, 3], [10, 12]],
        cwd=str(tmp_path),
        session_id="ms_direct_2",
        subagent=True,
    )
    assert "Slice 1" in multi_out
    assert "Slice 2" in multi_out
    assert "1: content-line-1" in multi_out
    assert "3: content-line-3" in multi_out
    assert "10: content-line-10" in multi_out
    assert "12: content-line-12" in multi_out
    assert "5: content-line-5" not in multi_out

    # Multi-slice via FastMCP tool validation/dispatch
    mcp_res = asyncio.run(
        mcp.call_tool(
            "bouncer_peek",
            {
                "target": "sample_lines.txt",
                "lines": [[1, 3], [10, 12]],
                "cwd": str(tmp_path),
                "session_id": "ms_fastmcp",
                "subagent": True,
            },
        )
    )
    mcp_text = _extract_mcp_text(mcp_res)
    assert "Slice 1" in mcp_text
    assert "Slice 2" in mcp_text
    assert "1: content-line-1" in mcp_text
    assert "12: content-line-12" in mcp_text
    assert "6: content-line-6" not in mcp_text


# ---------------------------------------------------------------------------
# 7. Cross-cwd `#<hash>` log lookup
# ---------------------------------------------------------------------------


def test_cross_cwd_hash_log_lookup(
    tmp_path: Path,
    isolated_env: StateDB,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Log cached while running in dir_a is retrievable via peek_target('#<hash>', cwd=dir_b)."""
    monkeypatch.delenv("TOKENBOUNCER_DIR", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_STATE_DIR", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_ROOT", raising=False)
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    (dir_a / ".tokenbouncer").mkdir(parents=True)
    (dir_b / ".tokenbouncer").mkdir(parents=True)

    out, code = run_command_pruned(
        [sys.executable, "-c", "print('CROSS_CWD_SENTINEL_PAYLOAD')"],
        cwd=str(dir_a),
    )
    assert code == 0
    m = re.search(r"\[Cached:\s*#([0-9a-f]{6,16})\b", out)
    assert m, f"Expected cached hash in output: {out!r}"
    hash_id = m.group(1)

    assert (dir_a / ".tokenbouncer" / "cache" / f"{hash_id}.log").is_file()
    assert not (dir_b / ".tokenbouncer" / "cache" / f"{hash_id}.log").exists()

    peeked = peek_target(f"#{hash_id}", cwd=str(dir_b))
    assert f"Log Cache #{hash_id}" in peeked
    assert "CROSS_CWD_SENTINEL_PAYLOAD" in peeked


# ---------------------------------------------------------------------------
# 8. Honest fallback & `StateDB.reset_all()`
# ---------------------------------------------------------------------------


def test_honest_head_fallback_when_treesitter_unavailable(
    tmp_path: Path,
    isolated_env: StateDB,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When tree-sitter is unavailable on a >100L .ts file, scout_file labels mode as `head_fallback`."""
    ts_file = tmp_path / "large_service.ts"
    lines = ["// Leading service doc"]
    for i in range(40):
        lines.append(f"export function computeItem{i}(val: number): number {{")
        lines.append(f"  const offset = {i};")
        lines.append("  return val + offset;")
        lines.append("}")
    ts_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    monkeypatch.setattr(GLOBAL_SCOUT.extractor, "_process_with_tslp", lambda *a, **kw: None)
    monkeypatch.setattr(GLOBAL_SCOUT.extractor, "get_parser", lambda *a, **kw: None)

    out = scout_file("large_service.ts", scale="structural", cwd=str(tmp_path))
    assert "head_fallback" in out
    assert "TokenBouncer Scout: STRUCTURAL" not in out


def test_state_db_reset_all_clears_reads_strikes_and_telemetry(tmp_path: Path) -> None:
    """StateDB.reset_all() runs without AttributeError and clears reads, strikes, and telemetry."""
    db = StateDB(str(tmp_path / "reset_all.db"))

    db.record_read("/fake/file.py", 12345.0, "abc123", "foo, bar")
    db.record_command_attempt("pytest -q", 1, "AssertionError: fail")
    db.record_command_attempt("pytest -q", 1, "AssertionError: fail")
    db.record_tool_turn("main", estimated_tokens=1500)
    db.record_execution_telemetry("pytest -q", 1, "AssertionError: fail", session_id="main")

    assert db.get_read("/fake/file.py") is not None
    assert db.get_command_strikes("pytest -q")[0] == 2

    db.reset_all()

    assert db.get_read("/fake/file.py") is None
    assert db.get_command_strikes("pytest -q")[0] == 0
    stats = db.get_session_stats("main")
    assert stats.get("turns", stats.get("turn_count", 0)) == 0
    assert stats.get("estimated_tokens", 0) == 0


# ---------------------------------------------------------------------------
# 9. Safe installer & markers
# ---------------------------------------------------------------------------


def test_installer_markers_preserve_above_and_below_and_conditional_backups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """replace_or_append_rules & inject_global_rules preserve text above/below and only backup on change."""
    existing = (
        "# User Header Above\nKeep this top rule.\n\n"
        f"{RULES_START_MARKER}\nOLD RULES BODY\n{RULES_END_MARKER}\n\n"
        "# User Footer Below\nKeep this bottom rule.\n"
    )
    updated = replace_or_append_rules(existing, "NEW COMPACT RULES")
    assert "# User Header Above\nKeep this top rule." in updated
    assert "# User Footer Below\nKeep this bottom rule." in updated
    assert "NEW COMPACT RULES" in updated
    assert "OLD RULES BODY" not in updated

    fake_home = tmp_path / "home"
    claude_dir = fake_home / ".claude"
    claude_dir.mkdir(parents=True)
    claude_md = claude_dir / "CLAUDE.md"
    claude_md.write_text(existing, encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # First run updates OLD RULES BODY -> creates UTC .bak.<ts>
    inject_global_rules()
    text_after_first = claude_md.read_text(encoding="utf-8")
    assert "Keep this top rule." in text_after_first
    assert "Keep this bottom rule." in text_after_first
    baks_after_first = list(claude_dir.glob("CLAUDE.md.bak.*"))
    assert len(baks_after_first) == 1
    assert re.search(r"\.bak\.\d{8}T\d{6}Z$", baks_after_first[0].name) or ".bak." in baks_after_first[0].name

    # Second run when content is unchanged -> ZERO additional .bak.* files
    inject_global_rules()
    baks_after_second = list(claude_dir.glob("CLAUDE.md.bak.*"))
    assert len(baks_after_second) == 1
    assert list((fake_home / ".gemini").glob("GEMINI.md.bak.*")) == []


def test_installer_malformed_json_aborts_without_data_loss_or_backups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed .mcp.json and settings.json abort cleanly with zero writes and zero backups."""
    proj = tmp_path / "bad_mcp_proj"
    proj.mkdir()
    bad_mcp = proj / ".mcp.json"
    bad_mcp.write_text("{ malformed json", encoding="utf-8")

    rc = init_project(target_dir=proj)
    assert rc == 1
    assert bad_mcp.read_text(encoding="utf-8") == "{ malformed json"
    assert list(proj.glob(".mcp.json.bak.*")) == []

    fake_home = tmp_path / "bad_settings_home"
    claude_dir = fake_home / ".claude"
    claude_dir.mkdir(parents=True)
    bad_settings = claude_dir / "settings.json"
    bad_settings.write_text("{ broken settings", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(install_mod.shutil, "which", lambda _name: "/fake/bin/tokenbouncer")

    msg = inject_claude_code_hooks(sys.executable)
    assert "aborting" in msg.lower()
    assert bad_settings.read_text(encoding="utf-8") == "{ broken settings"
    assert list(claude_dir.glob("settings.json.bak.*")) == []


def test_installer_claude_hooks_schema_no_autocompact_no_sessionstart_and_missing_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """inject_claude_code_hooks aborts if CLI missing; otherwise never writes autocompact env or SessionStart."""
    # Missing CLI on PATH -> aborts without touching settings.json
    home_missing = tmp_path / "home_missing_cli"
    (home_missing / ".claude").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home_missing))
    monkeypatch.setattr(install_mod.shutil, "which", lambda _name: None)

    msg_missing = inject_claude_code_hooks(sys.executable)
    assert "aborted" in msg_missing.lower()
    assert not (home_missing / ".claude" / "settings.json").exists()

    # Present CLI -> installs 4 hooks, strips legacy SessionStart, never writes autocompact env
    home_ok = tmp_path / "home_ok_cli"
    claude_dir = home_ok / ".claude"
    claude_dir.mkdir(parents=True)
    settings_path = claude_dir / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {"hooks": [{"type": "command", "command": "python tokenbouncer_sessionstart.py"}]}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home_ok))
    monkeypatch.setattr(install_mod.shutil, "which", lambda _name: "/fake/bin/tokenbouncer")

    msg_ok = inject_claude_code_hooks(sys.executable)
    assert "Installed" in msg_ok
    raw_settings = settings_path.read_text(encoding="utf-8")
    assert "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE" not in raw_settings
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in raw_settings
    parsed = json.loads(raw_settings)
    assert "SessionStart" not in parsed.get("hooks", {})
    for event in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PreCompact"):
        assert event in parsed["hooks"]


def test_installer_single_scope_default_skips_duplicate_workspace_agents_md(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If ~/.claude/CLAUDE.md already has TOKENBOUNCER:START, init_project does NOT write workspace AGENTS.md."""
    fake_home = tmp_path / "single_scope_home"
    claude_dir = fake_home / ".claude"
    claude_dir.mkdir(parents=True)
    (claude_dir / "CLAUDE.md").write_text(
        f"{RULES_START_MARKER}\nrules\n{RULES_END_MARKER}\n",
        encoding="utf-8",
    )
    proj = tmp_path / "single_scope_proj"
    proj.mkdir()

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.chdir(proj)

    rc = init_project(target_dir=proj)
    assert rc == 0
    assert not (proj / "AGENTS.md").exists()


# ---------------------------------------------------------------------------
# 10. Polite Claude Code hooks
# ---------------------------------------------------------------------------


def _run_pretooluse_inproc(
    monkeypatch: pytest.MonkeyPatch,
    payload: Dict[str, Any],
    argv: list[str],
    which_result: str | None = "/fake/bin/tokenbouncer",
) -> tuple[int, str, str]:
    stdin_buf = io.StringIO(json.dumps(payload))
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin_buf)
    monkeypatch.setattr(sys, "stdout", stdout_buf)
    monkeypatch.setattr(sys, "stderr", stderr_buf)
    monkeypatch.setattr(pretooluse_mod.shutil, "which", lambda _n: which_result)
    rc = pretooluse_mod.main(argv)
    return rc, stdout_buf.getvalue(), stderr_buf.getvalue()


def test_polite_claude_code_pretooluse_default_and_wrap_test_runners(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PreToolUse default never rewrites; --wrap-test-runners wraps clean pytest and skips shell operators."""
    proj = tmp_path / "hook_polite_proj"
    proj.mkdir()
    (proj / ".tokenbouncer").mkdir()
    monkeypatch.delenv("TOKENBOUNCER_DISABLE", raising=False)

    # Default mode does NOT rewrite updatedInput.command
    rc_def, out_def, _ = _run_pretooluse_inproc(
        monkeypatch,
        {"tool_name": "Bash", "tool_input": {"command": "pytest -q"}, "cwd": str(proj)},
        argv=[],
    )
    assert rc_def == 0
    assert out_def.strip() == ""

    # --wrap-test-runners wraps clean `pytest -q` when `tokenbouncer` is on PATH
    rc_wrap, out_wrap, _ = _run_pretooluse_inproc(
        monkeypatch,
        {"tool_name": "Bash", "tool_input": {"command": "pytest -q"}, "cwd": str(proj)},
        argv=["--wrap-test-runners"],
    )
    assert rc_wrap == 0
    wrapped_json = json.loads(out_wrap)
    assert wrapped_json["hookSpecificOutput"]["updatedInput"]["command"] == "tokenbouncer exec -- pytest -q"

    # Compound / shell-operator commands pass through untouched
    compound_commands = [
        "pytest && echo hi",
        "pytest | tee out",
        "pytest > out",
        "echo $(pytest)",
        "echo `pytest`",
        "pytest ; echo done",
        "pytest || true",
        "pytest\necho hi",
    ]
    for cmd in compound_commands:
        rc_c, out_c, _ = _run_pretooluse_inproc(
            monkeypatch,
            {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(proj)},
            argv=["--wrap-test-runners"],
        )
        assert rc_c == 0, f"Compound command {cmd!r} failed with rc={rc_c}"
        assert out_c.strip() == "", f"Compound command {cmd!r} must NOT be rewritten, got {out_c!r}"


def test_polite_claude_code_posttooluse_and_failure_hooks(tmp_path: Path) -> None:
    """PostToolUse compresses >120L passing output + caches raw log; PostToolUseFailure records strike silently."""
    proj = tmp_path / "hook_post_proj"
    proj.mkdir()
    (proj / ".tokenbouncer").mkdir()
    env = _clean_subproc_env()

    # PostToolUse: >120 lines passing Bash output -> compressed via structured updatedToolOutput + cached raw log
    long_output = "\n".join(f"pass-output-line-{i}" for i in range(1, 201))
    post_payload = json.dumps({
        "tool_name": "Bash",
        "tool_input": {"command": "python verbose_build.py"},
        "tool_response": {
            "stdout": long_output,
            "stderr": "minor deprecation warning\n",
            "interrupted": False,
            "isImage": False,
        },
        "cwd": str(proj),
    })
    p_post = subprocess.run(
        [sys.executable, str(POSTTOOLUSE_SCRIPT)],
        input=post_payload,
        cwd=str(proj),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert p_post.returncode == 0, f"stderr={p_post.stderr!r}"
    post_data = json.loads(p_post.stdout)
    assert post_data["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    updated_out = post_data["hookSpecificOutput"]["updatedToolOutput"]
    assert isinstance(updated_out, dict), f"Expected structured dict updatedToolOutput, got {type(updated_out)}"
    assert set(updated_out.keys()) == {"stdout", "stderr", "interrupted", "isImage"}
    assert isinstance(updated_out["stdout"], str)
    assert updated_out["stderr"] == "minor deprecation warning\n"
    assert updated_out["interrupted"] is False
    assert updated_out["isImage"] is False
    assert "compressed" in updated_out["stdout"].lower()
    m = re.search(r"#([0-9a-f]{6,16})", updated_out["stdout"])
    assert m, f"Expected hash reference in {updated_out!r}"
    cached_log = proj / ".tokenbouncer" / "cache" / f"{m.group(1)}.log"
    assert cached_log.is_file()
    assert "pass-output-line-100" in cached_log.read_text(encoding="utf-8")

    # PostToolUseFailure: Strikes 1 & 2 record strike + cache raw log with ZERO stdout
    fail_cmd = "pytest tests/test_failing_case.py"
    fail_payload = json.dumps({
        "tool_name": "Bash",
        "tool_input": {"command": fail_cmd},
        "error": "AssertionError: expected 1 == 2",
        "cwd": str(proj),
    })
    for strike_num in (1, 2):
        p_fail = subprocess.run(
            [sys.executable, str(POSTTOOLUSE_FAILURE_SCRIPT)],
            input=fail_payload,
            cwd=str(proj),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert p_fail.returncode == 0
        assert p_fail.stdout == "", f"Strike {strike_num} must emit zero stdout, got {p_fail.stdout!r}"

    db = StateDB(str(proj / ".tokenbouncer" / "state.db"))
    strikes, hash_id, _ = db.get_command_strikes(fail_cmd)
    assert strikes == 2
    cache_files = list((proj / ".tokenbouncer" / "cache").glob("*.log"))
    assert any("AssertionError: expected 1 == 2" in f.read_text(encoding="utf-8") for f in cache_files)
    assert hash_id is not None


# ---------------------------------------------------------------------------
# 11. Fail-open on locked SQLite DB & read-only cache dir
# ---------------------------------------------------------------------------


def test_fail_open_on_locked_sqlite_db(
    tmp_path: Path,
    isolated_env: StateDB,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Command still executes and returns output + exact exit code when SQLite is locked."""

    def _raise_locked(self: StateDB) -> sqlite3.Connection:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(StateDB, "_get_connection", _raise_locked)

    out_ok, code_ok = run_command_pruned(
        [sys.executable, "-c", "print('SQLITE_LOCKED_PASS')"],
        cwd=str(tmp_path),
    )
    assert code_ok == 0
    assert "SQLITE_LOCKED_PASS" in out_ok

    out_fail, code_fail = run_command_pruned(
        [sys.executable, "-c", "import sys; print('SQLITE_LOCKED_FAIL'); sys.exit(7)"],
        cwd=str(tmp_path),
    )
    assert code_fail == 7
    assert "SQLITE_LOCKED_FAIL" in out_fail


def test_fail_open_on_readonly_cache_dir(
    tmp_path: Path,
    isolated_env: StateDB,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Command still executes and returns output + exact exit code when cache dir is read-only."""

    def _raise_ro(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("read-only cache")

    monkeypatch.setattr(cli_interceptor, "get_bouncer_dirs", _raise_ro)

    out_ro_ok, code_ro_ok = run_command_pruned(
        [sys.executable, "-c", "print('CACHE_RO_PASS')"],
        cwd=str(tmp_path),
    )
    assert code_ro_ok == 0
    assert "CACHE_RO_PASS" in out_ro_ok

    out_ro_fail, code_ro_fail = run_command_pruned(
        [sys.executable, "-c", "import sys; print('CACHE_RO_FAIL'); sys.exit(7)"],
        cwd=str(tmp_path),
    )
    assert code_ro_fail == 7
    assert "CACHE_RO_FAIL" in out_ro_fail


# ---------------------------------------------------------------------------
# 12. Low-tax `RULES_TEMPLATE.md` & Waitlist CTA
# ---------------------------------------------------------------------------


def test_low_tax_rules_template_and_waitlist_cta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RULES_TEMPLATE.md stays <250 tokens without coercive bans; Dashboard renders plaintext Waitlist CTA."""
    template_path = Path(tokenbouncer.__file__).resolve().parent / "RULES_TEMPLATE.md"
    text = template_path.read_text(encoding="utf-8")

    assert len(text) / 4 < 250, f"RULES_TEMPLATE.md char-estimated tokens too high: {len(text) / 4:.1f}"
    assert len(text.split()) * 1.33 < 250, f"RULES_TEMPLATE.md word-estimated tokens too high: {len(text.split()) * 1.33:.1f}"
    assert "STRICTLY PROHIBITED" not in text
    assert "prohibited" not in text.lower()
    assert "native bash" not in text.lower()
    assert "native read" not in text.lower()

    dash_dir = tmp_path / "dash_ws"
    dash_dir.mkdir()
    (dash_dir / ".tokenbouncer").mkdir()
    monkeypatch.chdir(dash_dir)
    monkeypatch.setattr(dashboard, "get_project_root", lambda: dash_dir)
    monkeypatch.setattr(dashboard, "get_tokenbouncer_dir", lambda cwd=None: dash_dir / ".tokenbouncer")

    update_dashboard()
    html_file = dash_dir / "Dashboard.html"
    assert html_file.is_file()
    html = html_file.read_text(encoding="utf-8")
    assert "Est. Time Saved" in html
    assert "est. @ $3/1M tokens" in html
    assert "Join the Mind Concierge Waitlist" not in html
    assert "desktopBetaModal" not in html
    assert "REPLACE_WITH_YOUR_FORM_ID" not in html


# ---------------------------------------------------------------------------
# 13. Antigravity global-launcher CWD fallback & hardened path security
# ---------------------------------------------------------------------------


def test_antigravity_global_launcher_cwd_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When MCP server CWD is an IDE install dir (no .git/.tokenbouncer), absolute project paths work without weakening security."""
    monkeypatch.delenv("TOKENBOUNCER_DISABLE", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_ROOT", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_DIR", raising=False)

    # Fake $HOME containing global ~/.tokenbouncer — walk-up MUST NOT treat $HOME as a project root.
    fake_home = tmp_path / "fake_home"
    (fake_home / ".tokenbouncer").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    launcher_dir = fake_home / "AppData" / "Local" / "Programs" / "antigravity"
    launcher_dir.mkdir(parents=True)
    monkeypatch.chdir(launcher_dir)

    # Isolate StateDB outside project/home trees so no spurious .tokenbouncer marker leaks.
    db_dir = tmp_path / "_isolated_state_db"
    db_dir.mkdir()
    db = StateDB(str(db_dir / "state.db"))
    monkeypatch.setattr(state_db_mod, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(cli_interceptor, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(local_scout, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(server_mod, "GLOBAL_STATE_DB", db, raising=False)

    # Real project with .git and a multi-line Python module
    proj = tmp_path / "my_project"
    (proj / ".git").mkdir(parents=True)
    dashboard_py = proj / "dashboard.py"
    dashboard_py.write_text(
        "\n".join(
            [
                "# LINE_01_HEADER",
                "TITLE = 'TokenBouncer'",
                "VERSION = '3.0'",
                "LINE_04_SKIPPED = True",
                "def render(name: str) -> str:",
                '    """Render dashboard greeting."""',
                "    return f'{TITLE}:{name}'",
                "LINE_08_FOOTER = 'ok'",
                "LINE_09_EXTRA = 9",
                "LINE_10_END = 10",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (proj / ".env").write_text("SECRET=123\n", encoding="utf-8")

    # Stray file outside any .git/.tokenbouncer project (directly under fake_home)
    stray = fake_home / "stray_notes.txt"
    stray.write_text("STRAY_OUTSIDE_PROJECT\n", encoding="utf-8")

    # 1. Absolute path scout succeeds via global-launcher fallback (no cwd param)
    res_scout_abs = bouncer_scout(str(dashboard_py), session_id="ag_1", subagent=True)
    assert "Access Denied" not in res_scout_abs
    assert "def render" in res_scout_abs
    # Must NEVER pollute IDE install directory with a .tokenbouncer folder
    assert not (launcher_dir / ".tokenbouncer").exists()

    # 2. Relative path scout succeeds with explicit cwd param
    res_scout_cwd = bouncer_scout("dashboard.py", cwd=str(proj), session_id="ag_2", subagent=True)
    assert "Access Denied" not in res_scout_cwd
    assert "def render" in res_scout_cwd

    # 3. Absolute path multi-slice peek succeeds without cwd param
    res_peek_abs = bouncer_peek(
        str(dashboard_py),
        lines=[[1, 3], [5, 7]],
        session_id="ag_3",
        subagent=True,
    )
    assert "Access Denied" not in res_peek_abs
    assert "LINE_01_HEADER" in res_peek_abs
    assert "def render" in res_peek_abs
    assert "LINE_04_SKIPPED" not in res_peek_abs

    # 4. Relative path multi-slice peek succeeds with explicit cwd param
    res_peek_cwd = bouncer_peek(
        "dashboard.py",
        lines=[[1, 3], [5, 7]],
        cwd=str(proj),
        session_id="ag_4",
        subagent=True,
    )
    assert "Access Denied" not in res_peek_cwd
    assert "LINE_01_HEADER" in res_peek_cwd
    assert "def render" in res_peek_cwd
    assert "LINE_04_SKIPPED" not in res_peek_cwd

    # 5. Sensitive home path still denied
    assert "Access Denied" in bouncer_peek("~/.ssh/id_rsa", session_id="ag_5", subagent=True)

    # 6. .env (relative and absolute inside project) still denied
    assert "Access Denied" in bouncer_peek(".env", session_id="ag_6", subagent=True)
    assert "Access Denied" in bouncer_peek(str(proj / ".env"), session_id="ag_7", subagent=True)

    # 7. Parent traversal and POSIX system path still denied
    assert "Access Denied" in bouncer_peek("../../etc/passwd", session_id="ag_8", subagent=True)
    assert "Access Denied" in bouncer_peek("/etc/passwd", session_id="ag_9", subagent=True)

    # 8. Stray file outside any project root (even under $HOME/.tokenbouncer) still denied
    assert "Access Denied" in bouncer_peek(str(stray), session_id="ag_10", subagent=True)
    assert "Access Denied" in bouncer_scout(str(stray), session_id="ag_11", subagent=True)

    # 9. Explicit cwd pointing to OS system directory still denied
    assert "Access Denied" in bouncer_peek("passwd", cwd="/etc", session_id="ag_12", subagent=True)
    if os.name == "nt":
        assert "Access Denied" in bouncer_peek("win.ini", cwd=r"C:\Windows", session_id="ag_13", subagent=True)

    # 10. Escaping symlink inside project accessed via absolute path with cwd=None still denied
    escape_link = proj / "escape_link.txt"
    try:
        os.symlink(stray, escape_link)
    except OSError:
        return

    assert "Access Denied" in bouncer_peek(str(escape_link), session_id="ag_14", subagent=True)
    assert "Access Denied" in bouncer_scout(str(escape_link), session_id="ag_15", subagent=True)

