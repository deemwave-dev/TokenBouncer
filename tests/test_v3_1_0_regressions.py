"""
TokenBouncer v3.1.0 — Comprehensive Isolated Regression Suite
=============================================================
Covers all v3.1.0 security, reliability, and contract hardening invariants
in fully isolated `tmp_path` workspaces with zero mutation of the repository
or real user home:
1. Installer (`inject_mcp_config`, `relocate_to_permanent_bin`, `resolve_base_python`,
   abort-before-mutate on `verify_python_import` failure, `install.sh` checks) and
   `diagnostics.check_claude_settings()`.
2. Path-jail rejection (`~`, `Path.home()`, bare non-project dirs, `..`, escaping symlinks)
   and expanded sensitive dotfile deny-list (with `.env.example` allowed).
3. `bouncer_run` shell-operator rejection (exit 2, no stray argv, zero strikes) vs.
   quoted operators, plus honest MCP tool descriptions (zero "MANDATORY" / "ALWAYS use").
4. Smarter circuit breaker (working-tree edit reset, 20-minute TTL expiry, session scoping).
5. `PostToolUse` structured Bash dict schema and fail-open caching (`log_path=None`).
6. Per-project `PreCompact` isolation (non-opted-in no-op, zero global `session_state.md`
   writes, zero cross-project leakage in `_consume_post_compact_state`).
7. External workspace storage (`~/.tokenbouncer/workspaces/<12-char-hash>/`) for
   non-opted-in repos vs. local `.tokenbouncer/` + `.git/info/exclude` via `init_project`.
8. Atomic `stats.json` writes under concurrency and zero double-counting on `#<hash>` peeks.
9. Config boolean parsing, real `errors.log` file output, updater timeout rollback,
   non-git `DiffPruner.review`, and zero external Google Fonts links.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List

import pytest

import tokenbouncer
import tokenbouncer.cli_interceptor as cli_interceptor
import tokenbouncer.config as config_mod
import tokenbouncer.diagnostics as diagnostics_mod
import tokenbouncer.install as install_mod
import tokenbouncer.local_scout as local_scout
import tokenbouncer.meter as meter_mod
import tokenbouncer.server as server_mod
import tokenbouncer.state_db as state_db_mod
import tokenbouncer.updater as updater_mod
from tokenbouncer.cli_interceptor import peek_target, run_command_pruned
from tokenbouncer.config import (
    get_external_workspace_dir,
    get_logger,
    is_auto_update_enabled,
    is_band_enabled,
    is_obsidian_enabled,
    is_ollama_enabled,
    reset_session_project_root,
    resolve_workspace_root,
    validate_workspace_path,
)
from tokenbouncer.diff_pruner import DiffPruner
from tokenbouncer.hooks import tokenbouncer_posttooluse as posttooluse_hook
from tokenbouncer.local_scout import scout_file
from tokenbouncer.meter import TokenMeter
from tokenbouncer.server import (
    _consume_post_compact_state,
    bouncer_peek,
    bouncer_run,
    bouncer_scout,
    mcp,
)
from tokenbouncer.state_db import StateDB

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "tokenbouncer" / "hooks"
POSTTOOLUSE_SCRIPT = HOOKS_DIR / "tokenbouncer_posttooluse.py"
PRECOMPACT_SCRIPT = HOOKS_DIR / "tokenbouncer_precompact.py"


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


# ---------------------------------------------------------------------------
# 1. Installer & `tokenbouncer check`
# ---------------------------------------------------------------------------


def test_installer_relocate_and_inject_mcp_config_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """relocate_to_permanent_bin copies runtime cleanly and inject_mcp_config is idempotent with conditional backups."""
    perm_bin = tmp_path / "perm_home" / ".tokenbouncer" / "bin"
    perm_server = perm_bin / "tokenbouncer" / "server.py"
    monkeypatch.setattr(install_mod, "PERMANENT_BIN_DIR", perm_bin)
    monkeypatch.setattr(install_mod, "PERMANENT_SERVER_PATH", perm_server)

    relocated_server = install_mod.relocate_to_permanent_bin(dry_run=False)
    assert relocated_server == perm_server
    assert relocated_server.is_file()
    assert (perm_bin / "pyproject.toml").is_file()
    assert (perm_bin / ".tokenbouncer" / ".gitignore").is_file()

    cfg_path = tmp_path / "ide_config" / "mcp_config.json"
    fake_py = str(tmp_path / ".venv" / "bin" / "python")
    vault = str(tmp_path / "vault")

    res1 = install_mod.inject_mcp_config(cfg_path, fake_py, server_py=str(relocated_server), vault_path=vault)
    assert "Injected" in res1
    assert cfg_path.is_file()
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    tb_cfg = data["mcpServers"]["tokenbouncer"]
    assert tb_cfg["command"] == fake_py
    assert tb_cfg["args"] == ["-X", "utf8", "-m", "tokenbouncer.server"]
    assert tb_cfg["env"]["BOUNCER_VAULT_PATH"] == vault
    assert list(cfg_path.parent.glob("mcp_config.json.bak.*")) == []

    # Second identical call is idempotent and writes zero backup files
    res2 = install_mod.inject_mcp_config(cfg_path, fake_py, server_py=str(relocated_server), vault_path=vault)
    assert "Already up-to-date" in res2
    assert list(cfg_path.parent.glob("mcp_config.json.bak.*")) == []

    # Updating python path triggers a conditional backup
    fake_py2 = str(tmp_path / ".venv2" / "bin" / "python")
    res3 = install_mod.inject_mcp_config(cfg_path, fake_py2, server_py=str(relocated_server), vault_path=vault)
    assert "Injected" in res3
    backups = list(cfg_path.parent.glob("mcp_config.json.bak.*"))
    assert len(backups) == 1
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["mcpServers"]["tokenbouncer"]["command"] == fake_py2


def test_resolve_base_python_preserves_active_venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """resolve_base_python() keeps sys.executable intact instead of dereferencing venv symlinks."""
    venv_py = tmp_path / ".venv" / "bin" / "python"
    monkeypatch.setattr(install_mod.sys, "executable", str(venv_py))
    assert install_mod.resolve_base_python() == os.path.abspath(str(venv_py))


def test_run_install_aborts_before_mutating_configs_when_import_verification_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_install(dry_run=False) aborts with exit 1 BEFORE touching IDE configs, hooks, or global rules."""
    _isolate_home(tmp_path, monkeypatch)
    perm_bin = tmp_path / "perm_bin"
    perm_server = perm_bin / "tokenbouncer" / "server.py"
    monkeypatch.setattr(install_mod, "PERMANENT_BIN_DIR", perm_bin)
    monkeypatch.setattr(install_mod, "PERMANENT_SERVER_PATH", perm_server)

    broken_python = str(tmp_path / "nonexistent_python_bin")
    monkeypatch.setattr(install_mod, "resolve_base_python", lambda: broken_python)
    monkeypatch.setattr(
        install_mod,
        "verify_python_import",
        lambda py, **kw: (False, "ModuleNotFoundError: No module named 'tokenbouncer'"),
    )

    mutated: List[str] = []
    monkeypatch.setattr(install_mod, "save_config", lambda *a, **kw: mutated.append("save_config"))
    monkeypatch.setattr(install_mod, "inject_mcp_config", lambda *a, **kw: mutated.append("inject_mcp_config") or "")
    monkeypatch.setattr(
        install_mod,
        "inject_claude_code_hooks",
        lambda *a, **kw: mutated.append("inject_claude_code_hooks") or "",
    )
    monkeypatch.setattr(install_mod, "inject_global_rules", lambda *a, **kw: mutated.append("inject_global_rules") or "")

    rc = install_mod.run_install(dry_run=False)
    assert rc == 1
    assert mutated == [], f"Expected zero config/hook/rule mutations on failed import check, got: {mutated}"


def test_install_sh_uses_venv_python_and_aborts_on_failure() -> None:
    """install.sh installs via .venv/bin/python, aborts on pip failure, and verifies `import tokenbouncer`."""
    script = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    assert 'VENV_PY=".venv/bin/python"' in script
    assert '"$VENV_PY" -m pip install' in script
    assert '"$VENV_PY" -c "import tokenbouncer"' in script
    assert '"$VENV_PY" -m tokenbouncer.install' in script
    # Every pip / import step explicitly aborts with exit 1 on failure
    assert script.count("exit 1") >= 5


def test_diagnostics_check_claude_settings_v3_defaults_and_malformed_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """check_claude_settings passes without legacy v2 auto-compact env vars and fails on malformed JSON."""
    fake_home = _isolate_home(tmp_path, monkeypatch)
    settings_file = fake_home / ".claude" / "settings.json"

    # 1. Missing file is acceptable in v3
    ok_missing, msg_missing = diagnostics_mod.check_claude_settings()
    assert ok_missing is True
    assert "no legacy overrides required" in msg_missing.lower()

    # 2. Clean v3 settings.json (zero CLAUDE_AUTOCOMPACT_PCT_OVERRIDE) passes
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(json.dumps({"hooks": {}}), encoding="utf-8")
    ok_valid, msg_valid = diagnostics_mod.check_claude_settings()
    assert ok_valid is True
    assert "valid" in msg_valid.lower()

    # 3. Malformed JSON fails
    settings_file.write_text("{not valid json", encoding="utf-8")
    ok_bad, msg_bad = diagnostics_mod.check_claude_settings()
    assert ok_bad is False
    assert "failed to parse" in msg_bad.lower()


# ---------------------------------------------------------------------------
# 2. Path-Jail Rejection & Expanded Dotfile Deny-List
# ---------------------------------------------------------------------------


def test_path_jail_rejects_home_and_non_project_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cwd='~', cwd=Path.home(), and bare non-project dirs are rejected across all entrypoints."""
    import tempfile

    fake_home = _isolate_home(tmp_path, monkeypatch)
    with tempfile.TemporaryDirectory() as raw_bare:
        bare_dir = Path(raw_bare) / "not_a_project"
        bare_dir.mkdir()
        sample = bare_dir / "hello.py"
        sample.write_text("print('hi')\n", encoding="utf-8")

        for bad_cwd in ("~", str(fake_home), str(bare_dir)):
            with pytest.raises((PermissionError, ValueError)):
                resolve_workspace_root(cwd=bad_cwd)

            run_out, run_code = run_command_pruned([sys.executable, "-c", "print('ok')"], cwd=bad_cwd)
            assert run_code != 0
            assert "Access Denied" in run_out

            peek_out = peek_target(str(sample), lines=[1, 5], cwd=bad_cwd)
            assert "Access Denied" in peek_out

            scout_out = scout_file(str(sample), cwd=bad_cwd)
            assert "Access Denied" in scout_out


def test_expanded_sensitive_dotfile_denylist_and_env_example_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All expanded credential/config dotfiles are denied before root resolution; .env.example is allowed."""
    _isolate_home(tmp_path, monkeypatch)
    proj = tmp_path / "secure_proj"
    (proj / ".git").mkdir(parents=True)
    monkeypatch.chdir(proj)

    sensitive_relpaths = [
        ".ssh/id_rsa",
        ".aws/credentials",
        ".gnupg/secring.gpg",
        ".kube/config",
        ".docker/config.json",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        ".config/gh/hosts.yml",
        ".config/gcloud/credentials.db",
        ".git/config",
        ".env",
        ".env.local",
    ]
    for rel in sensitive_relpaths:
        f = proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("SUPER_SECRET_VALUE=12345\n", encoding="utf-8")

        with pytest.raises(PermissionError):
            validate_workspace_path(str(f), cwd=str(proj))
        assert "Access Denied" in peek_target(str(f), lines=[1, 5], cwd=str(proj)), f"Expected deny for {rel}"
        assert "Access Denied" in scout_file(str(f), cwd=str(proj)), f"Expected scout deny for {rel}"

    # .env.example IS allowed inside a valid project
    env_example = proj / ".env.example"
    env_example.write_text("API_URL=https://example.invalid\n", encoding="utf-8")
    validated = validate_workspace_path(str(env_example), cwd=str(proj))
    assert validated == env_example.resolve()
    peek_ok = peek_target(str(env_example), lines=[1, 5], cwd=str(proj))
    assert "API_URL=https://example.invalid" in peek_ok


def test_path_jail_rejects_parent_traversal_and_escaping_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit '..' traversal and symlinks resolving outside the workspace are rejected."""
    _isolate_home(tmp_path, monkeypatch)
    proj = tmp_path / "jail_proj"
    (proj / ".git").mkdir(parents=True)
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("OUTSIDE_DATA\n", encoding="utf-8")

    # Parent traversal rejected
    with pytest.raises(PermissionError):
        validate_workspace_path("../outside_secret.txt", cwd=str(proj))
    assert "Access Denied" in peek_target("../outside_secret.txt", lines=[1, 5], cwd=str(proj))

    # Escaping symlink rejected (real symlink if OS permits, else simulated via Path.resolve)
    link_path = proj / "escape_link.txt"
    created_real_symlink = False
    try:
        link_path.symlink_to(outside)
        created_real_symlink = True
    except (OSError, NotImplementedError):
        link_path.write_text("placeholder", encoding="utf-8")

    if created_real_symlink:
        with pytest.raises(PermissionError):
            validate_workspace_path(str(link_path), cwd=str(proj))
        assert "Access Denied" in peek_target(str(link_path), lines=[1, 5], cwd=str(proj))
    else:
        orig_resolve = Path.resolve

        def _fake_resolve(self_path: Path, strict: bool = False) -> Path:
            if self_path.name == "escape_link.txt":
                return orig_resolve(outside, strict=False)
            return orig_resolve(self_path, strict=strict)

        monkeypatch.setattr(Path, "resolve", _fake_resolve)
        with pytest.raises(PermissionError):
            validate_workspace_path(str(link_path), cwd=str(proj))
        assert "Access Denied" in peek_target(str(link_path), lines=[1, 5], cwd=str(proj))


# ---------------------------------------------------------------------------
# 3. `bouncer_run` Shell-Operator Rejection & Honest Descriptions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd,expected_op",
    [
        ("echo hi && echo bye", "&&"),
        ("echo hi || echo bye", "||"),
        ("echo hi | cat", "|"),
        ("echo hi; echo bye", ";"),
        ("echo hi > out.txt", ">"),
        ("cat < in.txt", "<"),
        ("echo `whoami`", "`"),
        ("echo $(whoami)", "$("),
    ],
)
def test_bouncer_run_rejects_unquoted_shell_operators(
    cmd: str,
    expected_op: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unquoted shell operators fail immediately with exit 2, actionable hint, and zero breaker strikes."""
    _isolate_home(tmp_path, monkeypatch)
    proj = tmp_path / "op_proj"
    (proj / ".tokenbouncer").mkdir(parents=True)
    db = StateDB(str(proj / ".tokenbouncer" / "state.db"))
    _bind_isolated_state_db(db, monkeypatch)

    out, code = run_command_pruned(cmd, cwd=str(proj), session_id="op_sess")
    assert code == 2
    assert "Shell Operator Not Supported" in out
    assert expected_op in out
    assert "Succeeded" not in out
    strikes, _, _ = db.get_command_strikes(cmd, session_id="op_sess", cwd=str(proj))
    assert strikes == 0


def test_bouncer_run_allows_quoted_shell_operators(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single commands with shell operators inside quotes execute cleanly with exit 0."""
    _isolate_home(tmp_path, monkeypatch)
    proj = tmp_path / "quoted_proj"
    (proj / ".tokenbouncer").mkdir(parents=True)
    db = StateDB(str(proj / ".tokenbouncer" / "state.db"))
    _bind_isolated_state_db(db, monkeypatch)

    py_exe = Path(sys.executable).as_posix()
    out, code = run_command_pruned(
        f'"{py_exe}" -c "print(\'a && b | c; d\')"',
        cwd=str(proj),
        session_id="quoted_sess",
    )
    assert code == 0
    assert "a && b | c; d" in out


def test_mcp_tool_descriptions_are_honest_not_coercive() -> None:
    """MCP tool docstrings contain zero 'MANDATORY' or 'ALWAYS use' phrasing."""
    for fn in (bouncer_run, bouncer_scout, bouncer_peek):
        doc = fn.__doc__ or ""
        assert "MANDATORY" not in doc
        assert "ALWAYS use" not in doc

    tools = asyncio.run(mcp.list_tools())
    by_name = {t.name: (t.description or "") for t in tools}
    assert set(by_name.keys()) == {"bouncer_run", "bouncer_scout", "bouncer_peek"}
    for name, desc in by_name.items():
        assert "MANDATORY" not in desc, f"Coercive phrasing in {name}: {desc}"
        assert "ALWAYS use" not in desc, f"Coercive phrasing in {name}: {desc}"


# ---------------------------------------------------------------------------
# 4. Smarter Circuit Breaker (Worktree Reset + 20-Min TTL + Session Scoping)
# ---------------------------------------------------------------------------


def test_circuit_breaker_resets_on_git_worktree_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Editing a tracked git file resets prior command strikes so the 3rd attempt runs instead of blocking."""
    if shutil.which("git") is None:
        pytest.skip("git executable not available")

    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = tmp_path / "cb_repo"
    repo.mkdir()
    git_env = _clean_subproc_env(fake_home)
    subprocess.run(["git", "init"], cwd=str(repo), env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), env=git_env, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), env=git_env, check=True)

    tracked = repo / "app.py"
    tracked.write_text("VALUE = 1\n", encoding="utf-8")
    counter = repo / "runs.txt"
    fail_script = repo / "fail_task.py"
    fail_script.write_text(
        "import pathlib, sys\n"
        "p = pathlib.Path('runs.txt')\n"
        "n = int(p.read_text()) if p.exists() else 0\n"
        "p.write_text(str(n + 1))\n"
        "print('ValueError: deterministic failure', file=sys.stderr)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "app.py", "fail_task.py"], cwd=str(repo), env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), env=git_env, check=True, capture_output=True)

    (repo / ".tokenbouncer").mkdir()
    db = StateDB(str(repo / ".tokenbouncer" / "state.db"))
    _bind_isolated_state_db(db, monkeypatch)

    cmd = [sys.executable, str(fail_script)]
    display_cmd = subprocess.list2cmdline(cmd)

    # Strikes 1 and 2
    _, rc1 = run_command_pruned(cmd, cwd=str(repo), session_id="wt_sess")
    _, rc2 = run_command_pruned(cmd, cwd=str(repo), session_id="wt_sess")
    assert rc1 == 1 and rc2 == 1
    assert int(counter.read_text()) == 2
    strikes_before, _, _ = db.get_command_strikes(display_cmd, session_id="wt_sess", cwd=str(repo))
    assert strikes_before == 2

    # Edit tracked file -> worktree fingerprint changes -> strikes drop to 0 and 3rd run executes
    tracked.write_text("VALUE = 2  # attempted fix\n", encoding="utf-8")
    strikes_after, _, _ = db.get_command_strikes(display_cmd, session_id="wt_sess", cwd=str(repo))
    assert strikes_after == 0

    out3, rc3 = run_command_pruned(cmd, cwd=str(repo), session_id="wt_sess")
    assert "Circuit Breaker" not in out3
    assert rc3 == 1
    assert int(counter.read_text()) == 3


def test_circuit_breaker_ttl_expiry_and_session_scoping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Strikes expire after 20 minutes (1200s) and remain isolated across distinct session_id values."""
    _isolate_home(tmp_path, monkeypatch)
    proj = tmp_path / "ttl_proj"
    (proj / ".tokenbouncer").mkdir(parents=True)
    db = StateDB(str(proj / ".tokenbouncer" / "state.db"))
    _bind_isolated_state_db(db, monkeypatch)

    cmd = "pytest tests/test_flaky.py"
    db.record_command_attempt(cmd, 1, "AssertionError: boom", session_id="sess_a", worktree_hash="wt1", now=1000.0)
    db.record_command_attempt(cmd, 1, "AssertionError: boom", session_id="sess_a", worktree_hash="wt1", now=1010.0)

    # Within TTL in sess_a -> 2 strikes
    strikes_a, _, _ = db.get_command_strikes(cmd, session_id="sess_a", worktree_hash="wt1", now=1500.0)
    assert strikes_a == 2

    # Different session_id -> 0 strikes
    strikes_b, _, _ = db.get_command_strikes(cmd, session_id="sess_b", worktree_hash="wt1", now=1500.0)
    assert strikes_b == 0

    # Past 20-min TTL (> 1010 + 1200) -> 0 strikes
    strikes_expired, _, _ = db.get_command_strikes(cmd, session_id="sess_a", worktree_hash="wt1", now=1010.0 + 1201.0)
    assert strikes_expired == 0

    # End-to-end session scoping in run_command_pruned
    py_exe = Path(sys.executable).as_posix()
    fail_cmd = f'"{py_exe}" -c "import sys; print(\'ERR_SCOPE\'); sys.exit(1)"'
    run_command_pruned(fail_cmd, cwd=str(proj), session_id="sess_alpha")
    run_command_pruned(fail_cmd, cwd=str(proj), session_id="sess_alpha")
    blocked_out, blocked_rc = run_command_pruned(fail_cmd, cwd=str(proj), session_id="sess_alpha")
    assert blocked_rc != 0
    assert "circuit breaker" in blocked_out.lower() or "strike 3" in blocked_out.lower()

    other_out, other_rc = run_command_pruned(fail_cmd, cwd=str(proj), session_id="sess_beta")
    assert other_rc == 1
    assert "Circuit Breaker" not in other_out
    assert "ERR_SCOPE" in other_out


# ---------------------------------------------------------------------------
# 5. `PostToolUse` Bash Object Schema & Fail-Open Caching
# ---------------------------------------------------------------------------


def test_posttooluse_bash_object_schema_and_fail_open_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PostToolUse returns structured Bash dict preserving metadata, and passes through when log_path is None."""
    fake_home = _isolate_home(tmp_path, monkeypatch)
    proj = tmp_path / "post_proj"
    (proj / ".tokenbouncer").mkdir(parents=True)

    long_stdout = "\n".join(f"line-{i}" for i in range(1, 201))
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "python run_suite.py"},
        "tool_response": {
            "stdout": long_stdout,
            "stderr": "warn\n",
            "interrupted": True,
            "isImage": False,
        },
        "cwd": str(proj),
    }

    proc = subprocess.run(
        [sys.executable, str(POSTTOOLUSE_SCRIPT)],
        input=json.dumps(payload),
        cwd=str(proj),
        env=_clean_subproc_env(fake_home),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    updated = parsed["hookSpecificOutput"]["updatedToolOutput"]
    assert isinstance(updated, dict)
    assert set(updated.keys()) == {"stdout", "stderr", "interrupted", "isImage"}
    assert updated["stderr"] == "warn\n"
    assert updated["interrupted"] is True
    assert updated["isImage"] is False
    m = re.search(r"#([0-9a-f]{6,16})", updated["stdout"])
    assert m is not None
    assert (proj / ".tokenbouncer" / "cache" / f"{m.group(1)}.log").is_file()

    # Fail-open: log_path=None emits nothing (no truncation, no dead #deadbeef)
    monkeypatch.setattr(cli_interceptor, "cache_command_output", lambda *a, **kw: ("deadbeef", None))
    monkeypatch.setattr(posttooluse_hook.sys, "stdin", io.StringIO(json.dumps(payload)))
    buf = io.StringIO()
    monkeypatch.setattr(posttooluse_hook.sys, "stdout", buf)
    rc = posttooluse_hook.main()
    assert rc == 0
    assert buf.getvalue() == ""


# ---------------------------------------------------------------------------
# 6. Per-Project `PreCompact` Isolation
# ---------------------------------------------------------------------------


def test_precompact_per_project_isolation_and_non_opted_in_noop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PreCompact skips non-opted-in repos, never writes ~/.tokenbouncer/session_state.md, and never leaks across projects."""
    fake_home = _isolate_home(tmp_path, monkeypatch)
    sub_env = _clean_subproc_env(fake_home)

    # 1. Non-opted-in repo (.git only) -> zero writes anywhere
    git_only = tmp_path / "git_only"
    (git_only / ".git").mkdir(parents=True)
    res_skip = subprocess.run(
        [sys.executable, str(PRECOMPACT_SCRIPT)],
        input=json.dumps({"trigger": "automatic", "cwd": str(git_only)}),
        cwd=str(git_only),
        env=sub_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res_skip.returncode == 0
    assert not (git_only / ".tokenbouncer").exists()
    assert not (fake_home / ".tokenbouncer" / "session_state.md").exists()

    # 2. Opted-in Project A vs. Opted-in Project B
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    (proj_a / ".tokenbouncer").mkdir(parents=True)
    (proj_b / ".tokenbouncer").mkdir(parents=True)

    res_a = subprocess.run(
        [sys.executable, str(PRECOMPACT_SCRIPT)],
        input=json.dumps({"trigger": "automatic", "cwd": str(proj_a)}),
        cwd=str(proj_a),
        env=sub_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res_a.returncode == 0
    state_a = proj_a / ".tokenbouncer" / "session_state.md"
    assert state_a.is_file()
    assert not (fake_home / ".tokenbouncer" / "session_state.md").exists()
    assert not (proj_b / ".tokenbouncer" / "session_state.md").exists()

    # Zero cross-project leak into Project B
    assert _consume_post_compact_state(cwd=str(proj_b)) == ""
    # Project A still consumes its own state once and archives it
    restored_a = _consume_post_compact_state(cwd=str(proj_a))
    assert "Post-Compact Memory Restored" in restored_a
    assert not state_a.exists()
    assert (proj_a / ".tokenbouncer" / "session_state.archived.md").is_file()


# ---------------------------------------------------------------------------
# 7. External Workspace Storage for Non-Opted-In Repos
# ---------------------------------------------------------------------------


def test_external_workspace_storage_for_non_opted_in_repo_and_init_opt_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-opted-in .git repos keep zero repo pollution and store state under ~/.tokenbouncer/workspaces/<hash>/."""
    if shutil.which("git") is None:
        pytest.skip("git executable not available")

    fake_home = _isolate_home(tmp_path, monkeypatch)
    repo = tmp_path / "clean_git_repo"
    repo.mkdir()
    git_env = _clean_subproc_env(fake_home)
    subprocess.run(["git", "init"], cwd=str(repo), env=git_env, check=True, capture_output=True)

    exclude_file = repo / ".git" / "info" / "exclude"
    exclude_before = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""

    src = repo / "mod.py"
    src.write_text("\n".join(f"def fn_{i}(x):\n    return x + {i}" for i in range(60)) + "\n", encoding="utf-8")
    monkeypatch.chdir(repo)

    # Clear GLOBAL_STATE_DB override so workspace-scoped StateDB(cwd=...) is used
    ext_dir = get_external_workspace_dir(repo)
    assert ext_dir.parent == fake_home / ".tokenbouncer" / "workspaces"
    assert len(ext_dir.name) == 12

    db = StateDB(cwd=str(repo))
    _bind_isolated_state_db(db, monkeypatch)

    py_exe = Path(sys.executable).as_posix()
    run_out = bouncer_run(f'"{py_exe}" -c "print(\'hello_ext\')"', cwd=str(repo), session_id="ext_1", subagent=True)
    assert "hello_ext" in run_out
    scout_out = bouncer_scout(str(src), cwd=str(repo), session_id="ext_2", subagent=True)
    assert "fn_0" in scout_out
    peek_out = bouncer_peek(str(src), lines=[1, 6], cwd=str(repo), session_id="ext_3", subagent=True)
    assert "def fn_0" in peek_out
    TokenMeter().record(chars_in=4000, chars_out=1000, tool="bouncer_scout", target="mod.py", cwd=repo)

    # Zero files created inside repo/.tokenbouncer and .git/info/exclude untouched
    assert not (repo / ".tokenbouncer").exists()
    exclude_after = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
    assert exclude_after == exclude_before

    # Cache logs, state.db, and stats.json all live in external workspace dir
    assert (ext_dir / "state.db").is_file()
    assert (ext_dir / "stats.json").is_file()
    assert list((ext_dir / "cache").glob("*.log")), "Expected cached log inside external workspace dir"

    # Explicit opt-in via init_project creates local .tokenbouncer/ and updates .git/info/exclude
    assert install_mod.init_project(target_dir=repo, update_rules=False) == 0
    assert (repo / ".tokenbouncer").is_dir()
    exclude_lines = [ln.strip() for ln in exclude_file.read_text(encoding="utf-8").splitlines()]
    assert exclude_lines.count(".tokenbouncer/") == 1


# ---------------------------------------------------------------------------
# 8. Atomic Stats & No `#hash` Double-Counting
# ---------------------------------------------------------------------------


def test_hash_log_peek_does_not_double_count_and_stats_writes_are_atomic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Peeking #<hash> logs never inflates GLOBAL_METER; concurrent TokenMeter.record writes valid atomic JSON."""
    _isolate_home(tmp_path, monkeypatch)
    proj = tmp_path / "stats_proj"
    (proj / ".tokenbouncer").mkdir(parents=True)
    db = StateDB(str(proj / ".tokenbouncer" / "state.db"))
    _bind_isolated_state_db(db, monkeypatch)

    fresh_meter = TokenMeter()
    monkeypatch.setattr(meter_mod, "GLOBAL_METER", fresh_meter)
    monkeypatch.setattr(cli_interceptor, "GLOBAL_METER", fresh_meter)

    src = proj / "big.py"
    src.write_text("\n".join(f"LINE_{i} = {i}" for i in range(1, 201)) + "\n", encoding="utf-8")

    # Run a command to generate a cached #<hash> log
    py_exe = Path(sys.executable).as_posix()
    run_out, rc = run_command_pruned(f'"{py_exe}" -c "print(\'CACHE_ME\')"', cwd=str(proj))
    assert rc == 0
    m = re.search(r"\[Cached:\s*#([0-9a-f]{6,16})\b", run_out)
    assert m is not None
    hash_id = m.group(1)

    stats_path = proj / ".tokenbouncer" / "stats.json"
    before = json.loads(stats_path.read_text(encoding="utf-8"))

    # Peeking the cached #<hash> log MUST NOT increment calls or saved tokens
    peek_log = peek_target(f"#{hash_id}", cwd=str(proj))
    assert "CACHE_ME" in peek_log
    after_hash_peek = json.loads(stats_path.read_text(encoding="utf-8"))
    assert after_hash_peek["calls"] == before["calls"]
    assert after_hash_peek["lifetime_tokens_saved"] == before["lifetime_tokens_saved"]

    # Peeking a normal source file DOES increment calls and saved tokens
    peek_src = peek_target(str(src), lines=[1, 10], cwd=str(proj))
    assert "LINE_1 = 1" in peek_src
    after_src_peek = json.loads(stats_path.read_text(encoding="utf-8"))
    assert after_src_peek["calls"] == before["calls"] + 1
    assert after_src_peek["lifetime_tokens_saved"] > before["lifetime_tokens_saved"]

    # Concurrent atomic writes across threads leave valid JSON and zero stray .tmp files
    conc_proj = tmp_path / "conc_proj"
    (conc_proj / ".tokenbouncer").mkdir(parents=True)
    errors: List[Exception] = []

    def _worker(idx: int) -> None:
        try:
            tm = TokenMeter()
            for j in range(5):
                tm.record(chars_in=4000, chars_out=1000, tool="bouncer_peek", target=f"f_{idx}_{j}.py", cwd=conc_proj)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == [], f"Concurrent TokenMeter.record errors: {errors}"
    conc_stats = conc_proj / ".tokenbouncer" / "stats.json"
    parsed = json.loads(conc_stats.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    assert parsed["calls"] >= 1
    stray_tmps = [p.name for p in (conc_proj / ".tokenbouncer").iterdir() if ".tmp" in p.name]
    assert stray_tmps == [], f"Stray temp files left after atomic writes: {stray_tmps}"


# ---------------------------------------------------------------------------
# 9. Config Bool Parsing, Error Logging, Updater Rollback, Non-Git Review, Local Fonts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw_false", ["false", "FALSE", "0", "no", "off", ""])
def test_config_bool_parsing_falsy_strings(
    raw_false: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """String falsy values in config.json return False for all opt-in feature flags."""
    _isolate_home(tmp_path, monkeypatch)
    proj = tmp_path / "cfg_proj"
    tb_dir = proj / ".tokenbouncer"
    tb_dir.mkdir(parents=True)
    (tb_dir / "config.json").write_text(
        json.dumps({
            "obsidian_enabled": raw_false,
            "ollama_enabled": raw_false,
            "band_enabled": raw_false,
            "auto_update": raw_false,
        }),
        encoding="utf-8",
    )
    assert is_obsidian_enabled(str(proj)) is False
    assert is_ollama_enabled(str(proj)) is False
    assert is_band_enabled(str(proj)) is False
    assert is_auto_update_enabled(str(proj)) is False


def test_config_bool_parsing_truthy_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Truthy booleans and strings in config.json enable opt-in flags."""
    _isolate_home(tmp_path, monkeypatch)
    proj = tmp_path / "cfg_true_proj"
    tb_dir = proj / ".tokenbouncer"
    tb_dir.mkdir(parents=True)
    (tb_dir / "config.json").write_text(
        json.dumps({
            "obsidian_enabled": True,
            "ollama_enabled": "true",
            "band_enabled": "yes",
            "auto_update": "1",
        }),
        encoding="utf-8",
    )
    assert is_obsidian_enabled(str(proj)) is True
    assert is_ollama_enabled(str(proj)) is True
    assert is_band_enabled(str(proj)) is True
    assert is_auto_update_enabled(str(proj)) is True


def test_error_logger_writes_warnings_to_errors_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_logger(__name__).warning(...) actually writes WARNING entries to ~/.tokenbouncer/errors.log."""
    fake_home = _isolate_home(tmp_path, monkeypatch)
    log = get_logger("tokenbouncer.v310_log_probe")
    sentinel = "V310_ERROR_LOG_SENTINEL_42"
    log.warning("Probe failure: %s", sentinel)

    errors_log = fake_home / ".tokenbouncer" / "errors.log"
    assert errors_log.is_file(), f"Expected error log at {errors_log}"
    text = errors_log.read_text(encoding="utf-8")
    assert "WARNING" in text
    assert sentinel in text


def test_updater_rolls_back_head_on_smoke_test_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """updater.run_update rolls back HEAD via git reset --hard and returns 1 on pytest TimeoutExpired."""
    if shutil.which("git") is None:
        pytest.skip("git executable not available")

    fake_home = _isolate_home(tmp_path, monkeypatch)
    git_env = _clean_subproc_env(fake_home)

    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], env=git_env, check=True, capture_output=True)

    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(origin), str(seed)], env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-B", "main"], cwd=str(seed), env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(seed), env=git_env, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(seed), env=git_env, check=True)
    (seed / "tests").mkdir()
    (seed / "tests" / "test_sanitizer.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(seed), env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "v1"], cwd=str(seed), env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(seed), env=git_env, check=True, capture_output=True)

    clone = tmp_path / "user_clone"
    subprocess.run(["git", "clone", "-b", "main", str(origin), str(clone)], env=git_env, check=True, capture_output=True)
    old_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(clone), env=git_env, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace"
    ).stdout.strip()

    # Push a new commit to origin/main
    (seed / "feature.txt").write_text("new feature\n", encoding="utf-8")
    subprocess.run(["git", "add", "feature.txt"], cwd=str(seed), env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "v2"], cwd=str(seed), env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=str(seed), env=git_env, check=True, capture_output=True)

    real_subproc_run = subprocess.run

    def _timeout_on_pytest(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and "pytest" in [str(c) for c in cmd]:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=300)
        return real_subproc_run(cmd, *args, **kwargs)

    monkeypatch.setattr(updater_mod.subprocess, "run", _timeout_on_pytest)

    messages: List[str] = []
    rc = updater_mod.run_update(assume_yes=True, repo=clone, out=messages.append)
    assert rc == 1
    combined_out = "\n".join(messages).lower()
    assert "timed out" in combined_out
    assert "rolled back" in combined_out

    head_after = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(clone), env=git_env, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace"
    ).stdout.strip()
    assert head_after == old_head
    assert not (clone / "feature.txt").exists()


def test_diff_pruner_review_reports_non_git_directory(tmp_path: Path) -> None:
    """DiffPruner().review(cwd=non_git_dir) explicitly reports a non-git directory instead of 'clean'."""
    non_git = tmp_path / "plain_folder"
    non_git.mkdir()
    (non_git / "notes.txt").write_text("hello\n", encoding="utf-8")

    result = DiffPruner().review(cwd=str(non_git), use_ollama=False)
    assert "not a git repository" in result.lower()
    assert "approved" not in result.lower()
    assert "clean" not in result.lower()


def test_dashboard_and_beta_html_use_zero_external_google_fonts() -> None:
    """dashboard.py (and beta.html when present) contain zero fonts.googleapis.com or fonts.gstatic.com references."""
    targets = ["tokenbouncer/dashboard.py"]
    if (REPO_ROOT / "beta.html").exists():
        targets.append("beta.html")
    for rel in targets:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "fonts.googleapis.com" not in text, f"External Google Fonts link found in {rel}"
        assert "fonts.gstatic.com" not in text, f"External Google Fonts static link found in {rel}"


def test_package_version_is_3_1_0() -> None:
    """Package __version__ and pyproject.toml version stay in sync and are >= 3.1.0."""
    parsed = tuple(int(part) for part in tokenbouncer.__version__.split(".")[:3])
    assert parsed >= (3, 1, 0), f"Expected version >= 3.1.0, got {tokenbouncer.__version__}"
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{tokenbouncer.__version__}"' in pyproject
