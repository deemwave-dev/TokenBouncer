import os
import re
import sys
import json
import base64
import unittest
import subprocess

import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tokenbouncer.state_db import GLOBAL_STATE_DB, StateDB
from tokenbouncer.install import inject_claude_code_hooks
from tokenbouncer.meter import TokenMeter
from tokenbouncer import dashboard
from tokenbouncer.adr_generator import log_decision
from tokenbouncer.vault_recall import recall_vault

PRETOOLUSE_SCRIPT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tokenbouncer", "hooks", "tokenbouncer_pretooluse.py"))
PRECOMPACT_SCRIPT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tokenbouncer", "hooks", "tokenbouncer_precompact.py"))

class TestSprint4(unittest.TestCase):
    def test_pretooluse_passthrough_trivial(self):
        # Trivial command: git status
        input_data = {
            "hookEventName": "PreToolUse",
            "toolName": "Bash",
            "toolInput": {"command": "git status"}
        }
        proc = subprocess.run(
            [sys.executable, PRETOOLUSE_SCRIPT],
            input=json.dumps(input_data),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8"
        )
        self.assertEqual(proc.returncode, 0)
        out = json.loads(proc.stdout) if proc.stdout.strip() else {}
        # Secure contract: Must NOT auto-grant permission
        self.assertNotIn("permissionDecision", out.get("hookSpecificOutput", {}))
        # Should NOT have updatedInput
        self.assertNotIn("updatedInput", out.get("hookSpecificOutput", {}))

    def test_pretooluse_passthrough_background_job(self):
        # Background daemon: npm run dev &
        input_data = {
            "hookEventName": "PreToolUse",
            "toolName": "Bash",
            "toolInput": {"command": "npm run dev &"}
        }
        proc = subprocess.run(
            [sys.executable, PRETOOLUSE_SCRIPT],
            input=json.dumps(input_data),
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8"
        )
        self.assertEqual(proc.returncode, 0)
        out = json.loads(proc.stdout) if proc.stdout.strip() else {}
        self.assertNotIn("updatedInput", out.get("hookSpecificOutput", {}))

    def test_pretooluse_rewriting_compound_command(self):
        # Compound test command: cd backend && pytest tests/
        # Under v3, PreToolUse never rewrites commands by default, and even with
        # --wrap-test-runners it must NOT rewrite commands containing shell operators (&&).
        cmd = "cd backend && pytest tests/"
        input_data = {
            "hookEventName": "PreToolUse",
            "toolName": "Bash",
            "toolInput": {"command": cmd}
        }
        for extra_args in ([], ["--wrap-test-runners"]):
            proc = subprocess.run(
                [sys.executable, PRETOOLUSE_SCRIPT, *extra_args],
                input=json.dumps(input_data),
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8"
            )
            self.assertEqual(proc.returncode, 0)
            out = json.loads(proc.stdout) if proc.stdout.strip() else {}
            self.assertNotIn("updatedInput", out.get("hookSpecificOutput", {}))
            self.assertIsNone(out.get("hookSpecificOutput", {}).get("permissionDecision"))

    def test_precompact_clears_session_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            (proj / ".tokenbouncer").mkdir(parents=True, exist_ok=True)
            db = StateDB(str(proj / ".tokenbouncer" / "state.db"))

            # 1. Record a read
            db.record_read("test_dummy.py", mtime=100.0, sha256="abc", exports="foo")
            self.assertIsNotNone(db.get_read("test_dummy.py"))

            # 2. Run precompact hook inside the opted-in project
            env = dict(os.environ)
            for key in ("TOKENBOUNCER_DISABLE", "TOKENBOUNCER_DIR", "TOKENBOUNCER_STATE_DIR", "TOKENBOUNCER_ROOT"):
                env.pop(key, None)
            proc = subprocess.run(
                [sys.executable, PRECOMPACT_SCRIPT],
                input=json.dumps({"cwd": str(proj)}),
                cwd=str(proj),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PreCompact")

            # 3. Verify reads are cleared
            self.assertIsNone(db.get_read("test_dummy.py"))

    def test_install_dry_run(self):
        res = inject_claude_code_hooks(sys.executable, dry_run=True)
        self.assertIn("[DRY-RUN]", res)

    def test_token_meter_record_does_not_create_or_overwrite_dashboard(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tb_dir = tmp_path / ".tokenbouncer"
            dash_file = tmp_path / "Dashboard.html"

            with patch.dict(os.environ, {"TOKENBOUNCER_DIR": str(tb_dir), "TOKENBOUNCER_TEST_MODE": "1"}), \
                 patch("tokenbouncer.meter.get_project_root", return_value=tmp_path):
                meter = TokenMeter()
                meter.record(2000, 200, tool="bouncer_scout", target="example.py")
                self.assertFalse(dash_file.exists())

                # Existing Dashboard.html must not be overwritten by TokenMeter.record()
                dash_file.write_text("sentinel-dashboard-content", encoding="utf-8")
                meter.record(1500, 150, tool="bouncer_peek", target="example.py")
                self.assertEqual(dash_file.read_text(encoding="utf-8"), "sentinel-dashboard-content")

    def test_update_dashboard_generates_clean_html_on_demand(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tb_dir = tmp_path / ".tokenbouncer"
            tb_dir.mkdir(parents=True, exist_ok=True)
            stats_file = tb_dir / "stats.json"
            stats_file.write_text(json.dumps({
                "chars_in": 10000,
                "chars_out": 1000,
                "calls": 3,
                "lifetime_tokens_saved": 2368,
                "lifetime_calls": 3,
                "blocked_loops": 1,
                "estimated_usd_saved": 0.01,
                "recent_events": [
                    {
                        "timestamp": "2026-01-01 12:00:00",
                        "tool": "bouncer_scout",
                        "target": "app.py",
                        "tokens_saved": 500,
                    }
                ],
            }), encoding="utf-8")

            with patch.dict(os.environ, {
                "TOKENBOUNCER_DIR": str(tb_dir),
                "TOKENBOUNCER_GLOBAL_DIR": str(tmp_path / "global_tb"),
            }), \
                 patch("tokenbouncer.dashboard.get_tokenbouncer_dir", return_value=tb_dir), \
                 patch("tokenbouncer.dashboard.get_project_root", return_value=tmp_path), \
                 patch("tokenbouncer.dashboard.is_obsidian_enabled", return_value=False):
                out_path = dashboard.update_dashboard()

            dash_file = tmp_path / "Dashboard.html"
            self.assertEqual(Path(out_path), dash_file)
            self.assertTrue(dash_file.exists())
            html = dash_file.read_text(encoding="utf-8")

            # Animated bouncer / VIP club hero visual and live polling remain intact
            self.assertIn("<style>", html)
            self.assertIn("@keyframes", html)
            self.assertIn("bouncer", html.lower())
            self.assertIn('<table class="logs-table">', html)
            self.assertIn('pollLiveStats();', html)
            self.assertIn('window.applyLiveStats = function(data)', html)
            self.assertIn('latestEventKey !== currentStats.lastEventKey', html)

            # Honest conservative metrics: 2368 tokens (~4s) + 1 blocked loop (60s) = 64s -> "1m"
            self.assertIn("est. @ $3/1M tokens", html)
            self.assertIn("Est. Time Saved", html)
            self.assertIn("est. wall-clock time", html)
            self.assertIn("1m", html)
            self.assertNotIn("AI Quota Extended", html)
            self.assertNotIn("quota_hours_rescued", html)
            self.assertNotIn("3-Stage Optimization Benchmark", html)

            # Removed Mind Concierge waitlist / modal / placeholder form
            self.assertNotIn("Join the Mind Concierge Waitlist", html)
            self.assertNotIn("desktopBetaModal", html)
            self.assertNotIn("REPLACE_WITH_YOUR_FORM_ID", html)
            self.assertNotIn("openDesktopBetaModal", html)

            # Obsidian disabled by default: ADR timeline and audio briefing omitted
            self.assertNotIn("Preview Audio Briefing", html)
            self.assertNotIn("speechTextDisplay", html)
            self.assertNotIn("Second Brain ADR Timeline", html)
            self.assertNotIn("0 architecture decisions", html)
            self.assertNotIn("auto-documents architecture", html)

            # Zero legacy telemetry/obfuscation, fake success banners, or deleted v2 copy
            html_no_data_uris = re.sub(r'data:image/[^"\']+', '', html)
            forbidden_apps_script = ".".join(["script", "google", "com"])
            forbidden_b64_apps_script = base64.b64encode(
                f"https://{forbidden_apps_script}".encode("ascii")
            ).decode("ascii")[:20]
            forbidden_b64_https = base64.b64encode(b"https://").decode("ascii")[:8]
            self.assertNotIn(forbidden_apps_script, html)
            self.assertNotIn("no-cors", html)
            self.assertNotIn(forbidden_b64_apps_script, html)
            self.assertNotIn(forbidden_b64_https, html_no_data_uris)
            self.assertNotIn("atob(", html)
            self.assertNotIn("mind_concierge_webhook", html)
            self.assertNotIn("fetch(", html)
            self.assertNotIn("FlashRank", html)
            self.assertNotIn("desktopSuccessBox", html)
            self.assertNotIn("submitDesktopBetaForm", html)
            self.assertNotIn("tb_beta_user", html)

    def test_dashboard_honest_efficiency_and_obsidian_toggle(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tb_dir = tmp_path / ".tokenbouncer"
            tb_dir.mkdir(parents=True, exist_ok=True)
            stats_file = tb_dir / "stats.json"
            global_dir = tmp_path / "global_tb"

            # 1. Empty stats -> 0.0% Peak Efficiency (not 98.4%) and 0m Est. Time Saved
            stats_file.write_text(json.dumps({}), encoding="utf-8")
            with patch.dict(os.environ, {
                "TOKENBOUNCER_DIR": str(tb_dir),
                "TOKENBOUNCER_GLOBAL_DIR": str(global_dir),
            }), \
                 patch("tokenbouncer.dashboard.get_tokenbouncer_dir", return_value=tb_dir), \
                 patch("tokenbouncer.dashboard.get_project_root", return_value=tmp_path), \
                 patch("tokenbouncer.dashboard.is_obsidian_enabled", return_value=False):
                out_path = Path(dashboard.update_dashboard())

            empty_html = out_path.read_text(encoding="utf-8")
            self.assertIn("0.0%", empty_html)
            self.assertNotIn("98.4%", empty_html)
            self.assertIn("0m", empty_html)

            # 2. Low-efficiency stats -> 25.0% (not floored to 92.5%)
            stats_file.write_text(json.dumps({
                "lifetime_bytes_in": 4000,
                "lifetime_tokens_saved": 250,
            }), encoding="utf-8")
            with patch.dict(os.environ, {
                "TOKENBOUNCER_DIR": str(tb_dir),
                "TOKENBOUNCER_GLOBAL_DIR": str(global_dir),
            }), \
                 patch("tokenbouncer.dashboard.get_tokenbouncer_dir", return_value=tb_dir), \
                 patch("tokenbouncer.dashboard.get_project_root", return_value=tmp_path), \
                 patch("tokenbouncer.dashboard.is_obsidian_enabled", return_value=False):
                out_path = Path(dashboard.update_dashboard())

            low_eff_html = out_path.read_text(encoding="utf-8")
            self.assertIn("25.0%", low_eff_html)
            self.assertNotIn("92.5%", low_eff_html)

            # 3. Obsidian enabled with existing vault -> ADR timeline & audio briefing rendered
            vault_dir = tmp_path / "my_vault"
            vault_dir.mkdir()
            with patch.dict(os.environ, {
                "TOKENBOUNCER_DIR": str(tb_dir),
                "TOKENBOUNCER_GLOBAL_DIR": str(global_dir),
            }), \
                 patch("tokenbouncer.dashboard.get_tokenbouncer_dir", return_value=tb_dir), \
                 patch("tokenbouncer.dashboard.get_project_root", return_value=tmp_path), \
                 patch("tokenbouncer.dashboard.is_obsidian_enabled", return_value=True), \
                 patch("tokenbouncer.dashboard.get_vault_path", return_value=vault_dir):
                out_path = Path(dashboard.update_dashboard())

            html_obs = out_path.read_text(encoding="utf-8")
            self.assertIn("Second Brain ADR Timeline", html_obs)
            self.assertIn("Preview Audio Briefing", html_obs)
            self.assertIn("speechTextDisplay", html_obs)
            self.assertIn("auto-documents architecture", html_obs)

    def test_dashboard_fresh_zero_user_and_cli_auto_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tb_dir = tmp_path / ".tokenbouncer"
            global_dir = tmp_path / "global_tb"

            # Brand-new user: neither stats.json nor global_stats.json exists
            with patch.dict(os.environ, {
                "TOKENBOUNCER_DIR": str(tb_dir),
                "TOKENBOUNCER_GLOBAL_DIR": str(global_dir),
            }), \
                 patch("tokenbouncer.dashboard.get_tokenbouncer_dir", return_value=tb_dir), \
                 patch("tokenbouncer.dashboard.get_project_root", return_value=tmp_path), \
                 patch("tokenbouncer.dashboard.is_obsidian_enabled", return_value=False):
                out_path = Path(dashboard.update_dashboard())

            html = out_path.read_text(encoding="utf-8")
            self.assertIn(">$0.00<", html)
            self.assertIn(">0<", html)
            self.assertIn(">0.0%<", html)
            self.assertIn(">0m<", html)
            self.assertIn("No recent interceptions recorded yet", html)
            self.assertIn("Get Shareable Image", html)
            self.assertIn("downloadable PNG ROI card", html)

            # CLI `tokenbouncer dashboard`: auto-opens unless --no-open / --no-browser / CI
            import sys
            from tokenbouncer import cli
            dash_str = str(out_path)
            with patch("tokenbouncer.dashboard.update_dashboard", return_value=dash_str), \
                 patch("webbrowser.open") as mock_open:
                clean_env = {k: v for k, v in os.environ.items() if k != "CI"}
                with patch.dict(os.environ, clean_env, clear=True), \
                     patch.object(sys, "argv", ["tokenbouncer", "dashboard"]):
                    self.assertEqual(cli.main(), 0)
                mock_open.assert_called_once_with(out_path.as_uri())

                mock_open.reset_mock()
                with patch.dict(os.environ, clean_env, clear=True), \
                     patch.object(sys, "argv", ["tokenbouncer", "dashboard", "--no-open"]):
                    self.assertEqual(cli.main(), 0)
                mock_open.assert_not_called()

                mock_open.reset_mock()
                with patch.dict(os.environ, {**clean_env, "CI": "true"}, clear=True), \
                     patch.object(sys, "argv", ["tokenbouncer", "dashboard"]):
                    self.assertEqual(cli.main(), 0)
                mock_open.assert_not_called()

    def test_opt_in_gating_adr_and_vault_recall(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tb_dir = tmp_path / ".tokenbouncer"

            with patch.dict(os.environ, {"TOKENBOUNCER_DIR": str(tb_dir)}):
                # Disabled by default without creating vault or .tokenbouncer folders
                adr_res = log_decision("Test Decision", "Keep things simple", cwd=str(tmp_path))
                self.assertIn("disabled by default", adr_res.lower())
                self.assertFalse(tb_dir.exists())

                recall_res = recall_vault("architecture")
                self.assertIn("disabled by default", recall_res.lower())

                # Explicit missing vault fails gracefully
                missing_res = recall_vault("architecture", vault_dir=str(tmp_path / "missing_vault"))
                self.assertIn("vault directory not found", missing_res.lower())

                # Explicit vault + auto_expand_local with absent Ollama falls back deterministically
                vault_dir = tmp_path / "vault"
                with patch("tokenbouncer.adr_generator._expand_with_ollama", return_value=None):
                    logged = log_decision(
                        "Fallback ADR",
                        "Deterministic fallback when Ollama is offline",
                        auto_expand_local=True,
                        cwd=str(tmp_path),
                        vault_dir=str(vault_dir),
                    )
                self.assertIn("deterministic fallback", logged)
                self.assertTrue(vault_dir.exists())

    def test_global_stats_aggregation_across_projects(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            global_dir = tmp_path / "global_tb"
            proj_a = tmp_path / "proj_a"
            proj_b = tmp_path / "proj_b"
            proj_a.mkdir()
            proj_b.mkdir()
            tb_a = proj_a / ".tokenbouncer"
            tb_b = proj_b / ".tokenbouncer"

            with patch.dict(os.environ, {
                "TOKENBOUNCER_GLOBAL_DIR": str(global_dir),
                "TOKENBOUNCER_DIR": str(tb_a),
            }):
                meter_a = TokenMeter()
                meter_a.record(chars_in=4000, chars_out=1000, tool="bouncer_run", target="pytest A")

            with patch.dict(os.environ, {
                "TOKENBOUNCER_GLOBAL_DIR": str(global_dir),
                "TOKENBOUNCER_DIR": str(tb_b),
            }):
                meter_b = TokenMeter()
                meter_b.record(chars_in=8000, chars_out=2000, tool="bouncer_scout", target="app.py")

                global_stats_path = global_dir / "global_stats.json"
                global_live_path = global_dir / "global_live_stats.js"
                self.assertTrue(global_stats_path.exists())
                self.assertTrue(global_live_path.exists())

                global_data = json.loads(global_stats_path.read_text(encoding="utf-8"))
                self.assertEqual(global_data["lifetime_tokens_saved"], 2250)
                self.assertEqual(global_data["lifetime_saved_tokens"], 2250)
                self.assertEqual(global_data["calls"], 2)
                self.assertEqual(global_data["lifetime_calls"], 2)
                targets = [ev["target"] for ev in global_data["recent_events"]]
                self.assertEqual(targets, ["app.py", "pytest A"])

                live_js = global_live_path.read_text(encoding="utf-8")
                self.assertIn("window.__TB_LIVE_DATA__", live_js)
                self.assertIn("window.applyLiveStats", live_js)
                self.assertIn("2250", live_js)

                with patch("tokenbouncer.dashboard.get_project_root", return_value=proj_b):
                    out_path = Path(dashboard.update_dashboard())
                self.assertTrue(out_path.exists())
                html = out_path.read_text(encoding="utf-8")
                self.assertIn("2,250", html)
                self.assertIn("pytest A", html)
                self.assertIn("app.py", html)
                self.assertIn((global_dir / "global_live_stats.js").resolve().as_uri(), html)

if __name__ == "__main__":
    unittest.main()
