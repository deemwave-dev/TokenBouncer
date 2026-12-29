"""Focused regression tests for TokenBouncer v3.2.4 (P1 blockers & P2 quality fixes)."""

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from tokenbouncer import adr_generator, cli_interceptor, dashboard
from tokenbouncer import install as install_mod
from tokenbouncer.hooks import (
    tokenbouncer_posttooluse as posttooluse_hook,
    tokenbouncer_posttooluse_failure as posttooluse_failure_hook,
    tokenbouncer_pretooluse as pretooluse_hook,
)
from tokenbouncer.meter import sanitize_secrets
from tokenbouncer.state_db import StateDB


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True, stdin=subprocess.DEVNULL)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, stdin=subprocess.DEVNULL)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, stdin=subprocess.DEVNULL)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True, stdin=subprocess.DEVNULL)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True, stdin=subprocess.DEVNULL)


# ---------------------------------------------------------------------------
# P1-1: Clean-room wheel packaging, config writes, init --global, uvx stability
# ---------------------------------------------------------------------------

def test_save_config_always_writes_to_home_never_package_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    fake_site_pkg = tmp_path / "site-packages" / "tokenbouncer"
    fake_site_pkg.mkdir(parents=True)
    vault = tmp_path / "vault"

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(install_mod, "PACKAGE_ROOT", fake_site_pkg)
    monkeypatch.setattr(install_mod, "PROJECT_ROOT", fake_site_pkg)

    install_mod.save_config(vault, dry_run=False)

    expected_cfg = fake_home / ".tokenbouncer" / "config.json"
    assert expected_cfg.is_file()
    data = json.loads(expected_cfg.read_text(encoding="utf-8"))
    assert data["vault_path"] == str(vault)
    assert not (fake_site_pkg / ".tokenbouncer").exists()


def test_run_install_global_succeeds_without_pyproject_in_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir(exist_ok=True)
    temp_cwd = tmp_path / "empty_temp_cwd"
    temp_cwd.mkdir()
    fake_pkg = tmp_path / "site-packages" / "tokenbouncer"
    fake_pkg.mkdir(parents=True)
    (fake_pkg / "__init__.py").write_text("__version__ = '3.2.4'\n", encoding="utf-8")
    (fake_pkg / "server.py").write_text("# server\n", encoding="utf-8")
    (fake_pkg / "RULES_TEMPLATE.md").write_text("# rules\n", encoding="utf-8")
    hooks_src = fake_pkg / "hooks"
    hooks_src.mkdir()
    for name in (
        "tokenbouncer_pretooluse.py",
        "tokenbouncer_posttooluse.py",
        "tokenbouncer_posttooluse_failure.py",
        "tokenbouncer_precompact.py",
        "tokenbouncer_userpromptsubmit.py",
    ):
        (hooks_src / name).write_text("# hook\n", encoding="utf-8")

    perm_bin = fake_home / ".tokenbouncer" / "bin"
    monkeypatch.chdir(temp_cwd)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(install_mod, "PACKAGE_ROOT", fake_pkg)
    monkeypatch.setattr(install_mod, "PROJECT_ROOT", fake_pkg)
    monkeypatch.setattr(install_mod, "PERMANENT_BIN_DIR", perm_bin)
    monkeypatch.setattr(install_mod, "PERMANENT_SERVER_PATH", perm_bin / "tokenbouncer" / "server.py")
    monkeypatch.setattr(install_mod, "verify_python_import", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(install_mod.shutil, "which", lambda _name: "/fake/bin/tokenbouncer")

    pip_called = []
    real_run = install_mod.subprocess.run

    def _spy_run(cmd, *a, **kw):
        if isinstance(cmd, list) and "pip" in cmd:
            pip_called.append(cmd)
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(install_mod.subprocess, "run", _spy_run)

    rc = install_mod.run_install(dry_run=False, custom_vault=str(tmp_path / "my_vault"))
    assert rc == 0
    assert pip_called == []
    assert (fake_home / ".tokenbouncer" / "config.json").is_file()
    assert not (fake_pkg / ".tokenbouncer").exists()
    assert (fake_home / ".tokenbouncer" / "Dashboard.html").is_file()
    assert not (temp_cwd / "Dashboard.html").exists()


def test_uvx_ephemeral_detection_and_stable_mcp_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ephemeral_paths = [
        r"C:\Users\username\AppData\Local\uv\cache\archive-v0\abc123\Scripts\python.exe",
        r"C:\Users\username\AppData\Local\uv\cache\environments-v2\tokenbouncer-xyz\Scripts\python.exe",
        "/Users/username/Library/Caches/uv/archive-v0/abc123/bin/python",
        "/home/username/.cache/uv/environments-v2/abc123/bin/python",
    ]
    for p in ephemeral_paths:
        assert install_mod.is_ephemeral_uvx_path(p) is True, f"Should detect ephemeral path: {p}"

    permanent_paths = [
        r"C:\Users\username\AppData\Roaming\uv\tools\tokenbouncer\Scripts\python.exe",
        "/home/username/.local/share/uv/tools/tokenbouncer/bin/python",
        r"C:\Antigravity\TokenBouncer\.venv\Scripts\python.exe",
        "/usr/bin/python3",
    ]
    for p in permanent_paths:
        assert install_mod.is_ephemeral_uvx_path(p) is False, f"Should not flag permanent path: {p}"

    # Custom UV_CACHE_DIR detection
    custom_cache = tmp_path / "custom_uv_cache"
    monkeypatch.setenv("UV_CACHE_DIR", str(custom_cache))
    assert install_mod.is_ephemeral_uvx_path(str(custom_cache / "archive-v0" / "x" / "python")) is True
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)

    # init_project under ephemeral uvx emits stable `uvx --from tokenbouncer tokenbouncer serve`
    proj = tmp_path / "uvx_proj"
    _init_git_repo(proj)
    fake_uvx_py = "/home/username/.cache/uv/archive-v0/deadbeef/bin/python"
    monkeypatch.setattr(install_mod.sys, "executable", fake_uvx_py)
    monkeypatch.setattr(install_mod.sys, "argv", ["/home/username/.cache/uv/archive-v0/deadbeef/bin/tokenbouncer", "init"])
    monkeypatch.setattr(install_mod, "_has_global_rules_installed", lambda: True)

    rc = install_mod.init_project(target_dir=proj, update_rules=False)
    assert rc == 0

    mcp_cfg = json.loads((proj / ".mcp.json").read_text(encoding="utf-8"))
    tb = mcp_cfg["mcpServers"]["tokenbouncer"]
    assert tb["command"] == "uvx"
    assert tb["args"] == ["--from", "tokenbouncer", "tokenbouncer", "serve"]
    assert "archive-v0" not in json.dumps(tb)

    out = capsys.readouterr().out
    assert "uv tool install tokenbouncer" in out
    assert "pip install tokenbouncer" in out


def test_packaged_assets_and_templates_resolution_without_repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Verify packaged template fallback via importlib.resources works when filesystem candidates are absent
    empty_dir = tmp_path / "no_repo"
    empty_dir.mkdir()
    monkeypatch.setattr(adr_generator, "_resolve_templates_dir", lambda cwd=None: empty_dir)
    monkeypatch.setattr(adr_generator, "_read_packaged_template", lambda name: f"# packaged {name}" if name == "spec.md" else None)
    assert adr_generator._load_template("spec", cwd=str(empty_dir)) == "# packaged spec.md"

    # Verify _get_banner_assets returns non-empty data URIs for all 5 banner assets
    bg, club, rest, stop, go = dashboard._get_banner_assets()
    for asset in (bg, club, rest, stop, go):
        assert asset.startswith("data:image/")


# ---------------------------------------------------------------------------
# P1-2: Pre-cache sanitize_secrets coverage (DB/broker URIs, special chars, multi-@, ReDoS)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "uri,secret_fragment",
    [
        ("postgresql://admin:s3cr3tPass@db.internal:5432/prod", "s3cr3tPass"),
        ("postgres://app:p!@#$%^&*~+=/?.@pg.example.com:5432/app?sslmode=require", "p!@#$%^&*~+=/?.") ,
        ("mysql://root:my@weird@pass!@10.0.0.5:3306/shop", "weird@pass!"),
        ("redis://:onlypass!@#/?~+=@redis.local:6379/0", "onlypass"),
        ("rediss://default:tok@en+1/2?3@cache.upstash.io:6379", "tok@en+1/2?3"),
        ("mongodb://svc:p@ss@word!@m1.local:27017,m2.local:27017/app?replicaSet=rs0", "ss@word!"),
        ("mongodb+srv://user:p@ss/w?rd=1&x=2@cluster0.abc.mongodb.net/prod", "w?rd=1&x=2"),
        ("amqp://guest:g!u@e#s$t%@^&*~+=/?@rabbit.local:5672/%2f", "g!u@e#s$t%"),
        ("amqps://broker_u:sec@ret@mq.cloud:5671/vhost", "sec@ret"),
        ("https" + "://alice:p@ss!word/abc?x=1@api.example.com/v1/items", "p@ss!word/abc?x=1"),
    ],
)
def test_sanitize_secrets_masks_db_and_broker_uris_and_special_passwords(uri: str, secret_fragment: str) -> None:
    line = f"Connecting to {uri} now"
    cleaned = sanitize_secrets(line)
    assert secret_fragment not in cleaned
    assert "[REDACTED]@" in cleaned
    # Host portion remains readable for debugging
    host_tail = uri.rsplit("@", 1)[1]
    assert host_tail in cleaned


def test_sanitize_secrets_preserves_non_credential_at_urls_and_no_redos() -> None:
    benign = "GET https://example.com/users/alice@example.com HTTP/1.1"
    assert sanitize_secrets(benign) == benign

    # ReDoS resistance check: 100k '@' characters must complete in linear time
    adversarial = "postgresql://user:" + ("@" * 100_000) + "db.example.com:5432/app"
    t0 = time.monotonic()
    cleaned = sanitize_secrets(adversarial)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert cleaned == "postgresql://[REDACTED]@db.example.com:5432/app"


# ---------------------------------------------------------------------------
# P1-3: bouncer_run cooperative guardrails
# ---------------------------------------------------------------------------

def test_bouncer_run_blocks_cmd_c_and_cmd_k(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    for bad in (
        "cmd /c echo hi",
        "CMD /C whoami",
        "cmd.exe /c dir",
        r"C:\Windows\System32\cmd.exe /K echo hi",
        "cmd /k ver",
        "cmd /cwhoami",
    ):
        out, rc = cli_interceptor.run_command_pruned(bad, cwd=str(repo))
        assert rc != 0, f"Expected block for {bad}"
        assert "Access Denied" in out


def test_bouncer_run_blocks_git_grep_no_index(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    for bad in (
        "git grep --no-index x",
        "git -C . grep --no-index x",
        "git --no-index grep x",
    ):
        out, rc = cli_interceptor.run_command_pruned(bad, cwd=str(repo))
        assert rc != 0, f"Expected block for {bad}"
        assert "Access Denied" in out


def test_bouncer_run_blocks_non_git_path_traversal(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    for bad in (
        f'"{sys.executable}" ../outside.py',
        "pytest ../other_repo/tests",
        r"ruff check ..\outside.py",
        "ruff check --config=../pyproject.toml .",
    ):
        out, rc = cli_interceptor.run_command_pruned(bad, cwd=str(repo))
        assert rc != 0, f"Expected block for {bad}"
        assert "Access Denied" in out

    # Git revision range `HEAD..HEAD` has no parent traversal and stays allowed
    out_ok, rc_ok = cli_interceptor.run_command_pruned("git diff HEAD..HEAD", cwd=str(repo))
    assert rc_ok == 0
    assert "Access Denied" not in out_ok


def test_bouncer_run_posix_shlex_preserves_backslashes_for_guardrails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercises the POSIX (`os.name != 'nt'` / `shlex.split`) path even when running on Windows."""
    import shlex

    # 1. Verify _split_command_to_argv uses POSIX shlex when os.name != 'nt' (scoped context so Windows pathlib stays intact)
    with monkeypatch.context() as m:
        m.setattr(cli_interceptor.os, "name", "posix")
        assert cli_interceptor._split_command_to_argv(r"ruff check ..\outside.py") == ["ruff", "check", "..outside.py"]
        assert cli_interceptor._split_command_to_argv(r"C:\Windows\System32\cmd.exe /K echo hi") == [
            "C:WindowsSystem32cmd.exe", "/K", "echo", "hi"
        ]

    # 2. Verify _normalize_exe_name handles Windows backslash paths on every platform
    assert cli_interceptor._normalize_exe_name(r"C:\Windows\System32\cmd.exe") == "cmd"
    assert cli_interceptor._normalize_exe_name("/usr/bin/python3") == "python3"

    # 3. End-to-end run_command_pruned with POSIX shlex.split active
    repo = tmp_path / "posix_repo"
    _init_git_repo(repo)

    def _posix_split(cmd):
        if isinstance(cmd, (list, tuple)):
            return [str(a) for a in cmd]
        return shlex.split(cmd.strip(), posix=True)

    monkeypatch.setattr(cli_interceptor, "_split_command_to_argv", _posix_split)

    py_posix = sys.executable.replace("\\", "/")
    blocked_commands = (
        "cmd /c echo hi",
        "CMD /C whoami",
        "cmd.exe /c dir",
        r"C:\Windows\System32\cmd.exe /K echo hi",
        [r"C:\Windows\System32\cmd.exe", "/K", "echo", "hi"],
        f'"{py_posix}" ../outside.py',
        "pytest ../other_repo/tests",
        r"ruff check ..\outside.py",
        "ruff check --config=../pyproject.toml .",
        r"ruff check --config=..\pyproject.toml .",
        r"ruff check ..\outside.py it\'s",
        r"pytest .ssh\id_rsa",
    )
    for bad in blocked_commands:
        out, rc = cli_interceptor.run_command_pruned(bad, cwd=str(repo))
        assert rc != 0, f"Expected POSIX guardrail block for {bad!r}, got rc={rc}, out={out!r}"
        assert "Access Denied" in out, f"Expected Access Denied for {bad!r}, got {out!r}"

    # Legitimate commands still parse and execute cleanly under POSIX splitting
    out_log, rc_log = cli_interceptor.run_command_pruned('git log -n 1 --format="%H %s"', cwd=str(repo))
    assert rc_log == 0
    assert "Access Denied" not in out_log


def test_bouncer_run_blocks_windows_batch_delayed_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    # Direct .cmd / .bat invocation with !VAR!
    for bad in (
        "deploy.bat !SECRET!",
        'tool.cmd "--arg=!PATH!"',
        ["script.cmd", "foo!API_KEY!bar"],
    ):
        assert cli_interceptor.detect_shell_operator(bad) is not None
        out, rc = cli_interceptor.run_command_pruned(bad, cwd=str(repo))
        assert rc == 2
        assert "Shell Operator Not Supported" in out

    # Resolved executable ending in .cmd (e.g. npm -> npm.cmd on Windows)
    monkeypatch.setattr(cli_interceptor.shutil, "which", lambda _name: r"C:\tools\npm.cmd")
    out, rc = cli_interceptor.run_command_pruned("npm run !EVIL_VAR!", cwd=str(repo))
    assert rc == 2
    assert "Shell Operator Not Supported" in out


def test_bouncer_run_blocks_sensitive_git_pathspec_globs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    for bad in (
        "git ls-files *.env",
        "git diff -- .env*",
        "git log -p -- *secret*",
        "git status *credential*",
        "git ls-files *.pem",
        "git diff -- *.key",
        "git ls-files id_rsa*",
        "git diff :(glob)**/*.env",
        "git ls-files :(icase)*secret*",
    ):
        out, rc = cli_interceptor.run_command_pruned(bad, cwd=str(repo))
        assert rc != 0, f"Expected block for {bad}"
        assert "Access Denied" in out

    # Benign git pathspec globs and .env.example remain allowed
    out_py, rc_py = cli_interceptor.run_command_pruned("git ls-files *.py", cwd=str(repo))
    assert rc_py == 0
    assert "Access Denied" not in out_py


# ---------------------------------------------------------------------------
# P1-4: Windows quoted argument splitting
# ---------------------------------------------------------------------------

def test_split_command_to_argv_windows_quotes_and_backslashes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_interceptor.os, "name", "nt")

    assert cli_interceptor._split_command_to_argv('git log -n 5 --format="%H %s"') == [
        "git", "log", "-n", "5", "--format=%H %s",
    ]
    assert cli_interceptor._split_command_to_argv('tool --output="my dir/out.txt" --verbose') == [
        "tool", "--output=my dir/out.txt", "--verbose",
    ]
    assert cli_interceptor._split_command_to_argv(r'type "C:\Users\username\my dir\file.txt"') == [
        "type", r"C:\Users\username\my dir\file.txt",
    ]
    assert cli_interceptor._split_command_to_argv(r'tool --path="C:\Users\username\my dir\file.txt"') == [
        "tool", r"--path=C:\Users\username\my dir\file.txt",
    ]
    assert cli_interceptor._split_command_to_argv(r'tool "C:\Users\username\my dir\\"') == [
        "tool", "C:\\Users\\username\\my dir\\",
    ]
    assert cli_interceptor._split_command_to_argv("""git commit -m "don't fail" --author='Jane "J" Doe'""") == [
        "git", "commit", "-m", "don't fail", '--author=Jane "J" Doe',
    ]
    assert cli_interceptor._split_command_to_argv('echo "say \\"hi\\""') == [
        "echo", 'say "hi"',
    ]
    with pytest.raises(ValueError):
        cli_interceptor._split_command_to_argv('git log --format="%H %s')


# ---------------------------------------------------------------------------
# P1-5: Circuit Breaker / Thrash Guard key parity & tmp_path normalization
# ---------------------------------------------------------------------------

def test_cli_interceptor_circuit_breaker_key_parity_on_sanitized_command(tmp_path: Path) -> None:
    repo = tmp_path / "cb_repo"
    _init_git_repo(repo)
    (repo / ".tokenbouncer").mkdir()

    # Command contains an inline secret token so sanitize_secrets rewrites the command string
    fake_tok = "supersecret" + "123456"
    cmd = f'"{sys.executable}" -c "import sys; print(\'boom\'); sys.exit(1)" --token={fake_tok}'

    out1, rc1 = cli_interceptor.run_command_pruned(cmd, cwd=str(repo), session_id="cb-parity")
    assert rc1 == 1
    assert "CIRCUIT BREAKER TRIPPED" not in out1

    out2, rc2 = cli_interceptor.run_command_pruned(cmd, cwd=str(repo), session_id="cb-parity")
    assert rc2 == 1
    assert "2/3 strikes" in out2

    # Strike 3 MUST trip pre-execution despite command containing a sanitized secret
    out3, rc3 = cli_interceptor.run_command_pruned(cmd, cwd=str(repo), session_id="cb-parity")
    assert rc3 == 1
    assert "CIRCUIT BREAKER TRIPPED" in out3
    assert "supersecret123456" not in out3


def test_hooks_circuit_breaker_key_parity_on_sanitized_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "hook_repo"
    _init_git_repo(repo)
    (repo / ".tokenbouncer").mkdir()

    secret_cmd = "psql postgresql://admin:s3cr3tPass!@db.local:5432/app -c select1"
    session_id = "hook-parity-sess"

    def _run_hook(mod, payload):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        return mod.main()

    fail_payload = {
        "tool_name": "Bash",
        "tool_input": {"command": secret_cmd},
        "cwd": str(repo),
        "session_id": session_id,
        "exit_code": 1,
        "error": "FATAL: password authentication failed",
    }
    pre_payload = {
        "tool_name": "Bash",
        "tool_input": {"command": secret_cmd},
        "cwd": str(repo),
        "session_id": session_id,
    }

    assert _run_hook(posttooluse_failure_hook, fail_payload) == 0
    assert _run_hook(posttooluse_failure_hook, fail_payload) == 0

    # PreToolUse MUST block Strike 3 using the same sanitized key, and never leak the password
    rc_pre = _run_hook(pretooluse_hook, pre_payload)
    err_out = capsys.readouterr().err
    assert rc_pre == 2
    assert "Circuit Breaker" in err_out
    assert "s3cr3tPass!" not in err_out

    # PostToolUse success MUST reset the same sanitized key so subsequent PreToolUse passes
    ok_payload = {
        "tool_name": "Bash",
        "tool_input": {"command": secret_cmd},
        "cwd": str(repo),
        "session_id": session_id,
        "tool_response": {"stdout": "ok", "stderr": ""},
    }
    assert _run_hook(posttooluse_hook, ok_payload) == 0
    assert _run_hook(pretooluse_hook, pre_payload) == 0


def test_normalize_error_strips_pytest_and_temp_path_segments() -> None:
    err_a = (
        r"AssertionError: file missing at "
        r"C:\Users\username\AppData\Local\Temp\pytest-of-alice\pytest-42\test_run0\out.txt "
        r"and /tmp/tmpAbCd1234/sub/data.json"
    )
    err_b = (
        r"AssertionError: file missing at "
        r"C:\Users\username\AppData\Local\Temp\pytest-of-bob\pytest-99\test_run0\out.txt "
        r"and /tmp/tmpXyZw9876/sub/data.json"
    )
    norm_a = StateDB.normalize_error(err_a)
    norm_b = StateDB.normalize_error(err_b)
    assert norm_a == norm_b
    assert "pytest-<N>" in norm_a
    assert "pytest-of-<USER>" in norm_a
    assert "<TMP>" in norm_a

    # macOS /var/folders/.../T/tmpXXXX and Windows Temp\tmpXXXX
    mac_a = StateDB.normalize_error("OSError: /private/var/folders/ab/cd/T/tmp9a8b7c/file.py")
    mac_b = StateDB.normalize_error("OSError: /private/var/folders/ab/cd/T/tmp1z2y3x/file.py")
    assert mac_a == mac_b

    win_a = StateDB.normalize_error(r"OSError: C:\Temp\tmp1234abcd\file.py")
    win_b = StateDB.normalize_error(r"OSError: C:\Temp\tmp9999zzzz\file.py")
    assert win_a == win_b

    # Non-temp project paths/identifiers must NOT be corrupted
    proj_err = "ImportError: cannot import tmp_config from src/tmp_config.py"
    assert StateDB.normalize_error(proj_err) == proj_err


# ---------------------------------------------------------------------------
# P2-1: Option A vs Option B independence & cold bouncer_peek("#<hash>") from cwd=~
# ---------------------------------------------------------------------------

def test_cold_bouncer_peek_hash_from_home_after_pretooluse_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir(exist_ok=True)
    repo = tmp_path / "target_repo"
    _init_git_repo(repo)
    (repo / ".tokenbouncer").mkdir()

    # Clear TOKENBOUNCER_DIR / TOKENBOUNCER_ROOT so production home/workspace resolution runs
    monkeypatch.delenv("TOKENBOUNCER_DIR", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_ROOT", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    cmd = "pytest tests/test_broken.py"
    session_id = "cold-peek-sess"

    def _run_hook(mod, payload):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        return mod.main()

    fail_payload = {
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "cwd": str(repo),
        "session_id": session_id,
        "exit_code": 1,
        "error": "AssertionError: expected 42 got 0\nDETAILED_TRACE_MARKER_999",
    }
    assert _run_hook(posttooluse_failure_hook, fail_payload) == 0
    assert _run_hook(posttooluse_failure_hook, fail_payload) == 0

    # PreToolUse blocks Attempt 3 and emits #<hash>
    pre_payload = {
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "cwd": str(repo),
        "session_id": session_id,
    }
    err_buf = io.StringIO()
    with patch.object(sys, "stderr", err_buf):
        rc_pre = _run_hook(pretooluse_hook, pre_payload)
    assert rc_pre == 2
    stderr_text = err_buf.getvalue()
    import re
    m = re.search(r"#([0-9a-f]{8})", stderr_text)
    assert m is not None, f"Expected #hash in PreToolUse stderr: {stderr_text}"
    hash_ref = f"#{m.group(1)}"

    # Simulate a cold MCP server whose process cwd is ~ (outside repo root)
    monkeypatch.chdir(fake_home)
    from tokenbouncer.config import reset_session_project_root
    reset_session_project_root()

    # Both explicit cwd="~" and cwd=None (with process cwd=~) must resolve the cached log!
    out_tilde = cli_interceptor.peek_target(hash_ref, cwd="~")
    assert "DETAILED_TRACE_MARKER_999" in out_tilde
    assert "Access Denied" not in out_tilde

    out_none = cli_interceptor.peek_target(hash_ref, cwd=None)
    assert "DETAILED_TRACE_MARKER_999" in out_none
    assert "Access Denied" not in out_none

    # Cold peek must also have reset the blocked repo's circuit breaker
    assert _run_hook(pretooluse_hook, pre_payload) == 0


def test_trusted_cache_log_path_rejects_arbitrary_files(tmp_path: Path) -> None:
    secret_file = tmp_path / "secret.log"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")
    assert cli_interceptor._is_trusted_cache_log_path(secret_file) is False

    valid_cache = tmp_path / ".tokenbouncer" / "cache" / "abcd1234.log"
    valid_cache.parent.mkdir(parents=True)
    valid_cache.write_text("ok", encoding="utf-8")
    assert cli_interceptor._is_trusted_cache_log_path(valid_cache) is True


# ---------------------------------------------------------------------------
# P2-2: Failure Pruner fidelity (chained exceptions & multi-failure pytest)
# ---------------------------------------------------------------------------

def test_failure_pruner_preserves_chained_python_exception_root_cause() -> None:
    # 1. Direct cause (`raise ... from e`) with >60 lines so pruning actively runs
    lines = ["Starting app..."]
    lines.append("Traceback (most recent call last):")
    for i in range(1, 25):
        lines.append(f'  File "src/db_{i}.py", line {i * 3}, in step_{i}')
        lines.append(f"    call_step_{i}()")
    lines.append("ConnectionRefusedError: ROOT_CAUSE_PORT_5432_CLOSED")
    lines.append("The above exception was the direct cause of the following exception:")
    lines.append("Traceback (most recent call last):")
    for i in range(1, 25):
        lines.append(f'  File "src/app_{i}.py", line {i * 2}, in boot_{i}')
        lines.append(f"    boot_step_{i}()")
    lines.append("RuntimeError: OUTER_WRAPPER_STARTUP_FAILED")

    extracted = cli_interceptor._extract_failing_context(lines)
    assert "ConnectionRefusedError: ROOT_CAUSE_PORT_5432_CLOSED" in extracted
    assert "The above exception was the direct cause of the following exception:" in extracted
    assert "RuntimeError: OUTER_WRAPPER_STARTUP_FAILED" in extracted

    # 2. Implicit context (`During handling of the above exception...`)
    lines2 = [
        "Traceback (most recent call last):",
        '  File "a.py", line 10, in parse',
        "    int('bad')",
        "ValueError: ROOT_INVALID_LITERAL",
        "During handling of the above exception, another exception occurred:",
        "Traceback (most recent call last):",
        '  File "b.py", line 20, in cleanup',
        "    close_handle()",
        "OSError: CLEANUP_FAILED",
    ]
    extracted2 = cli_interceptor._extract_failing_context(lines2)
    assert "ValueError: ROOT_INVALID_LITERAL" in extracted2
    assert "During handling of the above exception, another exception occurred:" in extracted2
    assert "OSError: CLEANUP_FAILED" in extracted2


def test_failure_pruner_preserves_all_middle_failing_pytest_tests() -> None:
    # Build realistic multi-failure pytest output with 10 verbose failing tests
    lines = ["=================================== FAILURES ==================================="]
    for i in range(1, 11):
        lines.append(f"_________________________________ test_case_{i} _________________________________")
        lines.append(f"    def test_case_{i}():")
        lines.append(f"        val = compute({i})")
        lines.append(f">       assert val == {i * 10}")
        lines.append(f"E       assert {i} == {i * 10}")
        lines.append(f"tests/test_suite.py:{i * 10}: AssertionError")
        lines.append("---------------------------- Captured stdout call -----------------------------")
        for j in range(15):
            lines.append(f"noisy stdout line {j} for test {i}")
    lines.append("=========================== short test summary info ===========================")
    for i in range(1, 11):
        lines.append(f"FAILED tests/test_suite.py::test_case_{i} - assert {i} == {i * 10}")
    lines.append("============================== 10 failed in 0.42s ==============================")

    extracted = cli_interceptor._extract_failing_context(lines)
    # EVERY SINGLE failing test (including middle tests 4..7) MUST be preserved!
    for i in range(1, 11):
        assert f"test_case_{i}" in extracted, f"Middle failing test test_case_{i} was dropped!"
    assert "10 failed" in extracted


# ---------------------------------------------------------------------------
# P2-3: Untracked files >256 KB hashing (head + tail + size + mtime_ns)
# ---------------------------------------------------------------------------

def test_large_untracked_file_tail_edit_invalidates_fingerprint_and_allows_attempt_3(tmp_path: Path) -> None:
    from tokenbouncer.state_db import compute_working_tree_fingerprint

    repo = tmp_path / "large_untracked_repo"
    _init_git_repo(repo)
    (repo / ".tokenbouncer").mkdir()

    big_file = repo / "new_module.py"
    # > 256 KB (320 KB) untracked file
    prefix = b"# " + (b"A" * 300_000) + b"\n"
    suffix_v1 = b"def answer(): return 111111\n"
    suffix_v2 = b"def answer(): return 222222\n"  # exact same byte length!
    assert len(suffix_v1) == len(suffix_v2)

    big_file.write_bytes(prefix + suffix_v1)
    assert big_file.stat().st_size > 262_144
    fp1 = compute_working_tree_fingerprint(str(repo))
    assert fp1 != ""

    # Same-size edit at the very end (>256 KB offset) MUST change the fingerprint
    big_file.write_bytes(prefix + suffix_v2)
    fp2 = compute_working_tree_fingerprint(str(repo))
    assert fp2 != fp1

    # End-to-end: 2 failures + tail edit on >256 KB untracked file -> Attempt 3 MUST be allowed to run!
    db = StateDB(cwd=str(repo))
    db.record_command_attempt("pytest", 1, "AssertionError: 111111", session_id="s1", cwd=str(repo))
    db.record_command_attempt("pytest", 1, "AssertionError: 111111", session_id="s1", cwd=str(repo))
    # Untouched -> Strike 3 blocked
    assert db.get_circuit_breaker_state("pytest", session_id="s1", cwd=str(repo))["should_block"] is True

    # Edit near end of >256 KB untracked file -> Attempt 3 allowed!
    big_file.write_bytes(prefix + b"def answer(): return 333333\n")
    cb_after_edit = db.get_circuit_breaker_state("pytest", session_id="s1", cwd=str(repo))
    assert cb_after_edit["worktree_changed"] is True
    assert cb_after_edit["should_block"] is False


# ---------------------------------------------------------------------------
# P2-4: tokenbouncer check accuracy
# ---------------------------------------------------------------------------

def test_diagnostics_passes_after_local_init_without_claude_dir_and_checks_all_5_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tokenbouncer import diagnostics

    fake_home = tmp_path / "home_no_claude"
    fake_home.mkdir(exist_ok=True)
    proj = tmp_path / "local_init_proj"
    _init_git_repo(proj)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.chdir(proj)
    assert install_mod.init_project(target_dir=proj, update_rules=False) == 0
    assert not (fake_home / ".claude").exists()

    # 1. Valid project-local init with no ~/.claude -> run_diagnostics passes (all_passed=True)
    res = diagnostics.run_diagnostics(verbose=False)
    assert res["all_passed"] is True

    # 2. No outdated `/30` denominator in StateDB check output
    ok_db, msg_db = diagnostics.check_state_db()
    assert ok_db is True
    assert "/30" not in msg_db

    # 3. When ~/.claude exists, ALL 5 hooks are verified (PostToolUse & PostToolUseFailure cannot be missing)
    claude_dir = fake_home / ".claude"
    hooks_dir = claude_dir / "hooks"
    hooks_dir.mkdir(parents=True)
    settings_file = claude_dir / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"matcher": "Bash", "hooks": []}],
                    "PreCompact": [{"matcher": "*", "hooks": []}],
                    "UserPromptSubmit": [{"matcher": "*", "hooks": []}],
                }
            }
        ),
        encoding="utf-8",
    )
    ok_reg, msg_reg = diagnostics.check_hook_registrations()
    assert ok_reg is False
    assert "PostToolUse" in msg_reg
    assert "PostToolUseFailure" in msg_reg

    for fname in ("tokenbouncer_pretooluse.py", "tokenbouncer_precompact.py", "tokenbouncer_userpromptsubmit.py"):
        (hooks_dir / fname).write_text("# stub\n", encoding="utf-8")
    ok_scr, msg_scr = diagnostics.check_hook_scripts()
    assert ok_scr is False
    assert "tokenbouncer_posttooluse.py" in msg_scr
    assert "tokenbouncer_posttooluse_failure.py" in msg_scr


# ---------------------------------------------------------------------------
# P2-5: Targeted cleanup (band --web, obsidian_enabled hints, 24 KB UTF-8 cap, reset <session_id>)
# ---------------------------------------------------------------------------

def test_band_web_flag_removed() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "tokenbouncer.cli", "band", "--help"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0
    assert "--web" not in proc.stdout
    assert "deck.html" not in proc.stdout


def test_obsidian_enabled_hints_accurate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tokenbouncer.vault_recall import recall_vault

    monkeypatch.delenv("TOKENBOUNCER_OBSIDIAN_ENABLED", raising=False)
    adr_msg = adr_generator.log_decision("Title", "Summary", cwd=str(tmp_path))
    recall_msg = recall_vault("architecture")

    for msg in (adr_msg, recall_msg):
        assert "obsidian.enabled" not in msg
        assert "obsidian_enabled" in msg


def test_local_scout_caps_output_by_utf8_byte_length(tmp_path: Path) -> None:
    from tokenbouncer.local_scout import scout_file

    repo = tmp_path / "utf8_scout_repo"
    _init_git_repo(repo)
    # Create a Python file whose AST structural output has < 24,000 chars but > 24,576 UTF-8 bytes
    # Each emoji is 1 Python char = 4 UTF-8 bytes!
    lines = []
    for i in range(400):
        # 20 emojis = 20 chars = 80 UTF-8 bytes per docstring -> 400 * ~100 bytes > 40 KB while chars < 16k
        lines.append(f"def fn_{i}():")
        lines.append(f'    """{"🚀" * 20} item {i}"""')
        lines.append("    return 1")
    big_utf8 = repo / "unicode_mod.py"
    big_utf8.write_text("\n".join(lines) + "\n", encoding="utf-8")

    out = scout_file(str(big_utf8), scale="structural", cwd=str(repo))
    assert "Scout output capped at 24 KB budget" in out
    # Entire returned string (inclusive of header, receipt, and footer) must be <= 24,576 UTF-8 bytes & valid UTF-8
    encoded = out.encode("utf-8")
    assert len(encoded) <= 24 * 1024
    assert encoded.decode("utf-8", errors="strict") == out
    assert "\ufffd" not in out


# ---------------------------------------------------------------------------
# Red-Team Gate Regressions (v3.2.4 pre-ship audit)
# ---------------------------------------------------------------------------

def test_sanitize_secrets_steps_3_and_4_linear_time_no_redos() -> None:
    payload_step3 = "postgresql://host.internal/" + ("a.token." * 12_500) + "!"
    payload_step4 = ("--api-key-" * 10_000) + "   xxxxx"

    for payload in (payload_step3, payload_step4):
        t0 = time.perf_counter()
        res = sanitize_secrets(payload)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.2, f"ReDoS detected: took {elapsed:.3f}s on {len(payload)}-byte payload"
        assert res == payload

    # Verify normal Step 3 & Step 4 redactions remain intact
    normal = (
        "API_KEY" + "=abcd1234efgh "
        "--token" + "=supersecret123 "
        "--api-key mysecret999 "
        "Bearer jwtpayload123456"
    )
    cleaned = sanitize_secrets(normal)
    for leaked in ("abcd1234efgh", "supersecret123", "mysecret999", "jwtpayload123456"):
        assert leaked not in cleaned


def test_sanitize_secrets_masks_comma_and_query_embedded_credential_uris() -> None:
    cases = [
        (
            "endpoints=https" + "://api.corp.com/v1,postgresql://admin:SuperSecret!123@db.internal:5432/prod",
            "SuperSecret!123",
            "endpoints=https" + "://api.corp.com/v1,postgresql://[REDACTED]@db.internal:5432/prod",
        ),
        (
            "https" + "://app.example.com/cb?dsn=postgresql://admin:SuperSecret!123@db.internal:5432/prod",
            "SuperSecret!123",
            "https" + "://app.example.com/cb?dsn=postgresql://[REDACTED]@db.internal:5432/prod",
        ),
        (
            "https" + "://app.example.com/login?redirect=redis://:p@ss!#$%^&*@cache.internal:6379/0",
            "p@ss!#$%^&*",
            "https" + "://app.example.com/login?redirect=redis://[REDACTED]@cache.internal:6379/0",
        ),
        (
            "primary=https" + "://api.corp.com/v1;mysql://root:my@p@ss!@db2.internal:3306/app",
            "my@p@ss!",
            "primary=https" + "://api.corp.com/v1;mysql://[REDACTED]@db2.internal:3306/app",
        ),
    ]
    for raw, secret, expected in cases:
        cleaned = sanitize_secrets(raw)
        assert secret not in cleaned
        assert cleaned == expected


def test_windows_argv0_without_exe_resolves_permanent_cli_and_installs_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home_win_argv0"
    fake_home.mkdir(exist_ok=True)
    scripts_dir = tmp_path / "venv" / "Scripts"
    scripts_dir.mkdir(parents=True)
    exe_file = scripts_dir / "tokenbouncer.exe"
    exe_file.write_bytes(b"MZ")
    argv0_no_ext = str(scripts_dir / "tokenbouncer")
    assert not Path(argv0_no_ext).exists()

    monkeypatch.setattr(install_mod.sys, "platform", "win32")
    monkeypatch.setattr(install_mod.sys, "argv", [argv0_no_ext, "init", "--global"])
    monkeypatch.setattr(install_mod.shutil, "which", lambda _name: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    resolved = install_mod._resolve_permanent_tokenbouncer_cli()
    assert resolved == exe_file.resolve()
    assert install_mod._argv0_is_permanent_tokenbouncer_cli() is True

    hook_msg = install_mod.inject_claude_code_hooks(str(scripts_dir / "python.exe"), dry_run=False)
    assert "Installed" in hook_msg
    assert not hook_msg.startswith("Aborted:")
    settings = json.loads((fake_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    for event_name in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PreCompact", "UserPromptSubmit"):
        assert event_name in settings["hooks"]


def test_ephemeral_uvx_init_global_skips_hooks_gracefully_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_home = tmp_path / "home_uvx_global"
    fake_home.mkdir(exist_ok=True)
    empty_cwd = tmp_path / "empty_uvx_cwd"
    empty_cwd.mkdir()
    fake_uv_cache = tmp_path / "uv" / "cache" / "environments-v2" / "tb-123"
    fake_uv_scripts = fake_uv_cache / "Scripts"
    fake_uv_scripts.mkdir(parents=True)
    ephemeral_py = str(fake_uv_scripts / "python.exe")
    ephemeral_cli = str(fake_uv_scripts / "tokenbouncer.exe")
    (fake_uv_scripts / "tokenbouncer.exe").write_bytes(b"MZ")

    perm_bin = fake_home / ".tokenbouncer" / "bin"
    monkeypatch.chdir(empty_cwd)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(install_mod, "PERMANENT_BIN_DIR", perm_bin)
    monkeypatch.setattr(install_mod, "PERMANENT_SERVER_PATH", perm_bin / "tokenbouncer" / "server.py")
    monkeypatch.setattr(install_mod, "resolve_base_python", lambda: ephemeral_py)
    monkeypatch.setattr(install_mod, "verify_python_import", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(install_mod.sys, "argv", [ephemeral_cli, "init", "--global"])
    # Simulate both clean PATH (which -> None) and uvx-injected ephemeral PATH (which -> ephemeral_cli)
    for which_val in (None, ephemeral_cli):
        monkeypatch.setattr(install_mod.shutil, "which", lambda _name, _v=which_val: _v)
        rc = install_mod.run_install(dry_run=False, custom_vault=str(tmp_path / "uvx_vault"))
        out = capsys.readouterr().out
        assert rc == 0, f"Expected exit 0 under ephemeral uvx (which={which_val}):\n{out}"
        assert "Skipped:" in out
        assert "uv tool install tokenbouncer" in out
        assert "pip install tokenbouncer" in out
        assert (fake_home / ".tokenbouncer" / "config.json").is_file()
        assert (fake_home / ".tokenbouncer" / "Dashboard.html").is_file()
        gemini_mcp = json.loads((fake_home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
        assert gemini_mcp["mcpServers"]["tokenbouncer"]["command"] == "uvx"
        assert gemini_mcp["mcpServers"]["tokenbouncer"]["args"] == ["--from", "tokenbouncer", "tokenbouncer", "serve"]
        assert not (fake_home / ".claude" / "settings.json").exists()


def test_local_scout_directory_and_file_strict_24kb_utf8_cap(tmp_path: Path) -> None:
    from tokenbouncer.local_scout import scout_file

    repo = tmp_path / "strict_24kb_repo"
    _init_git_repo(repo)

    # 1. File scout with multibyte Cyrillic + emoji (must stay <= 24,576 UTF-8 bytes including header & footer)
    cyr_lines = ['"""Модуль проверки UTF-8 🚀🔥🛡️"""\n']
    for i in range(600):
        cyr_lines.append(
            f"def функция_обработки_{i:04d}(аргумент_{i}: str = 'ПриветМир🚀🔥🛡️') -> str:\n"
            f'    """Документация функции {i:04d} 🚀🔥🛡️✨🎯."""\n'
            f"    return аргумент_{i}\n\n"
        )
    cyr_file = repo / "multibyte_cyrillic.py"
    cyr_file.write_text("".join(cyr_lines), encoding="utf-8")

    file_out = scout_file(str(cyr_file), scale="structural", cwd=str(repo))
    file_bytes = file_out.encode("utf-8")
    assert len(file_bytes) <= 24 * 1024
    assert file_bytes.decode("utf-8", errors="strict") == file_out
    assert "\ufffd" not in file_out
    assert "Scout output capped at 24 KB budget" in file_out

    # 2. Directory scout with 200 long multibyte Cyrillic paths (total > 30 KB uncapped)
    long_dir = repo / "каталог_длинных_имен_файлов_для_теста_лимита"
    long_dir.mkdir(parents=True)
    for i in range(200):
        (long_dir / f"модуль_обработки_данных_номер_{i:04d}_проверка_лимита.py").write_text("x = 1\n", encoding="utf-8")

    dir_out = scout_file(str(long_dir), cwd=str(repo))
    dir_bytes = dir_out.encode("utf-8")
    assert len(dir_bytes) <= 24 * 1024
    assert dir_bytes.decode("utf-8", errors="strict") == dir_out
    assert "\ufffd" not in dir_out
    assert "Scout output capped at 24 KB budget" in dir_out


def test_cli_reset_session_id_clears_circuit_breaker_for_that_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tokenbouncer import cli as cli_mod
    from tokenbouncer.state_db import GLOBAL_STATE_DB

    repo = tmp_path / "reset_repo"
    _init_git_repo(repo)
    monkeypatch.chdir(repo)

    # Record 2 strikes for session "sess_a" and 2 strikes for session "sess_b"
    GLOBAL_STATE_DB.record_command_attempt("pytest", 1, "err", session_id="sess_a", cwd=str(repo))
    GLOBAL_STATE_DB.record_command_attempt("pytest", 1, "err", session_id="sess_a", cwd=str(repo))
    GLOBAL_STATE_DB.record_command_attempt("pytest", 1, "err", session_id="sess_b", cwd=str(repo))
    GLOBAL_STATE_DB.record_command_attempt("pytest", 1, "err", session_id="sess_b", cwd=str(repo))

    assert GLOBAL_STATE_DB.get_circuit_breaker_state("pytest", session_id="sess_a", cwd=str(repo))["should_block"] is True
    assert GLOBAL_STATE_DB.get_circuit_breaker_state("pytest", session_id="sess_b", cwd=str(repo))["should_block"] is True

    monkeypatch.setattr(sys, "argv", ["tokenbouncer", "reset", "sess_a"])
    rc = cli_mod.main()
    assert rc == 0

    # sess_a circuit breaker MUST be cleared; sess_b MUST remain untouched!
    assert GLOBAL_STATE_DB.get_circuit_breaker_state("pytest", session_id="sess_a", cwd=str(repo))["should_block"] is False
    assert GLOBAL_STATE_DB.get_circuit_breaker_state("pytest", session_id="sess_b", cwd=str(repo))["should_block"] is True


def test_version_3_2_4_and_wheel_packaging_config() -> None:
    import tokenbouncer

    assert tokenbouncer.__version__ == "3.2.4"
    repo_root = Path(__file__).resolve().parent.parent
    pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "3.2.4"' in pyproject_text
    assert '"tokenbouncer.assets.Banner" = "assets/Banner"' in pyproject_text
    assert '"tokenbouncer.templates" = "templates"' in pyproject_text
