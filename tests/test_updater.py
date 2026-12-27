import hashlib
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tokenbouncer import config, updater

OWNER = "owner@example.com"
OUTSIDER = "contrib@example.com"


def git(cwd, *args, email=OWNER):
    return subprocess.run(
        ["git", "-c", f"user.email={email}", "-c", "user.name=" + email.split("@")[0], *args],
        cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace", check=True
    ).stdout.strip()


class UpdaterTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._orig_hashes = updater.MAINTAINER_EMAIL_SHA256
        updater.MAINTAINER_EMAIL_SHA256 = {hashlib.sha256(OWNER.encode()).hexdigest()}

        self.remote = self.tmp / "remote.git"
        git(self.tmp, "init", "--bare", "-b", "main", str(self.remote))
        self.local = self.tmp / "local"
        git(self.tmp, "clone", str(self.remote), str(self.local))
        git(self.local, "checkout", "-b", "main")
        (self.local / "app.txt").write_text("v1\n", encoding="utf-8")
        git(self.local, "add", ".")
        git(self.local, "commit", "-m", "v1")
        git(self.local, "push", "-u", "origin", "main")

        self.other = self.tmp / "other"
        git(self.tmp, "clone", str(self.remote), str(self.other))

    def tearDown(self):
        updater.MAINTAINER_EMAIL_SHA256 = self._orig_hashes
        shutil.rmtree(self.tmp, ignore_errors=True)

    def push_remote_commit(self, email, msg="feat: change"):
        (self.other / "app.txt").write_text(msg + "\n", encoding="utf-8")
        git(self.other, "commit", "-am", msg, email=email)
        git(self.other, "push", "origin", "main", email=email)


class TestConsentGate(UpdaterTestBase):
    def test_up_to_date(self):
        self.assertEqual(updater.run_update(repo=self.local, out=lambda m: None), 0)

    def test_decline_changes_nothing(self):
        self.push_remote_commit(OUTSIDER)
        before = git(self.local, "rev-parse", "HEAD")
        rc = updater.run_update(repo=self.local, input_fn=lambda _: "n", out=lambda m: None)
        self.assertEqual(rc, 0)
        self.assertEqual(git(self.local, "rev-parse", "HEAD"), before)

    def test_check_only_never_prompts_or_applies(self):
        self.push_remote_commit(OUTSIDER)
        before = git(self.local, "rev-parse", "HEAD")

        def boom(_):
            raise AssertionError("must not prompt in --check mode")

        self.assertEqual(updater.run_update(repo=self.local, check_only=True, input_fn=boom, out=lambda m: None), 0)
        self.assertEqual(git(self.local, "rev-parse", "HEAD"), before)

    def test_accept_applies_and_flags_external_author(self):
        self.push_remote_commit(OUTSIDER, "feat: outsider change")
        lines = []
        rc = updater.run_update(repo=self.local, input_fn=lambda _: "y", out=lines.append)
        self.assertEqual(rc, 0)
        self.assertEqual((self.local / "app.txt").read_text(encoding="utf-8").strip(), "feat: outsider change")
        self.assertTrue(any("external" in line for line in lines))

    def test_maintainer_commit_not_flagged_external(self):
        self.push_remote_commit(OWNER)
        commits = (updater.fetch(self.local, 10), updater.pending_commits(self.local))[1]
        self.assertEqual(len(commits), 1)
        self.assertFalse(commits[0]["external"])

    def test_dirty_tree_blocks_update(self):
        self.push_remote_commit(OUTSIDER)
        (self.local / "app.txt").write_text("local edit\n", encoding="utf-8")
        rc = updater.run_update(repo=self.local, input_fn=lambda _: "y", out=lambda m: None)
        self.assertEqual(rc, 1)
        self.assertEqual((self.local / "app.txt").read_text(encoding="utf-8"), "local edit\n")

    def test_background_check_is_read_only_and_writes_status(self):
        self.push_remote_commit(OUTSIDER)
        before = git(self.local, "rev-parse", "HEAD")
        status = updater.check_for_updates(repo=self.local, force=True, timeout=10)
        self.assertTrue(status["updates_available"])
        self.assertEqual(status["external_authors"], ["contrib"])
        self.assertEqual(git(self.local, "rev-parse", "HEAD"), before)
        self.assertIn("tokenbouncer update", updater.update_notice(status))

    def test_smoke_test_failure_rolls_back_via_pytest(self):
        (self.other / "tests").mkdir(exist_ok=True)
        (self.other / "tests" / "test_updater.py").write_text(
            "def test_broken():\n    assert False\n", encoding="utf-8"
        )
        git(self.other, "add", ".")
        git(self.other, "commit", "-m", "chore: broken smoke test", email=OWNER)
        git(self.other, "push", "origin", "main", email=OWNER)

        before = git(self.local, "rev-parse", "HEAD")
        lines = []
        rc = updater.run_update(repo=self.local, assume_yes=True, out=lines.append)
        self.assertEqual(rc, 1)
        self.assertEqual(git(self.local, "rev-parse", "HEAD"), before)
        self.assertTrue(any("rolled back" in line for line in lines))


class TestPushGuard(UpdaterTestBase):
    def _push_line(self, ref="refs/heads/main"):
        sha = git(self.local, "rev-parse", "HEAD")
        return f"refs/heads/x {sha} {ref} {updater.ZERO_SHA}\n"

    def test_outsider_blocked_from_main(self):
        git(self.local, "config", "user.email", OUTSIDER)
        self.assertEqual(updater.guard_push(self._push_line(), repo=self.local, err=lambda m: None), 1)

    def test_outsider_allowed_on_feature_branch(self):
        git(self.local, "config", "user.email", OUTSIDER)
        line = self._push_line("refs/heads/feature/x")
        self.assertEqual(updater.guard_push(line, repo=self.local, err=lambda m: None), 0)

    def test_maintainer_push_still_audited(self):
        git(self.local, "config", "user.email", OWNER)
        fake_token = "gh" + "p_" + "A" * 36  # assembled at runtime so this test file itself stays clean
        (self.local / "leak.txt").write_text(f"token {fake_token}\n", encoding="utf-8")
        git(self.local, "add", ".")
        git(self.local, "commit", "-m", "oops")
        self.assertEqual(updater.guard_push(self._push_line(), repo=self.local, err=lambda m: None), 1)


class TestAutoUpdateOptInAndNonGit(unittest.TestCase):
    def test_auto_update_defaults_false_and_background_check_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            with mock.patch.dict("os.environ", {}, clear=False) as env:
                env.pop("TOKENBOUNCER_AUTO_UPDATE", None)
                env.pop("TOKENBOUNCER_DIR", None)
                self.assertFalse(config.is_auto_update_enabled(str(ws)))
                with mock.patch.object(threading, "Thread") as mock_thread:
                    updater.start_background_check(repo_dir=ws)
                    mock_thread.assert_not_called()

    def test_auto_update_enabled_from_config(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            cfg_dir = ws / ".tokenbouncer"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "config.json").write_text(json.dumps({"auto_update": True}), encoding="utf-8")
            with mock.patch.dict("os.environ", {}, clear=False) as env:
                env.pop("TOKENBOUNCER_AUTO_UPDATE", None)
                env.pop("TOKENBOUNCER_DIR", None)
                self.assertTrue(config.is_auto_update_enabled(str(ws)))
            with mock.patch.dict("os.environ", {"TOKENBOUNCER_AUTO_UPDATE": "0"}, clear=False) as env:
                env.pop("TOKENBOUNCER_DIR", None)
                self.assertFalse(config.is_auto_update_enabled(str(ws)))

    def test_non_git_wheel_install_returns_zero_with_pip_instructions(self):
        with tempfile.TemporaryDirectory() as td:
            non_git_dir = Path(td)
            lines = []
            rc = updater.run_update(repo=non_git_dir, out=lines.append)
            self.assertEqual(rc, 0)
            output = "\n".join(lines)
            self.assertIn("pip install --upgrade tokenbouncer", output)
            self.assertIn("pipx upgrade tokenbouncer", output)

            # Also verify when find_repo_root() returns None (wheel install without explicit repo arg)
            lines_none = []
            with mock.patch.object(updater, "find_repo_root", return_value=None):
                rc_none = updater.run_update(out=lines_none.append)
            self.assertEqual(rc_none, 0)
            output_none = "\n".join(lines_none)
            self.assertIn("pip install --upgrade tokenbouncer", output_none)
            self.assertIn("pipx upgrade tokenbouncer", output_none)

            # check_for_updates and start_background_check must return cleanly with no error
            self.assertIsNone(updater.check_for_updates(repo=non_git_dir, force=True))
            with mock.patch.object(threading, "Thread") as mock_thread:
                updater.start_background_check(repo_dir=non_git_dir, force=True)
                mock_thread.assert_not_called()


if __name__ == "__main__":
    unittest.main()
