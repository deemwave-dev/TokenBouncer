"""
Unit tests for Sprint 2:
- Tree-Sitter Multi-Scale AST Extraction (L0 Map, L1 Structural, L2 Symbol Body)
- Decorator preservation on Level 2 slices
- Exact line number prefixes on Level 2 slices
- Multi-language support (Python and TypeScript)
- Compaction-safe unchanged-file blocker with Turn-TTL
- Unified directory/glob gating via bouncer_scout
"""

import os
import sys
import unittest
import tempfile
import shutil

from unittest.mock import patch

# Add parent directory to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tokenbouncer.local_scout import scout_file, TreeSitterExtractor
from tokenbouncer.state_db import GLOBAL_STATE_DB

class TestSprint2(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.test_dir, ".git"), exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_python_multi_scale(self):
        py_code = '''"""Module docstring for auth module."""
import os
from .utils import helper

@app.route("/login")
def login(username: str, password: str) -> bool:
    """Authenticates the user."""
    return True

class Account:
    """Manages user accounts."""
    @property
    def is_active(self) -> bool:
        return True

    def update_password(self, new_pw: str) -> None:
        pass
'''
        f_path = os.path.join(self.test_dir, "auth.py")
        with open(f_path, "w", encoding="utf-8") as f:
            f.write(py_code)

        # 1. Level 0: Map
        map_res = scout_file(f_path, scale="map", force_refresh=True, cwd=self.test_dir)
        self.assertIn("Module docstring for auth module", map_res)
        self.assertIn("Exports:", map_res)
        self.assertIn("Local deps: .utils", map_res)

        # 2. Level 1: Structural Skeleton
        struct_res = scout_file(f_path, scale="structural", force_refresh=True, cwd=self.test_dir)
        self.assertIn("def login(username: str, password: str) -> bool: [L", struct_res)
        self.assertIn("class Account:", struct_res)
        self.assertIn("def update_password", struct_res)
        self.assertIn("Authenticates the user", struct_res)

        # 3. Level 2: Surgical Symbol with Decorator
        sym_res = scout_file(f_path, symbol="login", force_refresh=True, cwd=self.test_dir)
        self.assertIn('@app.route("/login")', sym_res)
        self.assertIn("def login(username: str, password: str) -> bool:", sym_res)
        self.assertIn("return True", sym_res)

        # 4. Level 2: Class Method
        method_res = scout_file(f_path, symbol="Account.update_password", force_refresh=True, cwd=self.test_dir)
        self.assertIn("def update_password(self, new_pw: str) -> None:", method_res)
        self.assertIn("pass", method_res)

    def test_typescript_multi_scale(self):
        ts_code = '''import { config } from "./config";

export interface User {
    id: string;
    email: string;
}

export class AuthService {
    @Injectable()
    async authenticate(token: string): Promise<boolean> {
        return token.length > 0;
    }
}
'''
        f_path = os.path.join(self.test_dir, "auth.ts")
        with open(f_path, "w", encoding="utf-8") as f:
            f.write(ts_code)

        # Structural
        res = scout_file(f_path, scale="structural", force_refresh=True, cwd=self.test_dir)
        self.assertIn("AuthService", res)
        self.assertIn("authenticate", res)
        self.assertIn("[L", res)

        # Symbol slice with decorator
        sym_res = scout_file(f_path, symbol="AuthService.authenticate", force_refresh=True, cwd=self.test_dir)
        self.assertIn("authenticate", sym_res)
        self.assertIn("Promise<boolean>", sym_res)

    def test_repeated_reads_unchanged_file_succeed(self):
        py_code = 'def compute_tax(amount: float) -> float:\n    return amount * 0.2\n'
        f_path = os.path.join(self.test_dir, "tax.py")
        with open(f_path, "w", encoding="utf-8") as f:
            f.write(py_code)

        # First read: extracts structure
        r1 = scout_file(f_path, scale="structural", force_refresh=True, cwd=self.test_dir)
        self.assertIn("def compute_tax", r1)

        # Repeated reads of unchanged file must succeed without any TTL block
        r2 = scout_file(f_path, scale="structural", force_refresh=False, cwd=self.test_dir)
        self.assertIn("def compute_tax", r2)
        self.assertNotIn("[Blocked: Unchanged", r2)

        r3 = scout_file(f_path, scale="structural", force_refresh=False, cwd=self.test_dir)
        self.assertIn("def compute_tax", r3)
        self.assertNotIn("[Blocked: Unchanged", r3)

    def test_unified_directory_scout(self):
        f1 = os.path.join(self.test_dir, "auth_helper.py")
        f2 = os.path.join(self.test_dir, "db_helper.py")
        with open(f1, "w", encoding="utf-8") as f:
            f.write("def auth(): pass\n")
        with open(f2, "w", encoding="utf-8") as f:
            f.write("def db(): pass\n")

        glob_res = scout_file(f"{self.test_dir}/*", cwd=self.test_dir)
        self.assertIn("[TokenBouncer Scout: Glob", glob_res)
        self.assertIn("Discovered 2 files", glob_res)
        self.assertIn("auth_helper.py", glob_res)
        self.assertIn("db_helper.py", glob_res)
        self.assertNotIn("TokenBouncer Gate:", glob_res)

        dir_res = scout_file(self.test_dir, cwd=self.test_dir)
        self.assertIn("[TokenBouncer Scout: Directory", dir_res)
        self.assertIn("Discovered 2 files", dir_res)
        self.assertIn("auth_helper.py", dir_res)
        self.assertIn("db_helper.py", dir_res)

    def test_javascript_worker_and_large_directory_gate(self):
        js_code = "\n".join([
            "/** Worker helper */",
            "async function processAndEnqueue(env, note) { return env; }",
            "export default {",
            "  async fetch(request, env) {",
            "    return new Response('ok');",
            "  }",
            "};",
        ]) + "\n" + ("// padding line for non-fast-path\n" * 110)
        js_path = os.path.join(self.test_dir, "worker.js")
        with open(js_path, "w", encoding="utf-8") as f:
            f.write(js_code)

        res = scout_file(js_path, scale="structural", force_refresh=True, cwd=self.test_dir)
        self.assertIn("processAndEnqueue", res)
        self.assertIn("fetch", res)
        self.assertRegex(res, r"\[L\d+-\d+\]")

        # Verify TS/JS structural scouting emits head_fallback (NOT STRUCTURAL) when tree-sitter is unavailable
        ts_path = os.path.join(self.test_dir, "service.ts")
        with open(ts_path, "w", encoding="utf-8") as f:
            f.write(
                "export class TokenService {\n"
                "  async verify(tok: string): Promise<boolean> {\n"
                "    return tok.length > 0;\n"
                "  }\n"
                "}\n"
                + ("// padding line for non-fast-path\n" * 110)
            )
        with patch.object(TreeSitterExtractor, "_process_with_tslp", return_value=None), \
             patch.object(TreeSitterExtractor, "get_parser", return_value=None):
            js_fallback = scout_file(js_path, scale="structural", force_refresh=True, cwd=self.test_dir)
            self.assertIn("head_fallback", js_fallback)
            self.assertNotIn("STRUCTURAL", js_fallback)
            self.assertIn("processAndEnqueue", js_fallback)

            ts_fallback = scout_file(ts_path, scale="structural", force_refresh=True, cwd=self.test_dir)
            self.assertIn("head_fallback", ts_fallback)
            self.assertNotIn("STRUCTURAL", ts_fallback)
            self.assertIn("TokenService", ts_fallback)

        # Directory scouting without query returns all discovered files cleanly (up to 200 display cap)
        notes_dir = os.path.join(self.test_dir, "notes")
        os.makedirs(notes_dir, exist_ok=True)
        for i in range(15):
            with open(os.path.join(notes_dir, f"note_{i:03d}.md"), "w", encoding="utf-8") as f:
                f.write(f"# Note {i}\n")
        all_res = scout_file(self.test_dir, cwd=self.test_dir)
        self.assertIn("Discovered 17 files", all_res)
        self.assertIn("worker.js", all_res)
        self.assertIn("service.ts", all_res)
        self.assertIn("note_014.md", all_res)

        # Large directory (>200 files) caps output cleanly and supports query narrowing
        for i in range(15, 210):
            with open(os.path.join(notes_dir, f"note_{i:03d}.md"), "w", encoding="utf-8") as f:
                f.write(f"# Note {i}\n")
        large_res = scout_file(self.test_dir, cwd=self.test_dir)
        self.assertIn("more files", large_res)
        filtered_res = scout_file(self.test_dir, query="worker", cwd=self.test_dir)
        self.assertIn("worker.js", filtered_res)

if __name__ == "__main__":
    unittest.main()
