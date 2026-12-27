"""
Unit tests for TokenBouncer v2.1 HUD Telemetry, Session Toggle, and Compound Auto-Bypass.
"""

import os
import sys
import io
import tempfile
import unittest
from pathlib import Path

# Add project root to path
PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokenbouncer.config import get_tokenbouncer_dir
from tokenbouncer.meter import (
    is_tokenbouncer_disabled,
    set_tokenbouncer_disabled,
    write_hud_state,
    read_hud_state,
    emit_hud_pill
)
from tokenbouncer.local_scout import GLOBAL_SCOUT

class TestHudTelemetryAndToggle(unittest.TestCase):
    def setUp(self):
        self.old_env = os.environ.get("TOKENBOUNCER_DISABLE")
        self.old_test_mode = os.environ.get("TOKENBOUNCER_TEST_MODE")
        if "TOKENBOUNCER_DISABLE" in os.environ:
            del os.environ["TOKENBOUNCER_DISABLE"]
        set_tokenbouncer_disabled(False)

    def tearDown(self):
        set_tokenbouncer_disabled(False)
        if self.old_env:
            os.environ["TOKENBOUNCER_DISABLE"] = self.old_env
        elif "TOKENBOUNCER_DISABLE" in os.environ:
            del os.environ["TOKENBOUNCER_DISABLE"]
        if self.old_test_mode:
            os.environ["TOKENBOUNCER_TEST_MODE"] = self.old_test_mode
        elif "TOKENBOUNCER_TEST_MODE" in os.environ:
            del os.environ["TOKENBOUNCER_TEST_MODE"]

    def test_session_toggle_file_and_env(self):
        """Test that disabled state is respected via sentinel file, env, and prompt prefix."""
        # 1. Initially enabled
        self.assertFalse(is_tokenbouncer_disabled())

        # 2. Toggle via sentinel file
        set_tokenbouncer_disabled(True)
        self.assertTrue(is_tokenbouncer_disabled())
        set_tokenbouncer_disabled(False)
        self.assertFalse(is_tokenbouncer_disabled())

        # 3. Toggle via env var
        os.environ["TOKENBOUNCER_DISABLE"] = "1"
        self.assertTrue(is_tokenbouncer_disabled())
        del os.environ["TOKENBOUNCER_DISABLE"]
        self.assertFalse(is_tokenbouncer_disabled())

        # 4. Toggle via in-chat prompt prefix
        self.assertTrue(is_tokenbouncer_disabled("[no-bouncer] run test"))
        self.assertTrue(is_tokenbouncer_disabled("[raw] git status"))
        self.assertTrue(is_tokenbouncer_disabled("[bypass] cat file.txt"))
        self.assertFalse(is_tokenbouncer_disabled("pytest tests/"))

    def test_hud_state_atomic_and_no_leak(self):
        """Test atomic writing and reading of hud_state.json with zero temp leaks."""
        test_data = {"turn_saved_tokens": 1200, "estimated_usd_saved": 0.42}
        write_hud_state(test_data)
        read_back = read_hud_state()
        self.assertEqual(read_back.get("turn_saved_tokens"), 1200)
        self.assertEqual(read_back.get("estimated_usd_saved"), 0.42)

        # Verify no orphan .tmp.* files remain in .tokenbouncer
        tb_dir = str(get_tokenbouncer_dir())
        if os.path.exists(tb_dir):
            orphans = [f for f in os.listdir(tb_dir) if ".tmp." in f]
            self.assertEqual(orphans, [], f"Orphan temp files found: {orphans}")

    def test_emit_hud_pill_test_mode_stderr(self):
        """Test that emit_hud_pill routes to stderr when TOKENBOUNCER_TEST_MODE=1."""
        os.environ["TOKENBOUNCER_TEST_MODE"] = "1"
        pill = "🛡️ [TokenBouncer | ~4,200 tokens saved | $0.15 lifetime | Breaker: 0/3]"
        
        captured_stderr = io.StringIO()
        old_stderr = sys.stderr
        try:
            sys.stderr = captured_stderr
            emit_hud_pill(pill)
            captured_stderr.seek(0)
            output = captured_stderr.read()
            self.assertIn("TokenBouncer", output)
            self.assertIn("~4,200 tokens saved", output)
        finally:
            sys.stderr = old_stderr

    def test_compound_auto_bypass_scout(self):
        """Test that files < 100 lines AND < 4096 bytes are auto-bypassed, but large files are not."""
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, ".git"), exist_ok=True)
            # 1. Small file (20 lines, 300 bytes) -> MUST BYPASS
            small_path = os.path.join(tmpdir, "small.py")
            with open(small_path, "w", encoding="utf-8") as f:
                f.write("# Small config\nPORT = 8080\nDEBUG = True\n" * 5)

            small_res = GLOBAL_SCOUT.scout(small_path, cwd=tmpdir)
            self.assertIn("FAST-PATH (<100L & <4KB)", small_res)
            self.assertIn("PORT = 8080", small_res)

            # 2. Large single-line file (1 line, 6000 bytes) -> MUST NOT BYPASS
            large_min_path = os.path.join(tmpdir, "minified.js")
            with open(large_min_path, "w", encoding="utf-8") as f:
                f.write("var x=" + "1+" * 3000 + "0;")

            large_res = GLOBAL_SCOUT.scout(large_min_path, cwd=tmpdir)
            self.assertNotIn("FAST-PATH", large_res)

if __name__ == "__main__":
    unittest.main()
