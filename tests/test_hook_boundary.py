import unittest
import tempfile
import os
import sys
import json
import shutil
import subprocess
from pathlib import Path
from tokenbouncer.hooks.tokenbouncer_pretooluse import is_tokenbouncer_project

HOOKS_DIR = Path(__file__).resolve().parent.parent / "tokenbouncer" / "hooks"
PRECOMPACT_HOOK = HOOKS_DIR / "tokenbouncer_precompact.py"

class TestHookBoundary(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_repo_without_tokenbouncer(self):
        # Repo has .git, but no .tokenbouncer
        repo_dir = Path(self.test_dir) / "my_repo"
        sub_dir = repo_dir / "src" / "deep"
        sub_dir.mkdir(parents=True)
        (repo_dir / ".git").mkdir()

        # Traversing from deep inside repo must stop at .git and return False
        self.assertFalse(is_tokenbouncer_project(str(sub_dir)))

    def test_repo_with_tokenbouncer(self):
        # Repo has .git and .tokenbouncer
        repo_dir = Path(self.test_dir) / "my_repo"
        sub_dir = repo_dir / "src" / "deep"
        sub_dir.mkdir(parents=True)
        (repo_dir / ".git").mkdir()
        (repo_dir / ".tokenbouncer").mkdir()

        # Traversing upwards finds .tokenbouncer and returns True
        self.assertTrue(is_tokenbouncer_project(str(sub_dir)))

    def test_never_treat_home_as_opt_in(self):
        # Even if home has .tokenbouncer, home boundary returns False
        home = Path.home()
        self.assertFalse(is_tokenbouncer_project(str(home)))

    def test_disabled_project(self):
        # Repo has .tokenbouncer, but .tokenbouncer/disabled exists
        repo_dir = Path(self.test_dir) / "my_repo"
        (repo_dir / ".tokenbouncer").mkdir(parents=True)
        (repo_dir / ".tokenbouncer" / "disabled").touch()

        self.assertFalse(is_tokenbouncer_project(str(repo_dir)))

    def test_subprocess_precompact_respects_project_boundary(self):
        # 1. Non-opted-in repo (.git only) -> subprocess exits 0 and writes NOTHING
        git_only = Path(self.test_dir) / "git_only_repo"
        (git_only / ".git").mkdir(parents=True)
        res_skip = subprocess.run(
            [sys.executable, str(PRECOMPACT_HOOK)],
            input=json.dumps({"trigger": "automatic", "cwd": str(git_only)}),
            cwd=str(git_only),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(res_skip.returncode, 0)
        self.assertFalse((git_only / ".tokenbouncer").exists())

        # 2. Opted-in repo (.tokenbouncer exists) -> subprocess writes session_state.md
        opted_in = Path(self.test_dir) / "opted_in_repo"
        (opted_in / ".tokenbouncer").mkdir(parents=True)
        res_ok = subprocess.run(
            [sys.executable, str(PRECOMPACT_HOOK)],
            input=json.dumps({"trigger": "automatic", "cwd": str(opted_in)}),
            cwd=str(opted_in),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(res_ok.returncode, 0)
        out = json.loads(res_ok.stdout.strip())
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PreCompact")
        self.assertTrue((opted_in / ".tokenbouncer" / "session_state.md").is_file())

if __name__ == "__main__":
    unittest.main()
