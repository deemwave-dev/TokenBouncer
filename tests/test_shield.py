"""
Tests for TokenBouncer Context & Execution Shield (v3)
====================================================
Verifies:
1. PreToolUse hook command rewriting (Bypass Protection).
2. Non-blocking turn telemetry, Subagent Isolation, and PreCompact Counter Reset.
3. Idempotent settings.json PreToolUse & PreCompact hook merge without erasing existing hooks.
4. Pre-compact state snapshot generation (.tokenbouncer/session_state.md) and zero-mkdir import hygiene.
"""

import sys
import os
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tokenbouncer.state_db import StateDB
from tokenbouncer.install import inject_claude_code_hooks
from tokenbouncer import install, server


class TestExecutionShield(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.db_path = str(self.temp_path / "test_state.db")
        self.state_db = StateDB(self.db_path)

    def tearDown(self):
        import gc
        del self.state_db
        gc.collect()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass

    def test_pretooluse_bypass_rewriting(self):
        """Test 1: Verify PreToolUse hook transparently wraps non-trivial commands with tokenbouncer exec."""
        from tokenbouncer.hooks.tokenbouncer_pretooluse import is_trivial_or_background, is_already_tokenbouncer

        # Trivial commands should pass through
        self.assertTrue(is_trivial_or_background("ls -la"))
        self.assertTrue(is_trivial_or_background("git status"))
        self.assertTrue(is_trivial_or_background("pwd"))

        # Heavy commands MUST be wrapped
        self.assertFalse(is_trivial_or_background("pytest tests/test_sanitizer.py"))
        self.assertFalse(is_trivial_or_background("npm test"))
        self.assertFalse(is_trivial_or_background("python -m unittest"))

        # Already wrapped commands should not be double-wrapped
        self.assertTrue(is_already_tokenbouncer("tokenbouncer exec -- pytest"))
        self.assertTrue(is_already_tokenbouncer("python -m cli exec -- pytest"))

    def test_nonblocking_telemetry_and_subagent_isolation(self):
        """Test 2: Verify non-blocking turn telemetry, subagent isolation, and compact reset."""
        for _ in range(35):
            turns, tokens = self.state_db.record_tool_turn("main", estimated_tokens=1000)

        self.assertEqual(turns, 35)
        self.assertEqual(tokens, 35000)
        stats = self.state_db.get_session_stats("main")
        self.assertEqual(stats["turn_count"], 35)
        self.assertEqual(stats["estimated_tokens"], 35000)
        self.assertEqual(stats["hard_stop_tripped"], 0)

        # Subagent isolation: subagent tracks independently
        self.state_db.record_tool_turn("subagent:ui", estimated_tokens=500)
        sub_stats = self.state_db.get_session_stats("subagent:ui")
        self.assertEqual(sub_stats["turn_count"], 1)
        self.assertEqual(sub_stats["estimated_tokens"], 500)

        # Compact Reset: resets main session turn counter without wiping subagent telemetry
        self.state_db.reset_turn_count("main")
        self.assertEqual(self.state_db.get_session_stats("main")["turn_count"], 0)
        self.assertEqual(self.state_db.get_session_stats("subagent:ui")["turn_count"], 1)

    def test_zero_turn_memory_injection(self):
        """Test 3: Verify .tokenbouncer/session_state.md is injected on Turn 1 post-compact and archived."""
        tb_dir = self.temp_path / ".tokenbouncer"
        tb_dir.mkdir(parents=True, exist_ok=True)
        state_file = tb_dir / "session_state.md"
        state_file.write_text("# Test Memory\n- Modified: foo.py", encoding="utf-8")

        orig_cwd = Path.cwd()
        os.chdir(self.temp_path)
        try:
            # First consumption: injects memory
            memory = server._consume_post_compact_state()
            self.assertIn("TokenBouncer Post-Compact Memory Restored", memory)
            self.assertIn("- Modified: foo.py", memory)
            self.assertFalse(state_file.exists())  # Archived

            # Second consumption: already consumed, returns empty string (zero duplicate injection)
            memory2 = server._consume_post_compact_state()
            self.assertEqual(memory2, "")
        finally:
            os.chdir(orig_cwd)

    def test_execution_telemetry_recording(self):
        """Test 3: Verify command execution telemetry is stored for session_state.md extraction."""
        self.state_db.record_execution_telemetry("pytest tests/test_fail.py", exit_code=1, error_snippet="AssertionError: 1 != 2")
        state = self.state_db.get_last_execution_state("main")
        self.assertEqual(state["last_command"], "pytest tests/test_fail.py")
        self.assertEqual(state["last_exit_code"], 1)
        self.assertIn("AssertionError", state["last_error_snippet"])

    def test_idempotent_settings_merge(self):
        """Test 4: Verify settings.json merges env overrides while preserving existing hooks."""
        claude_dir = self.temp_path / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)
        settings_file = claude_dir / "settings.json"

        # Pre-existing settings with custom hook and custom env
        initial_settings = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "CustomTool",
                        "command": "custom_script.py"
                    }
                ]
            },
            "env": {
                "MY_CUSTOM_VAR": "custom_value"
            }
        }
        settings_file.write_text(json.dumps(initial_settings, indent=2), encoding="utf-8")

        # Mock home to temp directory and shutil.which for deterministic hook install
        from unittest.mock import patch
        orig_home = install.Path.home
        install.Path.home = lambda: self.temp_path

        try:
            with patch(
                "tokenbouncer.install.shutil.which",
                side_effect=lambda name: "/usr/local/bin/tokenbouncer" if name == "tokenbouncer" else None,
            ):
                inject_claude_code_hooks(sys.executable)
                # Second call must remain idempotent
                inject_claude_code_hooks(sys.executable)
            updated = json.loads(settings_file.read_text(encoding="utf-8"))

            # Existing env preserved
            self.assertEqual(updated["env"]["MY_CUSTOM_VAR"], "custom_value")

            # Existing custom hook preserved
            pretooluse = updated["hooks"]["PreToolUse"]
            has_custom = any("CustomTool" in json.dumps(h) for h in pretooluse)
            self.assertTrue(has_custom)

            # TokenBouncer PreToolUse & PreCompact hooks added idempotently (no SessionStart)
            tb_pretooluse = [h for h in pretooluse if "tokenbouncer_pretooluse" in json.dumps(h)]
            self.assertEqual(len(tb_pretooluse), 1)
            precompact = updated["hooks"].get("PreCompact", [])
            tb_precompact = [h for h in precompact if "tokenbouncer_precompact" in json.dumps(h)]
            self.assertEqual(len(tb_precompact), 1)
            self.assertNotIn("SessionStart", updated["hooks"])
        finally:
            install.Path.home = orig_home

    def test_debounce_circuit_breaker(self):
        """Test 5: Verify debounce circuit breaker detects rapid status queries."""
        # First poll: not debounced
        debounced, sleep_needed = self.state_db.record_poll("status", min_interval=10.0)
        self.assertFalse(debounced)
        self.assertEqual(sleep_needed, 0.0)

        # Immediate second poll: debounced
        debounced2, sleep_needed2 = self.state_db.record_poll("status", min_interval=10.0)
        self.assertTrue(debounced2)
        self.assertGreater(sleep_needed2, 5.0)

    def test_subagent_session_isolation_nonblocking(self):
        """Test 6: Verify _check_and_record_turn is non-blocking and isolates subagent:<id>."""
        orig_db = server.GLOBAL_STATE_DB
        server.GLOBAL_STATE_DB = self.state_db
        try:
            b1, r1, eff1, *_ = server._check_and_record_turn(session_id="sub-1", subagent=True, est_tokens=500)
            b2, r2, eff2, *_ = server._check_and_record_turn(session_id=None, subagent=True, est_tokens=500)
            self.assertFalse(b1)
            self.assertFalse(b2)
            self.assertEqual(r1, "")
            self.assertEqual(r2, "")
            self.assertEqual(eff1, "subagent:sub-1")
            self.assertTrue(eff2.startswith("subagent:session-"))
        finally:
            server.GLOBAL_STATE_DB = orig_db

    def test_import_tokenbouncer_creates_no_dot_tokenbouncer_dir(self):
        """Test 7: Verify importing tokenbouncer does not eagerly create .tokenbouncer/."""
        env = os.environ.copy()
        env.pop("TOKENBOUNCER_DIR", None)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(PROJECT_ROOT) + (os.pathsep + existing_pp if existing_pp else "")
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import tokenbouncer; import tokenbouncer.server; import tokenbouncer.meter; import tokenbouncer.state_db; import tokenbouncer.local_scout",
            ],
            cwd=str(self.temp_path),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertFalse((self.temp_path / ".tokenbouncer").exists())


if __name__ == "__main__":
    unittest.main()
