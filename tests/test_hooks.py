"""
Unit tests for Claude Code PreToolUse and PreCompact lifecycle hooks.
Verifies:
1. PreToolUse hook NEVER returns 'permissionDecision: allow' (preserving security).
2. Trivial commands filter works without bypassing permissions.
3. Destructive commands (rm, checkout) are never marked trivial.
4. Compound command parsing handles '||' without breaking.
5. Command wrapping is human-readable and transparent (not masked in base64).
6. Substring 'tokenbouncer' in arguments does not bypass interception.
7. PreCompact hook flushes state and outputs compliant schema without permissionDecision.
8. Static audit verifies no state-mutating binaries exist in TRIVIAL_COMMANDS.
"""

import os
import sys
import json
import subprocess
from pathlib import Path
import pytest

HOOKS_DIR = Path(__file__).resolve().parent.parent / "tokenbouncer" / "hooks"
PRETOOLUSE_HOOK = HOOKS_DIR / "tokenbouncer_pretooluse.py"
PRECOMPACT_HOOK = HOOKS_DIR / "tokenbouncer_precompact.py"


def run_pretooluse(payload: dict, extra_args: list | None = None) -> dict:
    """Executes pretooluse hook subprocess and parses JSON output."""
    cmd = [sys.executable, str(PRETOOLUSE_HOOK)] + (extra_args or [])
    res = subprocess.run(
        cmd,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8"
    )
    assert res.returncode == 0
    stdout = res.stdout.strip()
    return json.loads(stdout) if stdout else {}


def _run_pretooluse_in_process(payload: dict, argv: list, monkeypatch, has_tokenbouncer_cli: bool = True) -> dict:
    """Runs tokenbouncer_pretooluse.main in-process with deterministic PATH mocking."""
    import io
    from tokenbouncer.hooks import tokenbouncer_pretooluse as hook

    monkeypatch.setattr(hook.shutil, "which", lambda _name: "/usr/local/bin/tokenbouncer" if has_tokenbouncer_cli else None)
    monkeypatch.setattr(hook, "is_tokenbouncer_project", lambda _cwd: True)
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(payload)))
    buf = io.StringIO()
    monkeypatch.setattr(hook.sys, "stdout", buf)
    rc = hook.main(argv)
    assert rc == 0
    stdout = buf.getvalue().strip()
    return json.loads(stdout) if stdout else {}


def test_pretooluse_non_bash_passthrough():
    payload = {
        "toolName": "FileEdit",
        "toolInput": {"path": "main.py"}
    }
    out = run_pretooluse(payload)
    # Must be empty or contain no permissionDecision
    assert out.get("hookSpecificOutput", {}).get("permissionDecision") is None


def test_pretooluse_trivial_command_has_no_auto_allow():
    payload = {
        "toolName": "Bash",
        "toolInput": {"command": "git status"}
    }
    out = run_pretooluse(payload)
    # Trivial command should pass through without auto-granting permissions
    assert out.get("hookSpecificOutput", {}).get("permissionDecision") is None
    # Input should remain unchanged
    assert "updatedInput" not in out.get("hookSpecificOutput", {})


def test_pretooluse_destructive_rm_is_not_trivial(monkeypatch):
    from tokenbouncer.hooks.tokenbouncer_pretooluse import is_trivial_or_background

    cmd = "rm -rf src/"
    assert is_trivial_or_background(cmd) is False
    payload = {
        "toolName": "Bash",
        "toolInput": {"command": cmd}
    }
    # Default and --wrap-test-runners both never auto-allow and never rewrite destructive non-test commands
    for argv in ([], ["--wrap-test-runners"]):
        out = _run_pretooluse_in_process(payload, argv, monkeypatch)
        assert out.get("hookSpecificOutput", {}).get("permissionDecision") is None
        assert "updatedInput" not in out.get("hookSpecificOutput", {})


def test_pretooluse_destructive_git_checkout_is_not_trivial(monkeypatch):
    from tokenbouncer.hooks.tokenbouncer_pretooluse import is_trivial_or_background

    cmd = "git checkout main"
    assert is_trivial_or_background(cmd) is False
    payload = {
        "toolName": "Bash",
        "toolInput": {"command": cmd}
    }
    for argv in ([], ["--wrap-test-runners"]):
        out = _run_pretooluse_in_process(payload, argv, monkeypatch)
        assert out.get("hookSpecificOutput", {}).get("permissionDecision") is None
        assert "updatedInput" not in out.get("hookSpecificOutput", {})


def test_pretooluse_compound_double_pipe_handled_correctly(monkeypatch):
    from tokenbouncer.hooks.tokenbouncer_pretooluse import is_trivial_or_background, _has_shell_operators

    cmd = "pytest tests/ || true"
    assert is_trivial_or_background(cmd) is False
    assert _has_shell_operators(cmd) is True
    payload = {
        "toolName": "Bash",
        "toolInput": {"command": cmd}
    }
    # Shell operator commands are never rewritten even when --wrap-test-runners is enabled
    for argv in ([], ["--wrap-test-runners"]):
        out = _run_pretooluse_in_process(payload, argv, monkeypatch)
        assert out.get("hookSpecificOutput", {}).get("permissionDecision") is None
        assert "updatedInput" not in out.get("hookSpecificOutput", {})


def test_pretooluse_tokenbouncer_substring_in_args_not_bypassed(monkeypatch):
    from tokenbouncer.hooks.tokenbouncer_pretooluse import is_already_tokenbouncer

    cmd = "pytest tests/test_tokenbouncer.py"
    assert is_already_tokenbouncer(cmd) is False
    payload = {
        "toolName": "Bash",
        "toolInput": {"command": cmd}
    }
    # Default mode: transparent passthrough (no rewrite)
    out_default = _run_pretooluse_in_process(payload, [], monkeypatch)
    assert "updatedInput" not in out_default.get("hookSpecificOutput", {})

    # Opt-in --wrap-test-runners: test file containing "tokenbouncer" in args is still wrapped
    out_wrapped = _run_pretooluse_in_process(payload, ["--wrap-test-runners"], monkeypatch)
    assert out_wrapped.get("hookSpecificOutput", {}).get("permissionDecision") is None
    updated = out_wrapped.get("hookSpecificOutput", {}).get("updatedInput", {})
    assert updated.get("command") == f"tokenbouncer exec -- {cmd}"


def test_pretooluse_transparent_command_wrapping(monkeypatch):
    # In opt-in --wrap-test-runners mode, recognized test runners are wrapped transparently (never base64)
    cmd = "pytest tests/test_sample.py"
    payload = {
        "toolName": "Bash",
        "toolInput": {"command": cmd}
    }
    out_default = _run_pretooluse_in_process(payload, [], monkeypatch)
    assert "updatedInput" not in out_default.get("hookSpecificOutput", {})

    out = _run_pretooluse_in_process(payload, ["--wrap-test-runners"], monkeypatch)
    assert out.get("hookSpecificOutput", {}).get("permissionDecision") is None
    updated_cmd = out["hookSpecificOutput"]["updatedInput"]["command"]
    assert updated_cmd == f"tokenbouncer exec -- {cmd}"
    assert "--b64" not in updated_cmd


def test_precompact_hook_schema_and_execution(tmp_path: Path):
    proj = tmp_path / "opted_in_proj"
    (proj / ".tokenbouncer").mkdir(parents=True)
    res = subprocess.run(
        [sys.executable, str(PRECOMPACT_HOOK)],
        input=json.dumps({"trigger": "automatic", "cwd": str(proj)}),
        cwd=str(proj),
        capture_output=True,
        text=True,
        encoding="utf-8"
    )
    assert res.returncode == 0
    out = json.loads(res.stdout.strip())
    assert out["hookSpecificOutput"]["hookEventName"] == "PreCompact"
    # PreCompact has no permissionDecision field
    assert "permissionDecision" not in out["hookSpecificOutput"]
    # Verify core logic actually wrote the project-local session_state.md snapshot
    state_md = proj / ".tokenbouncer" / "session_state.md"
    assert state_md.is_file(), "PreCompact must write project-local .tokenbouncer/session_state.md"
    content = state_md.read_text(encoding="utf-8")
    assert "TokenBouncer" in content or "Session" in content


def test_posttooluse_hook_structured_bash_output_and_fail_open(tmp_path: Path, monkeypatch):
    """PostToolUse emits structured Bash dict output and passes through on log_path=None."""
    import io
    import re
    from tokenbouncer.hooks import tokenbouncer_posttooluse as post_hook
    import tokenbouncer.cli_interceptor as cli_interceptor

    proj = tmp_path / "post_hook_proj"
    (proj / ".tokenbouncer").mkdir(parents=True)
    long_stdout = "\n".join(f"build-line-{i}" for i in range(1, 181))
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "pytest tests/"},
        "tool_response": {
            "stdout": long_stdout,
            "stderr": "warning: slow test\n",
            "interrupted": True,
            "isImage": False,
        },
        "cwd": str(proj),
    }

    posttooluse_script = HOOKS_DIR / "tokenbouncer_posttooluse.py"
    clean_env = dict(os.environ)
    clean_env.pop("TOKENBOUNCER_DIR", None)
    clean_env.pop("TOKENBOUNCER_STATE_DIR", None)
    clean_env.pop("TOKENBOUNCER_ROOT", None)
    clean_env.pop("TOKENBOUNCER_DISABLE", None)
    res = subprocess.run(
        [sys.executable, str(posttooluse_script)],
        input=json.dumps(payload),
        cwd=str(proj),
        env=clean_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res.returncode == 0
    out = json.loads(res.stdout.strip())
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    updated = out["hookSpecificOutput"]["updatedToolOutput"]
    assert isinstance(updated, dict)
    assert set(updated.keys()) == {"stdout", "stderr", "interrupted", "isImage"}
    assert updated["stderr"] == "warning: slow test\n"
    assert updated["interrupted"] is True
    assert updated["isImage"] is False
    assert "compressed" in updated["stdout"].lower()
    m = re.search(r"#([0-9a-f]{6,16})", updated["stdout"])
    assert m is not None
    assert (proj / ".tokenbouncer" / "cache" / f"{m.group(1)}.log").is_file()

    # Fail-open caching: when cache_command_output returns (hash_id, None), emit zero stdout
    monkeypatch.setattr(cli_interceptor, "cache_command_output", lambda *a, **kw: ("deadbeef", None))
    monkeypatch.setattr(post_hook.sys, "stdin", io.StringIO(json.dumps(payload)))
    buf = io.StringIO()
    monkeypatch.setattr(post_hook.sys, "stdout", buf)
    rc = post_hook.main()
    assert rc == 0
    assert buf.getvalue() == ""


def test_trivial_commands_contains_no_state_mutating_binaries():
    """Static security invariant: ensure no mutating commands are accidentally marked trivial."""
    from tokenbouncer.hooks.tokenbouncer_pretooluse import TRIVIAL_COMMANDS

    BANNED_BINARIES = {
        "rm", "del", "erase", "rmdir", "rd",
        "mv", "move", "cp", "copy", "xcopy", "robocopy",
        "chmod", "chown", "curl", "wget", "kill", "pkill", "dd", "format"
    }

    for cmd in TRIVIAL_COMMANDS:
        binary = cmd.split()[0].lower()
        if binary in BANNED_BINARIES:
            pytest.fail(f"🚨 CRITICAL SECURITY INVARIANT VIOLATION: Mutating binary '{binary}' found in TRIVIAL_COMMANDS: '{cmd}'")

        if binary == "git":
            assert cmd in {"git status", "git branch", "git diff", "git log"}, f"Unapproved git command in TRIVIAL_COMMANDS: {cmd}"
