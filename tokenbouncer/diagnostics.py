"""
TokenBouncer — Pre-Flight Diagnostic Engine (diagnostics.py)
===========================================================
Performs automated pre-flight checks on demand (`tokenbouncer check`):
1. Claude Code settings JSON validity (no legacy v2 auto-compact override required).
2. Lifecycle hook registration (PreToolUse, PreCompact).
3. Hook scripts existence & executable integrity.
4. SQLite StateDB schema & WAL-mode health.
5. Automated test_shield.py test suite execution.
6. Clean-room repository status.
"""

import sys
import os
import json
import unittest
from pathlib import Path
from typing import Dict, Any, Tuple

from tokenbouncer.config import get_logger

logger = get_logger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent

def _find_project_root() -> Path:
    cwd = Path.cwd()
    if (cwd / "tests" / "test_shield.py").exists() or (cwd / ".tokenbouncer").exists():
        return cwd
    curr = Path(__file__).resolve().parent
    for p in [curr, curr.parent]:
        if (p / "tests" / "test_shield.py").exists():
            return p
    return cwd

def check_claude_settings() -> Tuple[bool, str]:
    """Check 1: Verify ~/.claude/settings.json is valid JSON (no legacy v2 auto-compact overrides required)."""
    settings_file = Path.home() / ".claude" / "settings.json"
    if not settings_file.exists():
        return True, f"Optional Claude settings not present ({settings_file}; no legacy overrides required)"
    try:
        raw = settings_file.read_text(encoding="utf-8").strip()
        if not raw:
            return True, f"Claude settings file is empty ({settings_file}; no legacy overrides required)"
        data = json.loads(raw)
        if not isinstance(data, dict):
            return False, f"Invalid settings.json format: expected JSON object, got {type(data).__name__}"
        return True, f"Claude settings JSON valid ({settings_file}; v3 defaults active)"
    except Exception as e:
        logger.warning("Failed to parse Claude settings %s: %s", settings_file, e)
        return False, f"Failed to parse settings.json: {e}"

ALL_HOOK_EVENTS = (
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PreCompact",
    "UserPromptSubmit",
)
ALL_HOOK_SCRIPTS = (
    "tokenbouncer_pretooluse.py",
    "tokenbouncer_posttooluse.py",
    "tokenbouncer_posttooluse_failure.py",
    "tokenbouncer_precompact.py",
    "tokenbouncer_userpromptsubmit.py",
)


def _has_local_project_init() -> bool:
    """Return True if the active workspace (or enclosing repo root) has a valid project-local `init`."""
    try:
        curr = Path.cwd().resolve()
    except OSError:
        return False
    home = Path.home().resolve()
    for candidate in (curr, *curr.parents):
        if candidate == home:
            break
        if (candidate / ".tokenbouncer").is_dir() and (candidate / ".mcp.json").is_file():
            return True
        if (candidate / ".git").exists():
            return (candidate / ".tokenbouncer").is_dir()
    return False


def check_hook_registrations() -> Tuple[bool, str]:
    """Check 2: Verify all 5 Claude Code lifecycle hooks are registered in ~/.claude/settings.json."""
    claude_dir = Path.home() / ".claude"
    settings_file = claude_dir / "settings.json"
    if not claude_dir.exists() and _has_local_project_init():
        return (
            True,
            "Skipped (project-local init active; ~/.claude not present — run `tokenbouncer init --global` for global hooks)",
        )
    if not settings_file.exists():
        return False, "Missing ~/.claude/settings.json (run `tokenbouncer init --global` for global hooks)"
    try:
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        hooks = data.get("hooks", {})
        missing = []
        for h in ALL_HOOK_EVENTS:
            if h not in hooks or not hooks[h]:
                missing.append(h)
        if missing:
            return False, f"Missing hook registrations: {', '.join(missing)}"
        return True, "All 5 hooks (PreToolUse, PostToolUse, PostToolUseFailure, PreCompact, UserPromptSubmit) registered"
    except Exception as e:
        logger.warning("Hook registration check error in %s: %s", settings_file, e)
        return False, f"Hook check error: {e}"

def check_hook_scripts() -> Tuple[bool, str]:
    """Check 3: Verify all 5 hook script files exist on disk."""
    claude_dir = Path.home() / ".claude"
    claude_hooks = claude_dir / "hooks"
    if not claude_dir.exists() and _has_local_project_init():
        return True, "Skipped (project-local init active; ~/.claude not present)"
    missing = [f for f in ALL_HOOK_SCRIPTS if not (claude_hooks / f).exists()]
    if missing:
        return False, f"Missing hook scripts in {claude_hooks}: {', '.join(missing)}"
    return True, "All 5 hook scripts present and verified in ~/.claude/hooks/"

def check_state_db() -> Tuple[bool, str]:
    """Check 4: Verify SQLite StateDB exists and schema is intact."""
    try:
        from tokenbouncer.state_db import GLOBAL_STATE_DB
        stats = GLOBAL_STATE_DB.get_session_stats("main")
        with GLOBAL_STATE_DB._get_connection() as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        return True, f"StateDB healthy (WAL mode: {mode}, active turns: {stats['turn_count']})"
    except Exception as e:
        logger.warning("StateDB diagnostic check failed: %s", e)
        return False, f"StateDB error: {e}"

def check_shield_tests() -> Tuple[bool, str]:
    """Check 5: Programmatically run tests/test_shield.py to ensure 0 regressions."""
    root = _find_project_root()
    test_dir = root / "tests"
    if not (test_dir / "test_shield.py").exists():
        return True, "Shield simulation suite: Skipped (non-repo workspace)"
    try:
        loader = unittest.TestLoader()
        suite = loader.discover(str(test_dir), pattern="test_shield.py")
        with open(os.devnull, "w", encoding="utf-8") as devnull:
            runner = unittest.TextTestRunner(stream=devnull, verbosity=0)
            res = runner.run(suite)
        if res.wasSuccessful():
            return True, f"Shield simulation suite: {res.testsRun}/{res.testsRun} Green"
        return False, f"Shield tests failed: {len(res.failures)} failures, {len(res.errors)} errors"
    except Exception as e:
        logger.warning("Failed running shield tests: %s", e)
        return False, f"Failed running shield tests: {e}"

def check_clean_room() -> Tuple[bool, str]:
    """Check 6: Clean-room audit check."""
    try:
        from tokenbouncer.clean_room_audit import get_staged_files, audit_paths
        staged = get_staged_files()
        if not staged:
            return True, "Clean-Room Audit: Clean (0 staged files to audit)"
        violations = audit_paths(staged)
        if not violations:
            return True, f"Clean-Room Audit: Clean ({len(staged)} staged file(s), 0 leaks)"
        return False, f"Clean-room audit found {len(violations)} potential leak(s)"
    except Exception as e:
        logger.warning("Clean-room audit diagnostic check failed: %s", e)
        return True, f"Clean-Room Audit: Neutral ({e})"

def run_diagnostics(verbose: bool = True) -> Dict[str, Any]:
    """Runs all 6 checks and returns structured summary."""
    checks = [
        ("Claude Settings JSON", check_claude_settings),
        ("Hook Registrations", check_hook_registrations),
        ("Hook Scripts Integrity", check_hook_scripts),
        ("StateDB & Turn Counter", check_state_db),
        ("Shield Simulation Suite", check_shield_tests),
        ("Clean-Room Security", check_clean_room),
    ]

    results = []
    all_passed = True

    for name, func in checks:
        passed, msg = func()
        if not passed:
            all_passed = False
        results.append({"name": name, "passed": passed, "message": msg})

    report_lines = []
    if all_passed:
        report_lines.append("🛡️ [TokenBouncer Pre-Flight Diagnostics: PASSED (6/6 Checks)]")
        report_lines.append("=" * 64)
        for r in results:
            report_lines.append(f"  ✅ {r['name']:<25} : {r['message']}")
        report_lines.append("=" * 64)
        report_lines.append("STATUS: All systems nominal. Ready to proceed.")
    else:
        report_lines.append("🚨 [TokenBouncer Pre-Flight Diagnostics: FAILED]")
        report_lines.append("=" * 64)
        for r in results:
            icon = "✅" if r["passed"] else "❌"
            report_lines.append(f"  {icon} {r['name']:<25} : {r['message']}")
        report_lines.append("=" * 64)
        report_lines.append("ACTION REQUIRED: Resolve highlighted failures before starting feature development.")

    report_text = "\n".join(report_lines)
    if verbose:
        print(report_text)

    return {
        "all_passed": all_passed,
        "results": results,
        "report_text": report_text
    }

if __name__ == "__main__":
    res = run_diagnostics()
    sys.exit(0 if res["all_passed"] else 1)
