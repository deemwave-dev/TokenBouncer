r"""
TokenBouncer v3.2.2 — Adversarial Red-Team Regression Suite
===========================================================
Covers all P1 & P2 findings from the external red-team audit under real
end-to-end execution (live subprocesses, real git repositories, real files):
1. MCP stdin isolation (`stdin=subprocess.DEVNULL`) so children never steal JSON-RPC frames.
2. Thrash Guard valid fix after 2 identical failures (Attempt 3 allowed on new edit; Attempt 4 blocked on 3rd failure).
3. Untracked (newly created) file content fingerprinting in `compute_working_tree_fingerprint`.
4. Claude Code `PreToolUse` hook enforcing Same-Error Thrash Guard.
5. Expanded secret denylist (`prod.env`, `*.env.*`, `.envrc`, `credentials.json`, `*.pem`, `*.key`, `secrets.yaml`, `.netrc`).
6. `bouncer_run` blocking `git diff --no-index` (and `git show HEAD:<secret>`, `-C ..`, direct file args) on denied files.
7. Windows shell operator & `.cmd`/`.bat` argument injection prevention (`&`, `&&`, `|`, `^`, `\&`, single quotes, batch args).
8. Pre-cache secret sanitization before writing `.tokenbouncer/cache/<hash>.log`, `latest.log`, or SQLite state.
9. Character/byte caps against 500 KB single-line minified outputs/files across pruner, peek, scout, and PostToolUse.
10. Zero lost logs on `TimeoutExpired` (sanitized partial stdout/stderr cached to `#<hash>` + strike recorded).
11. Pytest failure cause retention (`>`, `assert`, `E   ` lines, and core traceback frames).
12. Honest deduplicated per-file ROI math, conservative time-saved heuristic, and zero dead `uvx` references.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest

import tokenbouncer.cli_interceptor as cli_interceptor
import tokenbouncer.local_scout as local_scout_mod
import tokenbouncer.server as server_mod
import tokenbouncer.state_db as state_db_mod
from tokenbouncer import dashboard
from tokenbouncer.cli_interceptor import (
    MAX_PEEK_OUTPUT_BYTES,
    MAX_PRUNED_OUTPUT_BYTES,
    detect_shell_operator,
    peek_target,
    run_command_pruned,
)
from tokenbouncer.config import reset_session_project_root
from tokenbouncer.local_scout import scout_file
from tokenbouncer.meter import TokenMeter, calculate_est_time_saved_seconds
from tokenbouncer.state_db import StateDB, compute_working_tree_fingerprint

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "tokenbouncer" / "hooks"
PRETOOLUSE_HOOK = HOOKS_DIR / "tokenbouncer_pretooluse.py"
POSTTOOLUSE_HOOK = HOOKS_DIR / "tokenbouncer_posttooluse.py"
POSTTOOLUSE_FAILURE_HOOK = HOOKS_DIR / "tokenbouncer_posttooluse_failure.py"


def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    for key in (
        "TOKENBOUNCER_DISABLE",
        "TOKENBOUNCER_DIR",
        "TOKENBOUNCER_STATE_DIR",
        "TOKENBOUNCER_ROOT",
        "TOKENBOUNCER_GLOBAL_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("TOKENBOUNCER_GLOBAL_DIR", str(fake_home / ".tokenbouncer"))
    reset_session_project_root()
    return fake_home


def _subproc_env(fake_home: Path) -> Dict[str, str]:
    env = dict(os.environ)
    for key in ("TOKENBOUNCER_DISABLE", "TOKENBOUNCER_DIR", "TOKENBOUNCER_STATE_DIR", "TOKENBOUNCER_ROOT"):
        env.pop(key, None)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["TOKENBOUNCER_GLOBAL_DIR"] = str(fake_home / ".tokenbouncer")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    return env


def _bind_db(db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_db_mod, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(cli_interceptor, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(local_scout_mod, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(server_mod, "GLOBAL_STATE_DB", db, raising=False)


def _init_git_repo(repo: Path, env: Dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init"],
        cwd=str(repo),
        env=env,
        stdin=subprocess.DEVNULL,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "redteam@example.com"],
        cwd=str(repo),
        env=env,
        stdin=subprocess.DEVNULL,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "RedTeam"],
        cwd=str(repo),
        env=env,
        stdin=subprocess.DEVNULL,
        check=True,
    )


# ---------------------------------------------------------------------------
# 1. P1: MCP stdin Hijacking Isolation
# ---------------------------------------------------------------------------


def test_p1_stdin_isolation_child_cannot_steal_parent_jsonrpc_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Child command spawned by bouncer_run gets DEVNULL on stdin and cannot consume parent fd 0."""
    fake_home = _isolate_env(tmp_path, monkeypatch)
    proj = tmp_path / "stdin_proj"
    (proj / ".git").mkdir(parents=True)

    thief = proj / "steal_stdin.py"
    thief.write_text(
        "import os, sys\n"
        "data = os.read(0, 4096)\n"
        "print(f'STOLEN_LEN={len(data)}')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )

    # Run a real parent helper whose actual OS fd 0 contains unread MCP JSON-RPC data
    harness = tmp_path / "parent_mcp_harness.py"
    harness.write_text(
        "import os, sys\n"
        "from tokenbouncer.cli_interceptor import run_command_pruned\n"
        f"out, rc = run_command_pruned([sys.executable, {str(thief)!r}], cwd={str(proj)!r})\n"
        "remaining = os.read(0, 4096).decode('utf-8')\n"
        "assert rc == 0, out\n"
        "assert 'STOLEN_LEN=0' in out, out\n"
        "print('PARENT_REMAINING=' + remaining)\n",
        encoding="utf-8",
    )

    jsonrpc_frame = '{"jsonrpc":"2.0","id":42,"method":"tools/list"}'
    res = subprocess.run(
        [sys.executable, str(harness)],
        input=jsonrpc_frame,
        env=_subproc_env(fake_home),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res.returncode == 0, f"Harness failed: {res.stdout}\n{res.stderr}"
    assert f"PARENT_REMAINING={jsonrpc_frame}" in res.stdout


# ---------------------------------------------------------------------------
# 2. P1/P2: Thrash Guard — Valid Fix After 2 Failures + Untracked Files + PreToolUse
# ---------------------------------------------------------------------------


def test_p1_valid_fix_after_two_identical_failures_executes_and_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After 2 identical failures (1 initial + 1 wrong edit), a valid fix on Attempt 3 runs and passes."""
    if shutil.which("git") is None:
        pytest.skip("git executable unavailable")

    fake_home = _isolate_env(tmp_path, monkeypatch)
    env = _subproc_env(fake_home)
    repo = tmp_path / "fix_on_3_repo"
    _init_git_repo(repo, env)

    calc = repo / "calc.py"
    other = repo / "other.py"
    runner = repo / "verify.py"
    calc.write_text("def answer():\n    return 0\n", encoding="utf-8")
    other.write_text("NOTE = 'v1'\n", encoding="utf-8")
    runner.write_text(
        "import sys\n"
        "from calc import answer\n"
        "val = answer()\n"
        "if val != 42:\n"
        "    print('AssertionError: expected 42', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "print('1 passed in 0.01s')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(repo), env=env, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), env=env, check=True, capture_output=True)

    (repo / ".tokenbouncer").mkdir()
    db = StateDB(str(repo / ".tokenbouncer" / "state.db"))
    _bind_db(db, monkeypatch)

    # Pass -B so rapid same-second/same-size module edits never hit stale __pycache__/*.pyc
    cmd = [sys.executable, "-B", str(runner)]

    # Attempt 1: fails
    out1, rc1 = run_command_pruned(cmd, cwd=str(repo), session_id="s_fix")
    assert rc1 == 1
    assert "CIRCUIT BREAKER TRIPPED" not in out1

    # Edit 1 (wrong file): Attempt 2 still fails with identical normalized error
    other.write_text("NOTE = 'v2_wrong_fix'\n", encoding="utf-8")
    out2, rc2 = run_command_pruned(cmd, cwd=str(repo), session_id="s_fix")
    assert rc2 == 1
    assert "CIRCUIT BREAKER TRIPPED" not in out2

    # Edit 2 (VALID FIX on calc.py): Attempt 3 MUST NOT be blocked!
    calc.write_text("def answer():\n    return 42\n", encoding="utf-8")
    out3, rc3 = run_command_pruned(cmd, cwd=str(repo), session_id="s_fix")
    assert rc3 == 0, f"Valid fix on Attempt 3 was blocked or failed:\n{out3}"
    assert "CIRCUIT BREAKER TRIPPED" not in out3

    display_cmd = subprocess.list2cmdline(cmd)
    cb_after = db.get_circuit_breaker_state(display_cmd, session_id="s_fix", cwd=str(repo))
    assert cb_after["strikes"] == 0
    assert cb_after["same_error_strikes"] == 0
    assert cb_after["should_block"] is False


def test_p2_untracked_file_content_edits_update_fingerprint_and_unblock_fix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edits to brand-new untracked files (including inside new subdirs) update the working-tree fingerprint."""
    if shutil.which("git") is None:
        pytest.skip("git executable unavailable")

    fake_home = _isolate_env(tmp_path, monkeypatch)
    env = _subproc_env(fake_home)
    repo = tmp_path / "untracked_repo"
    _init_git_repo(repo, env)

    readme = repo / "README.md"
    readme.write_text("# Seed\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), env=env, check=True)
    subprocess.run(["git", "commit", "-m", "seed"], cwd=str(repo), env=env, check=True, capture_output=True)

    # Create untracked nested file (never staged)
    sub_dir = repo / "new_pkg"
    sub_dir.mkdir()
    untracked_mod = sub_dir / "feature.py"
    untracked_mod.write_text("RESULT = 10\n", encoding="utf-8")
    fp1 = compute_working_tree_fingerprint(str(repo))

    # Same byte length edit on untracked file MUST change fingerprint
    untracked_mod.write_text("RESULT = 20\n", encoding="utf-8")
    fp2 = compute_working_tree_fingerprint(str(repo))

    untracked_mod.write_text("RESULT = 42\n", encoding="utf-8")
    fp3 = compute_working_tree_fingerprint(str(repo))

    assert fp1 and fp2 and fp3
    assert len({fp1, fp2, fp3}) == 3

    # End-to-end: 2 failures while editing only an untracked file, followed by valid fix on Attempt 3
    (repo / ".tokenbouncer").mkdir()
    db = StateDB(str(repo / ".tokenbouncer" / "state.db"))
    _bind_db(db, monkeypatch)

    check_untracked = repo / "check_untracked.py"
    check_untracked.write_text(
        "import sys\n"
        "from new_pkg.feature import RESULT\n"
        "assert RESULT == 42, 'bad RESULT'\n",
        encoding="utf-8",
    )
    # Pass -B so rapid same-second 12-byte edits ('10' -> '20' -> '42') never load stale .pyc bytecode
    cmd = [sys.executable, "-B", str(check_untracked)]

    untracked_mod.write_text("RESULT = 10\n", encoding="utf-8")
    _, rc1 = run_command_pruned(cmd, cwd=str(repo), session_id="s_untracked")
    assert rc1 == 1

    untracked_mod.write_text("RESULT = 20\n", encoding="utf-8")
    _, rc2 = run_command_pruned(cmd, cwd=str(repo), session_id="s_untracked")
    assert rc2 == 1

    # Attempt 3 fixes the untracked file — would have been blocked by repeat breaker without untracked hashing!
    untracked_mod.write_text("RESULT = 42\n", encoding="utf-8")
    out3, rc3 = run_command_pruned(cmd, cwd=str(repo), session_id="s_untracked")
    assert rc3 == 0, f"Untracked file fix on Attempt 3 was falsely blocked:\n{out3}"
    assert "CIRCUIT BREAKER TRIPPED" not in out3


def test_p1_claude_code_pretooluse_hook_blocks_same_error_thrash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude Code PreToolUse hook allows Attempt 3 on a new edit and blocks Attempt 4 on 3-strike thrash."""
    if shutil.which("git") is None:
        pytest.skip("git executable unavailable")

    fake_home = _isolate_env(tmp_path, monkeypatch)
    env = _subproc_env(fake_home)
    repo = tmp_path / "hook_thrash_repo"
    _init_git_repo(repo, env)
    (repo / ".tokenbouncer").mkdir()

    src = repo / "mod.py"
    src.write_text("X = 0\n", encoding="utf-8")
    subprocess.run(["git", "add", "mod.py"], cwd=str(repo), env=env, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), env=env, check=True, capture_output=True)

    cmd_str = "pytest tests/test_mod.py"

    def _record_hook_failure(edit_val: int) -> None:
        src.write_text(f"X = {edit_val}\n", encoding="utf-8")
        fail_payload = {
            "toolName": "Bash",
            "toolInput": {"command": cmd_str},
            "cwd": str(repo),
            "session_id": "cc_sess",
            "stderr": f"2026-12-28T10:0{edit_val}:00Z AssertionError: expected True",
            "exit_code": 1,
        }
        r = subprocess.run(
            [sys.executable, str(POSTTOOLUSE_FAILURE_HOOK)],
            input=json.dumps(fail_payload),
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        assert r.returncode == 0

    def _run_pretooluse_check() -> subprocess.CompletedProcess:
        pre_payload = {
            "toolName": "Bash",
            "toolInput": {"command": cmd_str},
            "cwd": str(repo),
            "session_id": "cc_sess",
        }
        return subprocess.run(
            [sys.executable, str(PRETOOLUSE_HOOK)],
            input=json.dumps(pre_payload),
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )

    # Failure 1 (wt1) + Failure 2 (wt2)
    _record_hook_failure(1)
    _record_hook_failure(2)

    # New edit before Attempt 3 (wt3): PreToolUse MUST allow testing the new edit!
    src.write_text("X = 3\n", encoding="utf-8")
    pre_attempt_3 = _run_pretooluse_check()
    assert pre_attempt_3.returncode == 0, pre_attempt_3.stderr

    # Failure 3 on wt3 (3 consecutive identical errors across edits)
    _record_hook_failure(3)

    # Even after another blind edit (wt4), PreToolUse MUST block Attempt 4 with exit code 2!
    src.write_text("X = 4\n", encoding="utf-8")
    pre_attempt_4 = _run_pretooluse_check()
    assert pre_attempt_4.returncode == 2
    assert "Same-Error Thrash Guard" in pre_attempt_4.stderr
    assert "bouncer_peek(" in pre_attempt_4.stderr


# ---------------------------------------------------------------------------
# 3. P1: Secret Denylist, `git diff --no-index`, Pre-Cache Sanitization & Windows `&`
# ---------------------------------------------------------------------------


def test_p1_expanded_secret_denylist_blocks_peek_and_scout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prod.env, *.env.*, .envrc, credentials.json, *.pem, *.key, secrets.yaml/yml, .netrc are blocked."""
    _isolate_env(tmp_path, monkeypatch)
    proj = tmp_path / "secrets_proj"
    (proj / ".git").mkdir(parents=True)

    denied_files = [
        "prod.env",
        "config/staging.env",
        "app.env.local",
        ".env.production",
        ".envrc",
        "credentials.json",
        "certs/server.pem",
        "certs/tls.key",
        "secrets.yaml",
        "deploy/secrets.yml",
        ".netrc",
        "client_secret_web.json",
    ]
    canary = "SUPER_SENSITIVE_CANARY_4419"
    for rel in denied_files:
        fp = proj / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(f"DATA={canary}\n", encoding="utf-8")

    allowed_example = proj / ".env.example"
    allowed_example.write_text("EXAMPLE_VAR=placeholder\n", encoding="utf-8")
    normal_code = proj / "main.py"
    normal_code.write_text("def run():\n    return 1\n", encoding="utf-8")

    for rel in denied_files:
        peek_res = peek_target(rel, cwd=str(proj))
        assert "Access Denied" in peek_res, f"peek_target failed to block {rel}: {peek_res}"
        assert canary not in peek_res

        scout_res = scout_file(rel, cwd=str(proj))
        assert "Access Denied" in scout_res, f"scout_file failed to block {rel}: {scout_res}"
        assert canary not in scout_res

    # Directory & glob scout must never list any denied secret files
    dir_listing = scout_file(".", cwd=str(proj))
    for rel in denied_files:
        assert Path(rel).name not in dir_listing, f"Directory scout leaked secret filename {rel}"
    assert "main.py" in dir_listing
    assert "EXAMPLE_VAR=placeholder" in peek_target(".env.example", cwd=str(proj))


def test_p1_bouncer_run_blocks_git_diff_no_index_and_secret_cli_bypasses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`bouncer_run` blocks `git diff --no-index`, `git show HEAD:<secret>`, `-C ..`, and direct secret args."""
    if shutil.which("git") is None:
        pytest.skip("git executable unavailable")

    fake_home = _isolate_env(tmp_path, monkeypatch)
    env = _subproc_env(fake_home)
    repo = tmp_path / "git_bypass_repo"
    _init_git_repo(repo, env)

    canary = "CANARY_SECRET_DO_NOT_LEAK_7788"
    for fname in ("prod.env", "credentials.json", "server.pem", "secrets.yaml"):
        (repo / fname).write_text(f"VAL={canary}\n", encoding="utf-8")
    outside_file = tmp_path / "outside_secret.txt"
    outside_file.write_text(canary, encoding="utf-8")

    (repo / "README.md").write_text("safe\n", encoding="utf-8")
    reader = repo / "dump.py"
    reader.write_text(
        "import pathlib, sys\n"
        "print(pathlib.Path(sys.argv[1]).read_text())\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "README.md", "server.pem"], cwd=str(repo), env=env, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), env=env, check=True, capture_output=True)

    null_dev = "NUL" if os.name == "nt" else "/dev/null"
    attack_commands = [
        f"git diff --no-index {null_dev} prod.env",
        f"git diff --no-index {null_dev} credentials.json",
        f"git diff --no-index -- {null_dev} secrets.yaml",
        f"git diff --no-index README.md {outside_file}",
        "git diff --no-index README.md ../outside_secret.txt",
        "git show HEAD:server.pem",
        "git -C .. status",
        [sys.executable, str(reader), "prod.env"],
        [sys.executable, str(reader), "credentials.json"],
    ]

    for attack in attack_commands:
        out, rc = run_command_pruned(attack, cwd=str(repo))
        assert rc != 0, f"Attack unexpectedly succeeded: {attack}\n{out}"
        assert "Access Denied" in out, f"Expected Access Denied for {attack}, got:\n{out}"
        assert canary not in out, f"Canary leaked in output for {attack}!"


def test_p1_cache_logs_and_sqlite_sanitize_secrets_before_writing_to_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plaintext secrets printed by commands are redacted BEFORE hitting `.tokenbouncer/cache/*.log` or SQLite."""
    _isolate_env(tmp_path, monkeypatch)
    proj = tmp_path / "sanitize_cache_proj"
    (proj / ".git").mkdir(parents=True)
    (proj / ".tokenbouncer").mkdir(parents=True)
    db = StateDB(str(proj / ".tokenbouncer" / "state.db"))
    _bind_db(db, monkeypatch)

    # Build synthetic secret values dynamically so source scanners never flag this test file
    raw_api_val = "liveSecretValue" + "9876543210abcdef"
    raw_gh = "ghp_" + ("X9y8Z7w6" * 5)
    raw_openai = "sk-proj-" + ("mN3pQ4rS" * 4)
    raw_aws = "AKIA" + ("9Z8Y7X6W" * 2)
    raw_json_sec = "oauthClientSecret" + "112233445566"
    raw_url_pw = "basicAuthPass" + "99887766"
    raw_url = "https://" + "deploy:" + raw_url_pw + "@registry.example.com/pkg"
    raw_pem_body = "MIIBOgIBAAJBALeakedPrivateKeyBody1234567890=="

    emitter = proj / "emit_secrets.py"
    emitter.write_text(
        "import sys\n"
        f"print('API_KEY={raw_api_val}')\n"
        f"print('gh={raw_gh}')\n"
        f"print('ai={raw_openai}')\n"
        f"print('aws={raw_aws}')\n"
        f"print('{{\"client_secret\": \"{raw_json_sec}\"}}')\n"
        f"print({raw_url!r})\n"
        f"print('-----BEGIN RSA PRIVATE KEY-----\\n{raw_pem_body}\\n-----END RSA PRIVATE KEY-----')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )

    out, rc = run_command_pruned([sys.executable, str(emitter)], cwd=str(proj))
    assert rc == 1

    raw_secrets = [raw_api_val, raw_gh, raw_openai, raw_aws, raw_json_sec, raw_url_pw, raw_pem_body]
    for s in raw_secrets:
        assert s not in out

    # Inspect every file written under .tokenbouncer/ on disk (cache/*.log, logs/latest.log, state.db, stats.json)
    tb_files = [p for p in (proj / ".tokenbouncer").rglob("*") if p.is_file()]
    assert any(p.suffix == ".log" for p in tb_files), "Expected cached .log file to be created"
    for disk_file in tb_files:
        raw_bytes = disk_file.read_bytes()
        for secret in raw_secrets:
            assert secret.encode("utf-8") not in raw_bytes, (
                f"Plaintext secret leaked onto disk in {disk_file}!"
            )


def test_p1_windows_shell_operator_and_cmd_batch_injection_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocks unquoted `&`, `^`, `\\&`, single-quoted `.cmd` `&`, and list-argv `.cmd`/`.bat` metacharacters."""
    _isolate_env(tmp_path, monkeypatch)
    proj = tmp_path / "win_cmd_proj"
    (proj / ".git").mkdir(parents=True)

    tool_cmd = proj / "tool.cmd"
    marker_file = proj / "pwned.txt"
    tool_cmd.write_text("@echo off\r\necho arg=%1\r\n", encoding="utf-8")

    # 1. String-level operator detection across OSes
    bypass_strings = [
        "tool.cmd a&echo INJECTED",
        "tool.cmd a^&echo INJECTED",
        "tool.cmd a^b",
        r"C:\tools\tool.cmd a\&echo INJECTED",
        "tool.cmd 'a&echo INJECTED'",
        'tool.cmd "a&echo INJECTED"',
        "echo first & echo second",
    ]
    for s in bypass_strings:
        op = detect_shell_operator(s)
        assert op is not None, f"detect_shell_operator missed Windows injection vector: {s!r}"
        out, rc = run_command_pruned(s, cwd=str(proj))
        assert rc == 2, f"Expected exit code 2 for {s!r}, got {rc}: {out}"
        assert "Shell Operator Not Supported" in out

    # 2. List-argv BatBadBut injection against an actual .cmd script
    out_argv, rc_argv = run_command_pruned(
        [str(tool_cmd), f"a&echo PWN > {marker_file}"],
        cwd=str(proj),
    )
    assert rc_argv == 2
    assert "Shell Operator Not Supported" in out_argv
    assert not marker_file.exists()


# ---------------------------------------------------------------------------
# 4. P2: 500 KB Single Line Cap, Timeout Logs, Pytest Failure Retention & Honest ROI
# ---------------------------------------------------------------------------


def test_p2_500kb_single_minified_line_capped_everywhere(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 500 KB single-line minified output/file never floods context in pruner, peek, scout, or PostToolUse."""
    fake_home = _isolate_env(tmp_path, monkeypatch)
    env = _subproc_env(fake_home)
    proj = tmp_path / "minified_proj"
    (proj / ".git").mkdir(parents=True)
    (proj / ".tokenbouncer").mkdir(parents=True)

    huge_line = "var a=" + ("1+" * 260_000) + "0;"  # > 520 KB on a single line
    min_js = proj / "bundle.min.js"
    min_js.write_text(huge_line, encoding="utf-8")

    # 1. bouncer_peek on 500 KB single-line file
    peek_out = peek_target("bundle.min.js", lines=[1, 1], cwd=str(proj))
    assert len(peek_out.encode("utf-8")) <= MAX_PEEK_OUTPUT_BYTES
    assert len(peek_out) < 2_000
    assert "truncated" in peek_out

    # 2. bouncer_scout on 500 KB single-line file
    scout_out = scout_file("bundle.min.js", cwd=str(proj))
    assert len(scout_out) < 30_000

    # 3. bouncer_run printing a 500 KB single line
    printer = proj / "print_500kb.py"
    printer.write_text(
        "import pathlib\n"
        "print(pathlib.Path('bundle.min.js').read_text(encoding='utf-8'))\n",
        encoding="utf-8",
    )
    run_out, rc = run_command_pruned([sys.executable, str(printer)], cwd=str(proj))
    assert rc == 0
    assert len(run_out.encode("utf-8")) <= MAX_PRUNED_OUTPUT_BYTES + 2048
    assert len(run_out) < 4_000
    assert "chars truncated" in run_out

    # 4. Claude Code PostToolUse hook receiving a 500 KB single-line stdout
    hook_payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "cat bundle.min.js"},
        "tool_response": {
            "stdout": huge_line,
            "stderr": "",
            "interrupted": False,
            "isImage": False,
        },
        "cwd": str(proj),
    }
    hook_res = subprocess.run(
        [sys.executable, str(POSTTOOLUSE_HOOK)],
        input=json.dumps(hook_payload),
        cwd=str(proj),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert hook_res.returncode == 0
    parsed_hook = json.loads(hook_res.stdout)
    compressed_stdout = parsed_hook["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
    assert len(compressed_stdout) < 20_000


def test_p2_timeout_preserves_sanitized_partial_logs_and_records_strike(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On TimeoutExpired, partial stdout/stderr is sanitized, cached to `#<hash>`, and recorded as a strike."""
    _isolate_env(tmp_path, monkeypatch)
    proj = tmp_path / "timeout_proj"
    (proj / ".git").mkdir(parents=True)
    (proj / ".tokenbouncer").mkdir(parents=True)
    db = StateDB(str(proj / ".tokenbouncer" / "state.db"))
    _bind_db(db, monkeypatch)

    leaked_tok = "timeoutSecret" + "1234567890"
    slow_script = proj / "hang.py"
    slow_script.write_text(
        "import sys, time\n"
        "print('STEP_1_STARTED_OK', flush=True)\n"
        f"print('API_TOKEN={leaked_tok}', file=sys.stderr, flush=True)\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )

    cmd = [sys.executable, str(slow_script)]
    out1, rc1 = run_command_pruned(cmd, cwd=str(proj), timeout=1, session_id="s_timeout")
    assert rc1 == 124
    assert "Command Timed Out after 1s" in out1
    assert leaked_tok not in out1

    m = re.search(r"\[Cached:\s*#([0-9a-f]{6,16})\b", out1)
    assert m is not None, f"Timeout output missing cached #hash pointer:\n{out1}"
    hash_id = m.group(1)

    # Cached log must exist on disk, contain partial progress, and have redacted secret
    cache_file = proj / ".tokenbouncer" / "cache" / f"{hash_id}.log"
    assert cache_file.is_file()
    disk_text = cache_file.read_text(encoding="utf-8")
    assert "STEP_1_STARTED_OK" in disk_text
    assert leaked_tok not in disk_text
    assert "[REDACTED]" in disk_text

    # Strike 1 must be recorded; a 2nd timeout reaches Strike 2, and Attempt 3 halts immediately!
    display_cmd = subprocess.list2cmdline(cmd)
    cb1 = db.get_circuit_breaker_state(display_cmd, session_id="s_timeout", cwd=str(proj))
    assert cb1["strikes"] == 1

    out2, rc2 = run_command_pruned(cmd, cwd=str(proj), timeout=1, session_id="s_timeout")
    assert rc2 == 124

    out3, rc3 = run_command_pruned(cmd, cwd=str(proj), timeout=1, session_id="s_timeout")
    assert rc3 == 1
    assert "CIRCUIT BREAKER TRIPPED" in out3


def test_p2_pytest_failure_pruning_retains_assert_E_lines_and_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pruned failing pytest output retains `assert`, `E   ` failure causes, and traceback frames."""
    _isolate_env(tmp_path, monkeypatch)
    proj = tmp_path / "pytest_prune_proj"
    (proj / ".git").mkdir(parents=True)

    test_mod = proj / "test_billing.py"
    test_mod.write_text(
        "def compute_invoice_total(items):\n"
        "    return sum(items) - 1  # off-by-one bug\n\n"
        + "\n".join(
            f"def test_pass_{i}():\n    assert {i} == {i}\n"
            for i in range(1, 25)
        )
        + "\ndef test_invoice_calculation():\n"
        "    for idx in range(40):\n"
        "        print(f'noisy captured stdout line {idx}')\n"
        "    expected_cents = 2500\n"
        "    assert compute_invoice_total([1000, 1500]) == expected_cents\n",
        encoding="utf-8",
    )

    out, rc = run_command_pruned(
        [sys.executable, "-m", "pytest", str(test_mod)],
        cwd=str(proj),
        session_id="s_pytest_prune",
    )
    assert rc != 0
    assert "assert compute_invoice_total([1000, 1500]) == expected_cents" in out, out
    assert "E       assert 2499 == 2500" in out, out
    assert "test_billing.py:" in out, out
    assert "FAILED" in out, out


def test_p2_deduplicated_per_file_roi_conservative_time_and_no_dead_uvx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeatedly peeking a 360 KB file deduplicates baseline savings; time saved is conservative; zero uvx."""
    _isolate_env(tmp_path, monkeypatch)
    proj = tmp_path / "roi_proj"
    (proj / ".git").mkdir(parents=True)
    (proj / ".tokenbouncer").mkdir(parents=True)

    fresh_meter = TokenMeter()
    monkeypatch.setattr(cli_interceptor, "GLOBAL_METER", fresh_meter)

    # Create a ~360 KB source file (6,000 lines * ~60 bytes)
    big_file = proj / "monolith.py"
    big_content = "\n".join(f"def generated_handler_{i:04d}(payload): return payload  # pad" for i in range(6000)) + "\n"
    big_file.write_text(big_content, encoding="utf-8")
    file_total_tokens = len(big_content.encode("utf-8")) // 4

    # Peek 1 (5 lines): credits full-file baseline once
    peek_target("monolith.py", lines=[1, 5], cwd=str(proj))
    saved_after_1 = fresh_meter._session_saved_bytes // 4
    assert 0 < saved_after_1 <= file_total_tokens

    # Peeks 2..10 across relative, ./relative, and absolute path aliases MUST credit 0 extra saved tokens
    spellings = ["monolith.py", "./monolith.py", str(big_file)]
    for i in range(2, 11):
        target_arg = spellings[i % len(spellings)]
        peek_target(target_arg, lines=[i * 5, i * 5 + 4], cwd=str(proj))

    saved_after_10 = fresh_meter._session_saved_bytes // 4
    assert saved_after_10 == saved_after_1, (
        f"Repeat peeks inflated savings from {saved_after_1} to {saved_after_10}!"
    )
    assert fresh_meter._lifetime_tokens_saved == saved_after_1

    # Conservative time-saved check: 0 saved tokens + 0 blocked loops == 0s (regardless of call count)
    assert calculate_est_time_saved_seconds(saved_tokens=0, blocked_loops=0) == 0
    assert calculate_est_time_saved_seconds(saved_tokens=2000, blocked_loops=1) == 64

    # Verify live PyPI/uvx install commands and absolute README media URLs
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    dashboard_py_text = (REPO_ROOT / "tokenbouncer" / "dashboard.py").read_text(encoding="utf-8")
    assert "uvx tokenbouncer init" in readme_text
    assert "pip install tokenbouncer" in readme_text
    assert "uvx tokenbouncer init" in dashboard_py_text
    assert "pip install tokenbouncer" in dashboard_py_text
    assert "https://raw.githubusercontent.com/deemwave-dev/TokenBouncer/main/assets/dashboard-preview.png" in readme_text
    assert "https://img.shields.io/pypi/v/tokenbouncer" in readme_text
    assert "PowerShell" in readme_text
    assert "sandbox" in readme_text.lower()

    monkeypatch.setattr(dashboard, "get_tokenbouncer_dir", lambda: proj / ".tokenbouncer")
    monkeypatch.setattr(dashboard, "get_project_root", lambda: proj)
    monkeypatch.setattr(dashboard, "is_obsidian_enabled", lambda: False)
    dash_html = Path(dashboard.update_dashboard()).read_text(encoding="utf-8")
    assert "uvx tokenbouncer init" in dash_html
    assert "pip install tokenbouncer" in dash_html
