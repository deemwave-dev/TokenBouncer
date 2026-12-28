"""
TokenBouncer — Diff Pruner & Lazy Senior Auditor (diff_pruner.py)
================================================================
Zero-RAM, deterministic pre-commit code review tool:
1. Detects newly introduced dependencies across npm, pip, cargo, and go.
2. Flags code bloat and large addition/deletion ratios (YAGNI).
3. Identifies opportunities to replace custom logic with standard library built-ins.
4. Optional offline Ollama bridge (qwen2.5-coder:3b) for natural-language senior review.
5. Works 100% offline with zero external dependencies and zero-RAM footprint.
"""

import os
import ast
import re
import json
import subprocess
import urllib.request
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple, Set
from tokenbouncer.meter import GLOBAL_METER
from tokenbouncer.config import get_logger, is_ollama_enabled

logger = get_logger(__name__)

OLLAMA_GENERATE_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen2.5-coder:3b"

# Dependency manifest files to guard against accidental bloat
DEP_MANIFEST_PATTERNS = [
    r"package\.json$",
    r"pyproject\.toml$",
    r"requirements(?:\.txt|/.*\.txt)$",
    r"Pipfile$",
    r"Cargo\.toml$",
    r"go\.mod$",
    r"pom\.xml$",
    r"build\.gradle(?:\.kts)?$"
]

# Common anti-patterns where standard library / native features should be used
STDLIB_HEURISTICS = [
    {
        "pattern": re.compile(r"def\s+(?:deep_?copy|clone_?dict|clone_?object)", re.IGNORECASE),
        "suggestion": "Custom copy function detected. Use standard library 'copy.deepcopy' (Python) or 'structuredClone' (JS)."
    },
    {
        "pattern": re.compile(r"def\s+(?:lru_?cache|memoize|cache_?result)", re.IGNORECASE),
        "suggestion": "Custom memoization detected. Use 'functools.lru_cache' or 'functools.cache'."
    },
    {
        "pattern": re.compile(r"def\s+(?:generate_?uuid|uuid4|create_?guid)", re.IGNORECASE),
        "suggestion": "Custom UUID function detected. Use standard library 'uuid.uuid4()' or 'crypto.randomUUID()'."
    },
    {
        "pattern": re.compile(r"def\s+(?:parse_?csv|format_?csv|to_?csv)", re.IGNORECASE),
        "suggestion": "Custom CSV helper detected. Prefer Python's built-in 'csv' module."
    },
    {
        "pattern": re.compile(r"(?:class|function)\s+(?:DatePicker|ModalBackdrop|CustomDialog)", re.IGNORECASE),
        "suggestion": "Custom UI component detected. Verify if native HTML5 (<input type='date'> or <dialog>) suffices."
    }
]


def count_ast_complexity(tree: ast.AST) -> Dict[str, int]:
    """Counts branching statements, error handlers, and max nesting depth in an AST."""
    counts = {
        "branches": 0,
        "try_except": 0,
        "asserts": 0,
        "max_depth": 0
    }

    def visit(node, current_depth=0):
        if isinstance(node, (ast.If, ast.For, ast.While, ast.AsyncFor, ast.BoolOp)):
            counts["branches"] += 1
        elif isinstance(node, ast.Try):
            counts["try_except"] += 1
        elif isinstance(node, ast.Assert):
            counts["asserts"] += 1

        counts["max_depth"] = max(counts["max_depth"], current_depth)

        next_depth = current_depth + 1 if isinstance(
            node,
            (ast.If, ast.For, ast.While, ast.Try, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ) else current_depth

        for child in ast.iter_child_nodes(node):
            visit(child, next_depth)

    visit(tree, 0)
    return counts

def find_leaf_functions(tree: ast.AST) -> List[Tuple[str, int, int, ast.AST]]:
    """Returns list of (full_name, start_line, end_line, node) for top-level functions and class methods."""
    results = []

    class ScopeVisitor(ast.NodeVisitor):
        def __init__(self):
            self.class_stack = []
            self.inside_function = False

        def visit_ClassDef(self, node):
            if not self.inside_function:
                self.class_stack.append(node.name)
                self.generic_visit(node)
                self.class_stack.pop()

        def visit_FunctionDef(self, node):
            if not self.inside_function:
                name = ".".join(self.class_stack + [node.name]) if self.class_stack else node.name
                end_line = getattr(node, "end_lineno", node.lineno)
                results.append((name, node.lineno, end_line, node))
                self.inside_function = True
                self.generic_visit(node)
                self.inside_function = False
            else:
                self.generic_visit(node)

        def visit_AsyncFunctionDef(self, node):
            if not self.inside_function:
                name = ".".join(self.class_stack + [node.name]) if self.class_stack else node.name
                end_line = getattr(node, "end_lineno", node.lineno)
                results.append((name, node.lineno, end_line, node))
                self.inside_function = True
                self.generic_visit(node)
                self.inside_function = False
            else:
                self.generic_visit(node)

    ScopeVisitor().visit(tree)
    return results

class DiffPruner:
    """Performs deterministic heuristics and optional local LLM audits on Git diffs."""

    def __init__(self):
        pass

    def get_git_diff(self, cwd: Optional[str] = None, staged_only: bool = False) -> Tuple[str, Optional[str]]:
        """Extracts the active git diff from the working repository."""
        work_dir = Path(cwd).resolve() if cwd else Path.cwd()
        cmd = ["git", "diff", "--cached"] if staged_only else ["git", "diff", "HEAD"]

        try:
            repo_check = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=str(work_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if repo_check.returncode != 0 or repo_check.stdout.strip().lower() != "true":
                stderr_msg = repo_check.stderr.strip()
                if "not a git repository" in stderr_msg.lower() or repo_check.returncode != 0:
                    return "", f"Not a git repository: {work_dir}"

            res = subprocess.run(
                cmd,
                cwd=str(work_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            # If 'git diff HEAD' failed (e.g. repo has no commits yet), fallback to plain 'git diff'
            if res.returncode != 0 and not staged_only:
                res = subprocess.run(
                    ["git", "diff"],
                    cwd=str(work_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )

            if res.returncode != 0:
                stderr_msg = res.stderr.strip()
                if "not a git repository" in stderr_msg.lower():
                    return "", f"Not a git repository: {work_dir}"
                return "", f"Git diff failed: {stderr_msg or f'exit code {res.returncode}'}"

            diff_text = res.stdout.strip()
            if not diff_text:
                return "", None
            return diff_text, None
        except Exception as e:
            logger.warning("Git diff execution failed in %s: %s", work_dir, e)
            return "", f"Git diff execution failed: {str(e)}"

    def analyze_diff(self, diff_text: str, cwd: Optional[str] = None) -> Dict[str, Any]:
        """Analyzes a git diff using pure deterministic Python heuristics & AST scope checks."""
        work_dir = str(Path(cwd).resolve()) if cwd else os.getcwd()
        lines = diff_text.splitlines()
        added_lines = 0
        deleted_lines = 0
        current_file = ""
        files_changed = set()
        file_modified_lines: Dict[str, Set[int]] = {}
        dep_alerts = []
        stdlib_alerts = []
        sprawl_alerts = []
        safety_alerts = []
        elegance_notes = []

        curr_post_line = 0

        for line in lines:
            if line.startswith("diff --git"):
                parts = line.split()
                if len(parts) >= 4:
                    current_file = parts[3].lstrip("b/")
                    files_changed.add(current_file)
                    if current_file not in file_modified_lines:
                        file_modified_lines[current_file] = set()
            elif line.startswith("@@ "):
                # Parse hunk header: @@ -old,len +new,len @@
                match = re.search(r"\+([0-9]+)(?:,([0-9]+))?", line)
                if match:
                    curr_post_line = int(match.group(1))
            elif line.startswith("+++ ") or line.startswith("--- "):
                continue
            elif line.startswith("+"):
                added_lines += 1
                if current_file:
                    file_modified_lines[current_file].add(curr_post_line)
                curr_post_line += 1
                content = line[1:].strip()

                # Check for manifest modifications introducing new packages
                for pattern in DEP_MANIFEST_PATTERNS:
                    if current_file and re.search(pattern, current_file, re.IGNORECASE):
                        if any(k in content for k in [":", ">=", "==", "~=", "^", "@"]) and not content.startswith("//") and not content.startswith("#"):
                            dep_alerts.append(f"{current_file}: '{content}'")

                # Check for standard library / reinvented wheel heuristics
                for check in STDLIB_HEURISTICS:
                    if check["pattern"].search(content):
                        alert_msg = f"{current_file} -> {check['suggestion']}"
                        if alert_msg not in stdlib_alerts:
                            stdlib_alerts.append(alert_msg)

            elif line.startswith("-"):
                deleted_lines += 1
            else:
                curr_post_line += 1

        # Run AST Structural & Safety checks on Python files
        for f_path in files_changed:
            if not f_path.endswith(".py"):
                continue

            full_post_path = os.path.join(work_dir, f_path)
            if not os.path.isfile(full_post_path):
                continue

            try:
                with open(full_post_path, "r", encoding="utf-8", errors="replace") as pf:
                    post_source = pf.read()
                post_tree = ast.parse(post_source)
            except Exception as exc:
                logger.warning("Failed to parse post-change Python AST for %s: %s", f_path, exc)
                continue

            # Fetch pre-edit source via git show HEAD:<norm_path>
            norm_relpath = f_path.replace("\\", "/")
            pre_source = ""
            try:
                res = subprocess.run(
                    ["git", "show", f"HEAD:{norm_relpath}"],
                    cwd=work_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5
                )
                if res.returncode == 0:
                    pre_source = res.stdout
            except Exception as exc:
                logger.warning("Failed to read git HEAD source for %s: %s", norm_relpath, exc)

            # If pre_source is empty, file is Greenfield (Rule 6a) -> skip sprawl/deletion checks
            if not pre_source.strip():
                elegance_notes.append(f"{f_path}: Greenfield new module (Rule 6a applied).")
                continue

            try:
                pre_tree = ast.parse(pre_source)
            except Exception as exc:
                logger.warning("Failed to parse pre-change Python AST for %s: %s", f_path, exc)
                continue

            post_funcs = find_leaf_functions(post_tree)
            pre_funcs = {f[0]: f for f in find_leaf_functions(pre_tree)}
            mod_lines = file_modified_lines.get(f_path, set())

            # Identify leaf functions modified by the diff
            modified_funcs = [
                f for f in post_funcs
                if any(f[1] <= l <= f[2] for l in mod_lines)
            ]

            existing_modified = [f for f in modified_funcs if f[0] in pre_funcs]

            # Sprawl Check: Max 2 modified existing functions
            if len(existing_modified) > 2:
                func_names = ", ".join(f[0] for f in existing_modified)
                sprawl_alerts.append(
                    f"{f_path}: Modified {len(existing_modified)} existing functions/methods ({func_names}). "
                    f"Bounded Boy Scout Rule (Rule 6b) permits at most 2 modified existing functions."
                )

            # Safety Check & Complexity Check per modified function
            for f_name, start_l, end_l, post_node in modified_funcs:
                if f_name in pre_funcs:
                    _, _, _, pre_node = pre_funcs[f_name]
                    pre_comp = count_ast_complexity(pre_node)
                    post_comp = count_ast_complexity(post_node)

                    # Safety check: if try_except blocks removed
                    if pre_comp["try_except"] > 0 and post_comp["try_except"] == 0:
                        safety_alerts.append(
                            f"{f_path} ({f_name}): Removed error handling (try/except) blocks without replacement."
                        )

                    # Complexity delta: reward lower or equal branching
                    if post_comp["branches"] <= pre_comp["branches"] and post_comp["max_depth"] <= pre_comp["max_depth"]:
                        elegance_notes.append(
                            f"{f_path} ({f_name}): Structural complexity preserved or reduced "
                            f"(branches: {pre_comp['branches']}->{post_comp['branches']}, depth: {pre_comp['max_depth']}->{post_comp['max_depth']})."
                        )

        bloat_ratio = (added_lines / max(1, deleted_lines)) if deleted_lines > 0 else added_lines

        return {
            "files_count": len(files_changed),
            "files": list(files_changed),
            "added_lines": added_lines,
            "deleted_lines": deleted_lines,
            "bloat_ratio": round(bloat_ratio, 2),
            "dep_alerts": dep_alerts,
            "stdlib_alerts": stdlib_alerts,
            "sprawl_alerts": sprawl_alerts,
            "safety_alerts": safety_alerts,
            "elegance_notes": elegance_notes
        }

    def _query_ollama(self, diff_snippet: str) -> Optional[str]:
        """Lightweight offline query to local Ollama (if available) with strict 5-second timeout."""
        try:
            prompt = (
                "You are the laziest senior developer in the room reviewing this code diff. "
                "In 2 to 3 concise bullet points, identify: "
                "1) Any speculative code or unnecessary abstraction that should be deleted (YAGNI). "
                "2) Any standard library or native feature that can simplify this code. "
                "Keep your response strictly under 50 words. Do not write introductory text.\n\n"
                f"Diff:\n{diff_snippet[:2500]}"
            )

            payload = json.dumps({
                "model": OLLAMA_MODEL,
                "prompt": prompt,
                "stream": False
            }).encode("utf-8")

            req = urllib.request.Request(
                OLLAMA_GENERATE_URL,
                data=payload,
                headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data.get("response", "").strip()
        except Exception as exc:
            logger.warning("Ollama diff review query failed: %s", exc)
            return None

    def review(
        self,
        diff: Optional[str] = None,
        cwd: Optional[str] = None,
        staged_only: bool = False,
        use_ollama: bool = False
    ) -> str:
        """Audits active Git diffs or provided diff text for over-engineering and dependency bloat."""
        if diff is not None:
            diff_text = diff.strip()
            err = None
        else:
            diff_text, err = self.get_git_diff(cwd=cwd, staged_only=staged_only)

        if err:
            return f"⚠️ [TokenBouncer Review Error]: {err}"

        if not diff_text:
            return "🛡️ [TokenBouncer Review]\n✅ Working tree is clean. No uncommitted diffs to audit."

        # Run fast deterministic analysis
        analysis = self.analyze_diff(diff_text, cwd=cwd)

        findings: List[str] = []

        # 1. Dependency Alerts
        if analysis["dep_alerts"]:
            dep_lines = "\n    • ".join(analysis["dep_alerts"][:5])
            findings.append(
                f"🚨 [DEP_ALERT] New dependency modifications detected:\n    • {dep_lines}\n"
                "    -> Mandatory Contract: Verify if this can be solved using standard library built-ins."
            )
        else:
            findings.append("✅ [DEP_GUARD] Zero new third-party dependencies introduced.")

        # 2. Stdlib & Native Feature Heuristics
        if analysis["stdlib_alerts"]:
            for alert in analysis["stdlib_alerts"][:4]:
                findings.append(f"💡 [STDLIB_OPPORTUNITY] {alert}")

        # 3. Code Volume & Bloat Assessment
        added = analysis["added_lines"]
        deleted = analysis["deleted_lines"]
        if added > 100 and deleted < 10:
            findings.append(
                f"⚠️ [YAGNI_WARNING] Large diff ratio (+{added} lines, -{deleted} lines across {analysis['files_count']} files).\n"
                "    -> Verify if speculative helpers, premature abstractions, or unused wrappers can be pruned."
            )
        else:
            findings.append(f"📊 [DIFF_STATS] +{added} lines, -{deleted} lines across {analysis['files_count']} file(s).")

        # 4. AST Sprawl Checks (Rule 6b Bounded Boy Scout Rule)
        if analysis.get("sprawl_alerts"):
            for alert in analysis["sprawl_alerts"]:
                findings.append(f"🚨 [SPRAWL_ALERT] {alert}")

        # 5. AST Safety Checks (Error Handling Preservation)
        if analysis.get("safety_alerts"):
            for alert in analysis["safety_alerts"]:
                findings.append(f"🛡️ [SAFETY_ALERT] {alert}")

        # 6. Structural Elegance Notes
        if analysis.get("elegance_notes"):
            for note in analysis["elegance_notes"][:3]:
                findings.append(f"✨ [ELEGANCE] {note}")

        # 7. Optional Ollama Senior Review
        ollama_feedback = None
        if use_ollama or is_ollama_enabled(cwd):
            ollama_feedback = self._query_ollama(diff_text)

        report_lines = [
            "🛡️ [TokenBouncer Review: Lazy Senior Diff Audit]",
            "─" * 56
        ]
        report_lines.extend(findings)

        if ollama_feedback:
            report_lines.append("\n🧠 [Ollama Senior Insights]:")
            report_lines.append(ollama_feedback)

        report_lines.append("─" * 56)
        has_critical = bool(analysis.get("sprawl_alerts") or analysis.get("safety_alerts"))
        if has_critical:
            verdict = "Rejected (Scope Sprawl or Safety Violation detected)."
        elif analysis["dep_alerts"] or analysis["stdlib_alerts"]:
            verdict = "Approved with recommendations."
        else:
            verdict = "Approved (Clean Bounded Diff)."
        report_lines.append(f"⚖️ Verdict: {verdict}")

        report_str = "\n".join(report_lines)

        # Record savings in Global Token Meter (estimating output review tokens prevented)
        estimated_output_saved = max(0, len(diff_text) - len(report_str))
        GLOBAL_METER.record(
            chars_in=len(diff_text),
            chars_out=len(report_str),
            tool="bouncer_review",
            target=f"{analysis['files_count']} files (+{added}/-{deleted})"
        )

        return report_str


# Global singleton instance
GLOBAL_DIFF_PRUNER = DiffPruner()

def review_diff(
    diff: Optional[str] = None,
    cwd: Optional[str] = None,
    staged_only: bool = False,
    use_ollama: bool = False
) -> str:
    """Wrapper function for tool invocation."""
    return GLOBAL_DIFF_PRUNER.review(
        diff=diff,
        cwd=cwd,
        staged_only=staged_only,
        use_ollama=use_ollama
    )
