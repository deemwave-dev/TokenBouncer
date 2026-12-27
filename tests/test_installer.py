"""
Unit tests for install.py:
1. Validates Claude Code hook schema matches official {"matcher": "Bash", "hooks": [{"type": "command", "command": ...}]} structure.
2. Validates PreCompact hook schema matches {"hooks": [{"type": "command", "command": ...}]}.
3. Validates that ~/.claude/settings.json creates a .bak backup and is never destroyed if invalid.
4. Validates that no unauthorized proprietary app paths are inspected.
"""

import json
import shutil
from pathlib import Path

from tokenbouncer.install import inject_claude_code_hooks, uninstall_claude_code_hooks


def test_hook_schema_conformance(tmp_path, monkeypatch):
    """Verifies that the generated Claude Code hooks follow the official nested schema."""
    fake_home = tmp_path / "home"
    fake_claude = fake_home / ".claude"
    fake_claude.mkdir(parents=True, exist_ok=True)
    settings_file = fake_claude / "settings.json"

    # Pre-populate settings with an existing harmless config and legacy SessionStart entry
    settings_file.write_text(
        json.dumps(
            {
                "env": {"FOO": "bar"},
                "hooks": {
                    "SessionStart": [
                        {"hooks": [{"type": "command", "command": "python tokenbouncer_sessionstart.py"}]}
                    ]
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "/usr/local/bin/tokenbouncer" if name == "tokenbouncer" else None,
    )

    res = inject_claude_code_hooks("python3", dry_run=False)
    assert (
        "Installed PreToolUse, PostToolUse, PostToolUseFailure, PreCompact & UserPromptSubmit hooks"
        in res
    )

    with open(settings_file, "r", encoding="utf-8") as f:
        data = json.load(f)

    # 1. Existing config preserved; legacy auto-compact env overrides are NOT written
    assert data.get("env", {}).get("FOO") == "bar"
    assert "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE" not in data.get("env", {})
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in data.get("env", {})

    # 2. PreToolUse schema check
    pretooluse = data["hooks"]["PreToolUse"]
    assert isinstance(pretooluse, list)
    assert len(pretooluse) >= 1
    entry = pretooluse[0]
    assert entry["matcher"] == "Bash"
    assert "hooks" in entry
    assert isinstance(entry["hooks"], list)
    assert entry["hooks"][0]["type"] == "command"
    assert "tokenbouncer_pretooluse" in entry["hooks"][0]["command"]

    # 3. PostToolUse & PostToolUseFailure schema checks
    posttooluse = data["hooks"]["PostToolUse"]
    assert isinstance(posttooluse, list)
    assert len(posttooluse) >= 1
    assert isinstance(posttooluse[0]["hooks"], list)
    assert posttooluse[0]["hooks"][0]["type"] == "command"

    posttooluse_failure = data["hooks"]["PostToolUseFailure"]
    assert isinstance(posttooluse_failure, list)
    assert len(posttooluse_failure) >= 1
    assert isinstance(posttooluse_failure[0]["hooks"], list)
    assert posttooluse_failure[0]["hooks"][0]["type"] == "command"

    # 4. PreCompact schema check
    precompact = data["hooks"]["PreCompact"]
    assert isinstance(precompact, list)
    assert len(precompact) >= 1
    compact_entry = precompact[0]
    assert "hooks" in compact_entry
    assert isinstance(compact_entry["hooks"], list)
    assert compact_entry["hooks"][0]["type"] == "command"
    assert "tokenbouncer_precompact" in compact_entry["hooks"][0]["command"]

    # 4b. UserPromptSubmit schema check
    userprompt = data["hooks"]["UserPromptSubmit"]
    assert isinstance(userprompt, list)
    assert len(userprompt) >= 1
    up_entry = userprompt[0]
    assert "matcher" not in up_entry
    assert "hooks" in up_entry
    assert isinstance(up_entry["hooks"], list)
    assert up_entry["hooks"][0]["type"] == "command"
    assert "tokenbouncer_userpromptsubmit" in up_entry["hooks"][0]["command"]

    # 5. SessionStart is NOT registered and tokenbouncer_sessionstart is not copied or referenced
    assert "SessionStart" not in data["hooks"]
    assert "tokenbouncer_sessionstart" not in json.dumps(data)
    hooks_dir = fake_claude / "hooks"
    assert (hooks_dir / "tokenbouncer_pretooluse.py").is_file()
    assert (hooks_dir / "tokenbouncer_precompact.py").is_file()
    assert (hooks_dir / "tokenbouncer_userpromptsubmit.py").is_file()
    assert not (hooks_dir / "tokenbouncer_sessionstart.py").exists()

    # 6. Timestamped .bak.<UTC> backup created when content changes
    backups = list(fake_claude.glob("settings.json.bak.*"))
    assert len(backups) == 1
    assert backups[0].is_file()
    assert '"FOO": "bar"' in backups[0].read_text(encoding="utf-8")


def test_uninstall_claude_code_hooks_preserves_user_hooks(tmp_path, monkeypatch):
    """Verifies uninstall_claude_code_hooks removes TokenBouncer hooks/scripts while keeping user hooks."""
    fake_home = tmp_path / "home"
    fake_claude = fake_home / ".claude"
    hooks_dir = fake_claude / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    settings_file = fake_claude / "settings.json"

    user_pretool_hook = {
        "matcher": "Bash",
        "hooks": [{"type": "command", "command": "python custom_user_guard.py"}],
    }
    user_prompt_hook = {
        "hooks": [{"type": "command", "command": "python custom_prompt_logger.py"}],
    }
    user_notification_hook = {
        "hooks": [{"type": "command", "command": "python custom_notify.py"}],
    }

    settings_file.write_text(
        json.dumps(
            {
                "env": {"KEEP": "yes"},
                "hooks": {
                    "PreToolUse": [user_pretool_hook],
                    "UserPromptSubmit": [user_prompt_hook],
                    "Notification": [user_notification_hook],
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    user_script = hooks_dir / "custom_user_hook.py"
    user_script.write_text("# user hook\n", encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "/usr/local/bin/tokenbouncer" if name == "tokenbouncer" else None,
    )

    install_res = inject_claude_code_hooks("python3", dry_run=False)
    assert "Installed" in install_res
    assert (hooks_dir / "tokenbouncer_userpromptsubmit.py").is_file()

    # Dry-run must not mutate settings.json or delete scripts
    before_dry = settings_file.read_text(encoding="utf-8")
    dry_res = uninstall_claude_code_hooks(dry_run=True)
    assert "[DRY-RUN]" in dry_res
    assert settings_file.read_text(encoding="utf-8") == before_dry
    assert (hooks_dir / "tokenbouncer_userpromptsubmit.py").is_file()

    # Real uninstall removes all TokenBouncer hooks and scripts while keeping user entries
    res = uninstall_claude_code_hooks(dry_run=False)
    assert "Removed TokenBouncer Claude Code hooks" in res

    data = json.loads(settings_file.read_text(encoding="utf-8"))
    assert data.get("env", {}).get("KEEP") == "yes"
    assert data["hooks"]["PreToolUse"] == [user_pretool_hook]
    assert data["hooks"]["UserPromptSubmit"] == [user_prompt_hook]
    assert data["hooks"]["Notification"] == [user_notification_hook]
    for emptied_event in ("PostToolUse", "PostToolUseFailure", "PreCompact", "SessionStart"):
        assert emptied_event not in data["hooks"]
    assert "tokenbouncer_" not in json.dumps(data)

    for tb_script in (
        "tokenbouncer_pretooluse.py",
        "tokenbouncer_posttooluse.py",
        "tokenbouncer_posttooluse_failure.py",
        "tokenbouncer_precompact.py",
        "tokenbouncer_userpromptsubmit.py",
    ):
        assert not (hooks_dir / tb_script).exists()
    assert user_script.is_file()

    # Idempotent second uninstall reports nothing found
    res_again = uninstall_claude_code_hooks(dry_run=False)
    assert "No TokenBouncer hooks found to remove" in res_again


def test_uninstall_aborts_on_malformed_json(tmp_path, monkeypatch):
    """Verifies uninstall_claude_code_hooks aborts cleanly without touching malformed settings.json."""
    fake_home = tmp_path / "home"
    fake_claude = fake_home / ".claude"
    fake_claude.mkdir(parents=True, exist_ok=True)
    settings_file = fake_claude / "settings.json"
    corrupted = "{ malformed json"
    settings_file.write_text(corrupted, encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: fake_home)

    res = uninstall_claude_code_hooks(dry_run=False)
    assert "Malformed JSON" in res
    assert settings_file.read_text(encoding="utf-8") == corrupted


def test_invalid_settings_json_never_overwritten(tmp_path, monkeypatch):
    """Verifies that corrupted JSON in settings.json aborts without overwriting or erasing data."""
    fake_home = tmp_path / "home"
    fake_claude = fake_home / ".claude"
    fake_claude.mkdir(parents=True, exist_ok=True)
    settings_file = fake_claude / "settings.json"

    # Write broken JSON with user's comments/keys
    corrupted_content = "{\n  // User comments\n  'broken_json': true,\n"
    settings_file.write_text(corrupted_content, encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "/usr/local/bin/tokenbouncer" if name == "tokenbouncer" else None,
    )

    res = inject_claude_code_hooks("python3", dry_run=False)
    assert "Malformed JSON" in res

    # Original content MUST NOT be wiped to empty {}
    assert settings_file.read_text(encoding="utf-8") == corrupted_content


def test_no_forbidden_paths_in_installer():
    """Verifies that proprietary or local machine paths are not referenced in the installer."""
    import inspect
    from tokenbouncer import install
    src = inspect.getsource(install)
    forbidden_terms = ["Audio" + "Concierge", "Mind" + " " + "Concierge", "C:" + "/Antigravity"]
    for term in forbidden_terms:
        assert term not in src, f"Forbidden term '{term}' found in install.py"
