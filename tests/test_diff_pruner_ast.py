"""
Unit tests for TokenBouncer v2.1 AST Complexity, Bounded Boy Scout Rule, and Safety Checks.
"""

import os
import sys
import unittest
import tempfile
from pathlib import Path

# Add project root to path
PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokenbouncer.diff_pruner import (
    DiffPruner,
    count_ast_complexity,
    find_leaf_functions
)
import ast

class TestDiffPrunerAST(unittest.TestCase):
    def setUp(self):
        self.pruner = DiffPruner()

    def test_find_leaf_functions_classes_and_methods(self):
        """Test leaf function locator accurately extracts top-level and class methods."""
        code = """
def top_level_one():
    pass

class MyService:
    def method_a(self):
        pass

    async def method_b(self):
        pass

def top_level_two():
    pass
"""
        tree = ast.parse(code)
        leafs = find_leaf_functions(tree)
        names = [l[0] for l in leafs]
        self.assertEqual(names, ["top_level_one", "MyService.method_a", "MyService.method_b", "top_level_two"])

    def test_count_ast_complexity_branching_and_safety(self):
        """Test branching counting, try/except tracking, and nesting depth."""
        code = """
def complex_func(x):
    try:
        if x > 0:
            for i in range(x):
                if i % 2 == 0:
                    print(i)
    except Exception as e:
        pass
"""
        tree = ast.parse(code)
        comp = count_ast_complexity(tree)
        self.assertEqual(comp["try_except"], 1)
        self.assertGreaterEqual(comp["branches"], 3)  # if, for, if
        self.assertGreaterEqual(comp["max_depth"], 3)

    def test_bounded_boy_scout_sprawl_alert(self):
        """Test that modifying > 2 leaf functions triggers SPRAWL_ALERT."""
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = os.path.join(tmpdir, "service.py")
            # Create pre-file with 3 methods
            code = """def func_one():
    print("one")

def func_two():
    print("two")

def func_three():
    print("three")
"""
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(code)

            # Simulated diff modifying all 3 functions
            diff = """diff --git a/service.py b/service.py
--- a/service.py
+++ b/service.py
@@ -1,3 +1,3 @@
-def func_one():
+def func_one(): # edit 1
     print("one")
@@ -4,3 +4,3 @@
-def func_two():
+def func_two(): # edit 2
     print("two")
@@ -7,3 +7,3 @@
-def func_three():
+def func_three(): # edit 3
     print("three")
"""
            # Create git repo to test git show HEAD
            import subprocess
            subprocess.run(["git", "init"], cwd=tmpdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=tmpdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmpdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "add", "service.py"], cwd=tmpdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "commit", "-m", "init"], cwd=tmpdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            # Update working copy with edits
            with open(file_path, "w", encoding="utf-8") as f:
                f.write("""def func_one(): # edit 1
    print("one")

def func_two(): # edit 2
    print("two")

def func_three(): # edit 3
    print("three")
""")

            report = self.pruner.review(diff=diff, cwd=tmpdir, use_ollama=False)
            self.assertIn("SPRAWL_ALERT", report)
            self.assertIn("Rejected", report)

    def test_safety_alert_stripped_try_except(self):
        """Test that deleting a try/except block triggers SAFETY_ALERT."""
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = os.path.join(tmpdir, "safe_func.py")
            init_code = """def run_operation():
    try:
        do_work()
    except Exception:
        fallback()
"""
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(init_code)

            import subprocess
            subprocess.run(["git", "init"], cwd=tmpdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=tmpdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmpdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "add", "safe_func.py"], cwd=tmpdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "commit", "-m", "init"], cwd=tmpdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            # Post code removes try/except
            stripped_code = """def run_operation():
    do_work()
"""
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(stripped_code)

            diff = """diff --git a/safe_func.py b/safe_func.py
--- a/safe_func.py
+++ b/safe_func.py
@@ -1,5 +1,2 @@
 def run_operation():
-    try:
-        do_work()
-    except Exception:
-        fallback()
+    do_work()
"""
            report = self.pruner.review(diff=diff, cwd=tmpdir, use_ollama=False)
            self.assertIn("SAFETY_ALERT", report)
            self.assertIn("Removed error handling", report)

if __name__ == "__main__":
    unittest.main()
