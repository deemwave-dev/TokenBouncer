"""
TokenBouncer — Multi-Scale Tree-Sitter Scout (local_scout.py)
==============================================================
Unified code inspection tool powered by tree-sitter-language-pack (CPU ONNX/C-free):
1. Level 0 (scale="map"): 30-token intent, exports, and local dependency breadcrumbs.
2. Level 1 (scale="structural"): Typed class/function skeletons tagged with [Lstart-end].
3. Level 2 (symbol="Class.method"): Decorator-aware surgical symbol body with real line numbers.
4. Deterministic Directory/Glob Listing: Walks directories/globs with noise pruning and query filtering.
"""

import os
import ast
import re
import glob
import hashlib
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple

from tokenbouncer.config import (
    _has_parent_traversal,
    _is_sensitive_path,
    get_logger,
    resolve_workspace_root,
    validate_workspace_path,
)
from tokenbouncer.meter import GLOBAL_METER, is_tokenbouncer_disabled
from tokenbouncer.state_db import GLOBAL_STATE_DB, StateDB

logger = get_logger(__name__)


def _get_state_db(cwd: Optional[str] = None) -> StateDB:
    """Return a workspace-scoped StateDB while honoring explicit test-patched GLOBAL_STATE_DB."""
    if not isinstance(GLOBAL_STATE_DB, StateDB) or GLOBAL_STATE_DB._explicit_db_path is not None:
        return GLOBAL_STATE_DB
    if cwd:
        return StateDB(cwd=cwd)
    return GLOBAL_STATE_DB

OLLAMA_GENERATE_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen2.5-coder:3b"
MAX_SCOUT_OUTPUT_BYTES = 24 * 1024  # 24,576 UTF-8 bytes


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate text to at most max_bytes valid UTF-8 bytes without splitting multibyte sequences."""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")

# Language mapping for tree-sitter-language-pack
LANGUAGE_MAP = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cc": "cpp",
    ".cs": "csharp"
}

LANGUAGE_FALLBACKS = {
    "typescript": "tsx",
    "cpp": "c",
}

class TreeSitterExtractor:
    """Extracts Multi-Scale AST representations using tree-sitter-language-pack."""

    def __init__(self):
        self._parsers = {}
        self.last_used_fallback = False

    def get_parser(self, lang_name: str):
        """Creates a clean Parser instance to ensure thread-safety and avoid C-buffer reallocations."""
        try:
            import tree_sitter_language_pack as tslp
            return tslp.get_parser(lang_name)
        except Exception as exc:
            logger.warning("Failed to load tree-sitter parser for %s: %s", lang_name, exc)
            return None

    def _process_with_tslp(self, content: str, lang_name: str):
        """Extracts structure using tree_sitter_language_pack.process() inside Rust (avoids C-ABI Node crashes)."""
        import tree_sitter_language_pack as tslp
        candidates = [lang_name]
        fallback = LANGUAGE_FALLBACKS.get(lang_name)
        if fallback and fallback not in candidates:
            candidates.append(fallback)
        for lang in candidates:
            try:
                cfg = tslp.ProcessConfig(language=lang, structure=True, docstrings=True)
                return tslp.process(content, cfg)
            except Exception as exc:
                logger.warning("tree_sitter_language_pack.process failed for %s: %s", lang, exc)
                continue
        return None

    @staticmethod
    def _extract_leading_comment(content: str, ext: str) -> str:
        """Extracts leading module comment block without touching C-extension Node pointers."""
        comments = []
        in_block = False
        for raw_line in content.splitlines()[:20]:
            s = raw_line.strip()
            if not s:
                if comments and not in_block:
                    break
                continue
            if in_block:
                cleaned = s.rstrip("*/ ").lstrip("* ")
                if cleaned:
                    comments.append(cleaned)
                if "*/" in s:
                    break
                continue
            if s.startswith("//"):
                comments.append(s.lstrip("/ "))
            elif s.startswith("/*"):
                in_block = "*/" not in s
                cleaned = s.strip("/* \t")
                if cleaned:
                    comments.append(cleaned)
                if not in_block:
                    break
            else:
                break
            if len(comments) >= 3:
                break
        return "\n".join(comments[:3])

    def _collect_symbols_from_process(
        self,
        items,
        lines: List[str],
        parent_name: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Flattens tree_sitter_language_pack StructureItem hierarchy into symbol dicts."""
        symbols: List[Dict[str, Any]] = []
        total_lines = len(lines)
        for item in items or []:
            name = getattr(item, "name", None)
            span = getattr(item, "span", None)
            if not name or span is None:
                continue
            start_l = max(1, min(total_lines, int(span.start_line) + 1))
            end_l = max(start_l, min(total_lines, int(span.end_line) + 1))
            # Include contiguous leading decorator lines (e.g. @Injectable(), @Override)
            while start_l > 1 and lines[start_l - 2].lstrip().startswith("@"):
                start_l -= 1

            full_name = f"{parent_name}.{name}" if parent_name else name
            sig = (getattr(item, "signature", None) or "").strip()
            if not sig:
                sig = lines[start_l - 1].split("{")[0].strip() or name
            doc = (getattr(item, "doc_comment", None) or "").strip("/* \n\t")

            symbols.append({
                "name": name,
                "full_name": full_name,
                "signature": sig,
                "start_line": start_l,
                "end_line": end_l,
                "doc": doc,
                "is_top": (parent_name is None)
            })
            children = getattr(item, "children", None)
            if children:
                symbols.extend(self._collect_symbols_from_process(children, lines, parent_name=full_name))
        return symbols

    def extract(
        self,
        file_path: str,
        content: str,
        scale: str = "structural",
        symbol: Optional[str] = None
    ) -> Tuple[str, str]:
        """
        Returns: (formatted_output: str, exports_summary: str)
        """
        self.last_used_fallback = False
        ext = os.path.splitext(file_path)[1].lower()
        if ext == ".py":
            return self._extract_python_native_ast(file_path, content, scale, symbol)
        if ext in {".jsx", ".tsx"}:
            return self._extract_jsx_tsx_structural(file_path, content, scale, symbol)

        lang_name = LANGUAGE_MAP.get(ext)
        lines = content.splitlines(keepends=True)
        total_lines = len(lines)

        try:
            proc_res = self._process_with_tslp(content, lang_name) if lang_name else None
            if proc_res is None:
                return self._fallback_extract(file_path, content, scale, symbol)
            symbols_info = self._collect_symbols_from_process(getattr(proc_res, "structure", None), lines)
        except Exception as exc:
            logger.warning("Tree-sitter extraction failed for %s, falling back: %s", file_path, exc)
            return self._fallback_extract(file_path, content, scale, symbol)

        # 1. Local dependency breadcrumb
        local_deps = self._find_local_deps(None, content, ext)

        # Exported symbols summary for DB
        exported_names = [s["name"] for s in symbols_info if s["is_top"]]
        exports_summary = ", ".join(exported_names[:8]) if exported_names else "None"
        if len(exported_names) > 8:
            exports_summary += f", +{len(exported_names)-8} more"

        # Handle Level 2: Surgical Symbol Slice
        if symbol:
            slice_text = self._extract_symbol_slice(symbols_info, symbol, lines)
            if slice_text:
                return slice_text, exports_summary
            return f"❌ [TokenBouncer Scout]: Symbol '{symbol}' not found in {os.path.basename(file_path)}", exports_summary

        # Handle Level 0: Map
        if scale == "map":
            out = []
            doc = self._extract_leading_comment(content, ext)
            if doc:
                out.append(f'"""\n{doc[:200]}\n"""')
            out.append(f"Exports: {exports_summary}")
            if local_deps:
                out.append(f"Local deps: {', '.join(local_deps[:6])}")
            out.append(f"Total lines: {total_lines}")
            return "\n".join(out), exports_summary

        # Handle Level 1: Structural Skeleton
        out = []
        doc = self._extract_leading_comment(content, ext)
        if doc:
            out.append(f'"""\n{doc[:300]}\n"""\n')

        if local_deps:
            out.append(f"### Local Dependencies: {', '.join(local_deps[:8])}\n")

        out.append("### Structural Definitions")
        for s in symbols_info:
            indent = "    " if not s["is_top"] else ""
            line_tag = f"[L{s['start_line']}-{s['end_line']}]"
            sig = s["signature"].strip()
            out.append(f"{indent}{sig} {line_tag}")
            if s.get("doc"):
                first_doc = s["doc"].splitlines()[0]
                out.append(f'{indent}    """{first_doc[:120]}"""')

        return "\n".join(out), exports_summary

    def _find_local_deps(self, root, content: str, ext: str) -> List[str]:
        """Extracts relative local import paths (./ or ../)."""
        deps = set()
        for match in re.finditer(r'[\'"](\.\.?[/\\][^\'"]+)[\'"]', content):
            dep_path = match.group(1).replace("\\", "/")
            deps.add(dep_path)
        # Python relative imports
        if ext == ".py":
            for match in re.finditer(r'from\s+(\.+[A-Za-z0-9_]*)\s+import', content):
                deps.add(match.group(1))
        return sorted(list(deps))

    def _get_module_docstring(self, root, content: str, ext: str) -> str:
        """Extracts module-level docstring or initial comment block."""
        try:
            if ext == ".py":
                for child in root.children:
                    if child.type in ["string", "expression_statement"]:
                        raw_txt = child.text.decode("utf-8", errors="replace").strip()
                        if raw_txt.startswith(('"""', "'''", '"', "'")):
                            return raw_txt.strip("\"' \n\t")
                    elif child.type not in ["comment"]:
                        break
            elif ext in [".ts", ".js", ".tsx", ".jsx", ".rs", ".go", ".c", ".cpp"]:
                comments = []
                for child in root.children:
                    if child.type in ["comment", "line_comment", "block_comment"]:
                        comments.append(child.text.decode("utf-8", errors="replace").strip("/* \n\t"))
                    else:
                        break
                if comments:
                    return "\n".join(comments[:3])
        except Exception as exc:
            logger.warning("Failed to extract module docstring: %s", exc)
        return ""

    def _collect_symbols(self, root, content: str, ext: str) -> List[Dict[str, Any]]:
        """Collects AST symbols across classes, methods, functions, and interfaces."""
        symbols = []

        def traverse(node, parent_class=None):
            node_type = node.type

            # Python
            if ext == ".py":
                if node_type == "class_definition":
                    name_node = node.child_by_field_name("name")
                    if not name_node:
                        return
                    name = name_node.text.decode("utf-8", errors="replace")
                    # print("Class name:", name)
                    start_l = node.start_point.row + 1
                    end_l = node.end_point.row + 1
                    
                    superclasses = node.child_by_field_name("superclasses")
                    bases_str = f"{superclasses.text.decode('utf-8', errors='replace')}" if superclasses else ""
                    sig = f"class {name}{bases_str}:"
                    
                    doc = self._get_node_docstring(node, content)
                    symbols.append({
                        "name": name,
                        "full_name": name,
                        "signature": sig,
                        "start_line": start_l,
                        "end_line": end_l,
                        "doc": doc,
                        "is_top": True
                    })
                    
                    body = node.child_by_field_name("body")
                    if body:
                        for child in body.children:
                            traverse(child, parent_class=name)
                    return

                elif node_type in ["function_definition", "decorated_definition"]:
                    actual_fn = node
                    decorator_start = node.start_point.row + 1
                    is_class = False

                    if node_type == "decorated_definition":
                        def_node = node.child_by_field_name("definition")
                        if def_node is None:
                            return
                        actual_fn = def_node
                        if actual_fn.type == "class_definition":
                            is_class = True

                    name_node = actual_fn.child_by_field_name("name")
                    # print(f"DEBUG def name_node: {name_node}")
                    if not name_node:
                        return
                    name = name_node.text.decode("utf-8", errors="replace")

                    if is_class:
                        start_l = decorator_start
                        end_l = actual_fn.end_point.row + 1
                        superclasses = actual_fn.child_by_field_name("superclasses")
                        bases_str = f"({superclasses.text.decode('utf-8', errors='replace')})" if superclasses else ""
                        sig = f"class {name}{bases_str}:"
                        doc = self._get_node_docstring(actual_fn, content)
                        symbols.append({
                            "name": name,
                            "full_name": name,
                            "signature": sig,
                            "start_line": start_l,
                            "end_line": end_l,
                            "doc": doc,
                            "is_top": True
                        })
                        body = actual_fn.child_by_field_name("body")
                        if body:
                            for child in body.children:
                                traverse(child, parent_class=name)
                        return

                    params = actual_fn.child_by_field_name("parameters")
                    params_str = params.text.decode("utf-8", errors="replace") if params else "()"
                    ret_node = actual_fn.child_by_field_name("return_type")
                    ret_str = f" -> {ret_node.text.decode('utf-8', errors='replace')}" if ret_node else ""
                    
                    full_name = f"{parent_class}.{name}" if parent_class else name
                    sig = f"def {name}{params_str}{ret_str}:"
                    doc = self._get_node_docstring(actual_fn, content)
                    
                    symbols.append({
                        "name": name,
                        "full_name": full_name,
                        "signature": sig,
                        "start_line": decorator_start,
                        "end_line": actual_fn.end_point.row + 1,
                        "doc": doc,
                        "is_top": (parent_class is None)
                    })
                    return

            # TypeScript / JavaScript
            elif ext in [".ts", ".tsx", ".js", ".jsx"]:
                if node_type in ["class_declaration", "interface_declaration"]:
                    name_node = node.child_by_field_name("name")
                    name = name_node.text.decode("utf-8", errors="replace") if name_node else "Unknown"
                    kind = "interface" if "interface" in node_type else "class"
                    sig = f"{kind} {name}"
                    symbols.append({
                        "name": name,
                        "full_name": name,
                        "signature": sig,
                        "start_line": node.start_point.row + 1,
                        "end_line": node.end_point.row + 1,
                        "is_top": True
                    })
                    body = node.child_by_field_name("body")
                    if body:
                        for child in body.children:
                            traverse(child, parent_class=name)
                    return

                elif node_type in ["method_definition", "function_declaration"]:
                    name_node = node.child_by_field_name("name")
                    name = name_node.text.decode("utf-8", errors="replace") if name_node else "Unknown"
                    params = node.child_by_field_name("parameters")
                    params_str = params.text.decode("utf-8", errors="replace") if params else "()"
                    ret = node.child_by_field_name("return_type")
                    ret_str = f": {ret.text.decode('utf-8', errors='replace')}" if ret else ""
                    
                    full_name = f"{parent_class}.{name}" if parent_class else name
                    sig = f"{name}{params_str}{ret_str}"
                    symbols.append({
                        "name": name,
                        "full_name": full_name,
                        "signature": sig,
                        "start_line": node.start_point.row + 1,
                        "end_line": node.end_point.row + 1,
                        "is_top": (parent_class is None)
                    })
                    return

            # Rust / Go / C / C++
            else:
                if node_type in ["function_item", "function_declaration", "method_declaration", "function_definition"]:
                    name_node = node.child_by_field_name("name")
                    if name_node:
                        name = content[name_node.start_byte:name_node.end_byte]
                        sig = content[node.start_byte:name_node.end_byte + 30].split("{")[0].strip()
                        symbols.append({
                            "name": name,
                            "full_name": name,
                            "signature": sig,
                            "start_line": node.start_point.row + 1,
                            "end_line": node.end_point.row + 1,
                            "is_top": True
                        })
                        return

            for child in node.children:
                traverse(child, parent_class=parent_class)

        traverse(root)
        return symbols

    @staticmethod
    def _get_node_docstring(node, content: str) -> str:
        # test comment: verified surgical slice insertion
        try:
            body = node.child_by_field_name("body")
            if body:
                for child in body.children:
                    if child.type in ["string", "expression_statement"]:
                        raw_txt = child.text.decode("utf-8", errors="replace").strip()
                        if raw_txt.startswith(('"""', "'''", '"', "'")):
                            return raw_txt.strip("\"' \n\t")
                    elif child.type not in ["comment"]:
                        break
        except Exception as exc:
            logger.warning("Failed to extract node docstring: %s", exc)
        return ""

    def _extract_python_native_ast(
        self,
        file_path: str,
        content: str,
        scale: str,
        symbol: Optional[str]
    ) -> Tuple[str, str]:
        self.last_used_fallback = False
        lines = content.splitlines(keepends=True)
        total_lines = len(lines)

        try:
            tree = ast.parse(content)
        except Exception as exc:
            logger.warning("Python AST parse failed for %s, falling back: %s", file_path, exc)
            return self._fallback_extract(file_path, content, scale, symbol)

        # 1. Local deps
        local_deps = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level and node.level > 0:
                mod = ("." * node.level) + (node.module or "")
                local_deps.append(mod)
        local_deps = sorted(list(set(local_deps)))

        # 2. Extract symbols
        symbols_info = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                bases = f"({', '.join(ast.unparse(b) for b in node.bases)})" if node.bases else ""
                sig = f"class {node.name}{bases}:"
                start_l = node.decorator_list[0].lineno if node.decorator_list else node.lineno
                end_l = getattr(node, "end_lineno", node.lineno)
                doc = ast.get_docstring(node)
                symbols_info.append({
                    "name": node.name,
                    "full_name": node.name,
                    "signature": sig,
                    "start_line": start_l,
                    "end_line": end_l,
                    "doc": doc,
                    "is_top": True
                })
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        args = ast.unparse(item.args)
                        ret = f" -> {ast.unparse(item.returns)}" if item.returns else ""
                        prefix = "async def " if isinstance(item, ast.AsyncFunctionDef) else "def "
                        fn_sig = f"{prefix}{item.name}({args}){ret}:"
                        fn_start = item.decorator_list[0].lineno if item.decorator_list else item.lineno
                        fn_end = getattr(item, "end_lineno", item.lineno)
                        fn_doc = ast.get_docstring(item)
                        symbols_info.append({
                            "name": item.name,
                            "full_name": f"{node.name}.{item.name}",
                            "signature": fn_sig,
                            "start_line": fn_start,
                            "end_line": fn_end,
                            "doc": fn_doc,
                            "is_top": False
                        })
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = ast.unparse(node.args)
                ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
                prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
                fn_sig = f"{prefix}{node.name}({args}){ret}:"
                fn_start = node.decorator_list[0].lineno if node.decorator_list else node.lineno
                fn_end = getattr(node, "end_lineno", node.lineno)
                fn_doc = ast.get_docstring(node)
                symbols_info.append({
                    "name": node.name,
                    "full_name": node.name,
                    "signature": fn_sig,
                    "start_line": fn_start,
                    "end_line": fn_end,
                    "doc": fn_doc,
                    "is_top": True
                })

        exported_names = [s["name"] for s in symbols_info if s["is_top"]]
        exports_summary = ", ".join(exported_names[:8]) if exported_names else "None"
        if len(exported_names) > 8:
            exports_summary += f", +{len(exported_names)-8} more"

        if symbol:
            slice_text = self._extract_symbol_slice(symbols_info, symbol, lines)
            if slice_text:
                return slice_text, exports_summary
            return f"❌ [TokenBouncer Scout]: Symbol '{symbol}' not found in {os.path.basename(file_path)}", exports_summary

        if scale == "map":
            out = []
            doc = ast.get_docstring(tree)
            if doc:
                out.append(f'"""\n{doc[:200]}\n"""')
            out.append(f"Exports: {exports_summary}")
            if local_deps:
                out.append(f"Local deps: {', '.join(local_deps[:6])}")
            out.append(f"Total lines: {total_lines}")
            return "\n".join(out), exports_summary

        out = []
        doc = ast.get_docstring(tree)
        if doc:
            out.append(f'"""\n{doc[:300]}\n"""\n')

        if local_deps:
            out.append(f"### Local Dependencies: {', '.join(local_deps[:8])}\n")

        out.append("### Structural Definitions")
        for s in symbols_info:
            indent = "    " if not s["is_top"] else ""
            line_tag = f"[L{s['start_line']}-{s['end_line']}]"
            sig = s["signature"].strip()
            out.append(f"{indent}{sig} {line_tag}")
            if s.get("doc"):
                first_doc = s["doc"].splitlines()[0]
                out.append(f'{indent}    """{first_doc[:120]}"""')

        return "\n".join(out), exports_summary

    def _extract_symbol_slice(
        self,
        symbols_info: List[Dict[str, Any]],
        target_symbol: str,
        lines: List[str]
    ) -> Optional[str]:
        """Extracts decorator-aware implementation slice with real line numbers."""
        clean_target = target_symbol.strip()
        matched = None

        for s in symbols_info:
            if s["full_name"] == clean_target or s["name"] == clean_target:
                matched = s
                break

        if not matched:
            return None

        start_line = matched["start_line"]  # 1-indexed, already includes decorators
        end_line = matched["end_line"]

        # Extract lines
        slice_lines = []
        for l_num in range(start_line, min(len(lines) + 1, end_line + 1)):
            raw_l = lines[l_num - 1]
            slice_lines.append(f"{l_num}: {raw_l.rstrip()}")

        return (
            f"🔍 [TokenBouncer Level 2: {matched['full_name']} | L{start_line}-L{end_line}]\n"
            f"---------------------------------------------------\n"
            + "\n".join(slice_lines) + "\n"
            "---------------------------------------------------"
        )

    @staticmethod
    def _find_brace_span(lines: List[str], decl_idx: int) -> int:
        """Computes 1-indexed end line for a brace-delimited block starting at 0-based decl_idx."""
        total = len(lines)
        depth = 0
        seen_open = False
        scan_limit = min(total, decl_idx + 4)
        for i in range(decl_idx, total):
            line = lines[i]
            # Strip trailing line comment for simple brace counting
            cleaned = re.sub(r'//.*$', '', line)
            cleaned = re.sub(r'(["\'])(?:\\.|(?!\1).)*\1', '', cleaned)
            opens = cleaned.count("{")
            closes = cleaned.count("}")
            if not seen_open:
                if opens > 0:
                    seen_open = True
                    depth += opens - closes
                    if depth <= 0:
                        return i + 1
                elif i >= scan_limit:
                    return decl_idx + 1
            else:
                depth += opens - closes
                if depth <= 0:
                    return i + 1
        return total

    @staticmethod
    def _find_indent_span(lines: List[str], decl_idx: int) -> int:
        """Computes 1-indexed end line for an indentation-delimited block."""
        total = len(lines)
        base_line = lines[decl_idx]
        base_indent = len(base_line) - len(base_line.lstrip(" \t"))
        last_non_empty = decl_idx + 1
        for i in range(decl_idx + 1, total):
            raw = lines[i]
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(raw) - len(raw.lstrip(" \t"))
            if indent <= base_indent:
                return last_non_empty
            last_non_empty = i + 1
        return last_non_empty

    @staticmethod
    def _strip_js_line_noise(line: str, in_block_comment: bool = False) -> Tuple[str, bool]:
        """Replaces JS/TS comments and string literals with spaces while preserving column offsets."""
        n = len(line)
        out: List[str] = []
        i = 0
        while i < n:
            if in_block_comment:
                end_pos = line.find("*/", i)
                if end_pos == -1:
                    out.append(" " * (n - i))
                    return "".join(out), True
                out.append(" " * (end_pos + 2 - i))
                i = end_pos + 2
                in_block_comment = False
                continue

            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""

            if ch == "/" and nxt == "/":
                out.append(" " * (n - i))
                break
            if ch == "/" and nxt == "*":
                end_pos = line.find("*/", i + 2)
                if end_pos == -1:
                    out.append(" " * (n - i))
                    return "".join(out), True
                out.append(" " * (end_pos + 2 - i))
                i = end_pos + 2
                continue
            if ch == '"':
                j = i + 1
                while j < n:
                    if line[j] == "\\":
                        j += 2
                        continue
                    if line[j] == '"':
                        break
                    j += 1
                if j < n:
                    out.append(" " * (j + 1 - i))
                    i = j + 1
                    continue
                out.append(ch)
                i += 1
                continue
            if ch == "'":
                prev_ch = line[i - 1] if i > 0 else ""
                if not prev_ch.isalnum():
                    j = i + 1
                    while j < n:
                        if line[j] == "\\":
                            j += 2
                            continue
                        if line[j] == "'":
                            break
                        j += 1
                    if j < n:
                        out.append(" " * (j + 1 - i))
                        i = j + 1
                        continue
                out.append(ch)
                i += 1
                continue
            if ch == "`":
                j = i + 1
                has_interp = False
                while j < n:
                    if line[j] == "\\":
                        j += 2
                        continue
                    if line[j] == "$" and j + 1 < n and line[j + 1] == "{":
                        has_interp = True
                        break
                    if line[j] == "`":
                        break
                    j += 1
                if not has_interp and j < n:
                    out.append(" " * (j + 1 - i))
                    i = j + 1
                    continue
                out.append(ch)
                i += 1
                continue

            out.append(ch)
            i += 1
        return "".join(out), in_block_comment

    @classmethod
    def _find_delim_span(
        cls,
        lines: List[str],
        start_idx: int,
        open_ch: str,
        close_ch: str,
        open_col: int = 0,
    ) -> int:
        """Computes 1-indexed end line for a balanced delimiter pair starting at (start_idx, open_col)."""
        total = len(lines)
        depth = 0
        seen_open = False
        in_block = False
        scan_limit = min(total, start_idx + 4)
        for i in range(start_idx, total):
            cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
            segment = cleaned[open_col:] if i == start_idx else cleaned
            for ch in segment:
                if ch == open_ch:
                    seen_open = True
                    depth += 1
                elif ch == close_ch and seen_open:
                    depth -= 1
                    if depth <= 0:
                        return i + 1
            if not seen_open and i >= scan_limit:
                return start_idx + 1
        return total

    @classmethod
    def _find_paren_span(cls, lines: List[str], start_idx: int, open_col: int = 0) -> int:
        """Computes 1-indexed end line for a (...)-delimited block starting at (start_idx, open_col)."""
        return cls._find_delim_span(lines, start_idx, "(", ")", open_col=open_col)

    @classmethod
    def _find_jsx_tag_span(
        cls,
        lines: List[str],
        start_idx: int,
        start_col: int,
        tag_name: str,
    ) -> Tuple[int, bool]:
        """Computes (1-indexed end_line, is_self_closing) for a JSX element starting at (start_idx, start_col)."""
        total = len(lines)
        brace_depth = 0
        in_block = False
        open_end_i: Optional[int] = None
        open_end_col: int = 0

        # Phase 1: locate end of opening tag ('/>' or '>') at brace_depth == 0
        for i in range(start_idx, total):
            cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
            col = start_col + 1 + len(tag_name) if i == start_idx else 0
            n = len(cleaned)
            while col < n:
                ch = cleaned[col]
                if ch == "{":
                    brace_depth += 1
                elif ch == "}":
                    brace_depth = max(0, brace_depth - 1)
                elif brace_depth == 0:
                    if ch == "/" and col + 1 < n and cleaned[col + 1] == ">":
                        return i + 1, True
                    if ch == ">":
                        open_end_i = i
                        open_end_col = col
                        break
                col += 1
            if open_end_i is not None:
                break

        if open_end_i is None:
            return start_idx + 1, False

        # Phase 2: locate matching closing </TagName>
        re_tag_event = re.compile(
            rf'</{re.escape(tag_name)}\s*>|<{re.escape(tag_name)}(?=[\s/>]|$)'
        )
        tag_depth = 1
        in_block = False
        for i in range(open_end_i, total):
            cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
            pos = open_end_col + 1 if i == open_end_i else 0
            for m in re_tag_event.finditer(cleaned, pos):
                token = m.group(0)
                if token.startswith("</"):
                    tag_depth -= 1
                    if tag_depth <= 0:
                        return i + 1, False
                else:
                    # Check whether nested opening tag is self-closing
                    _, nested_self = cls._find_jsx_tag_span(lines, i, m.start(), tag_name)
                    if not nested_self:
                        tag_depth += 1
        return start_idx + 1, False

    @classmethod
    def _find_assignment_eq(cls, lines: List[str], decl_idx: int) -> Optional[Tuple[int, int]]:
        """Finds top-level assignment '=' (not ==, !=, <=, >=, =>) for a const/let/var declaration."""
        total = len(lines)
        p_depth = 0
        b_depth = 0
        a_depth = 0
        sq_depth = 0
        in_block = False
        for i in range(decl_idx, min(total, decl_idx + 6)):
            cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
            n = len(cleaned)
            for col, ch in enumerate(cleaned):
                if ch == "(":
                    p_depth += 1
                elif ch == ")":
                    p_depth = max(0, p_depth - 1)
                elif ch == "{":
                    b_depth += 1
                elif ch == "}":
                    b_depth = max(0, b_depth - 1)
                elif ch == "[":
                    sq_depth += 1
                elif ch == "]":
                    sq_depth = max(0, sq_depth - 1)
                elif ch == "<":
                    a_depth += 1
                elif ch == ">":
                    if col > 0 and cleaned[col - 1] == "=":
                        continue
                    a_depth = max(0, a_depth - 1)
                elif ch == "=" and p_depth == 0 and b_depth == 0 and a_depth == 0 and sq_depth == 0:
                    prev_ch = cleaned[col - 1] if col > 0 else ""
                    nxt_ch = cleaned[col + 1] if col + 1 < n else ""
                    if prev_ch not in ("=", "!", "<", ">") and nxt_ch not in ("=", ">"):
                        return i, col
        return None

    @classmethod
    def _classify_const_rhs(cls, lines: List[str], decl_idx: int) -> Optional[str]:
        """Returns 'hoc' or 'arrow' if const/let/var declaration at decl_idx defines a React HOC/context or arrow fn."""
        eq_pos = cls._find_assignment_eq(lines, decl_idx)
        if eq_pos is None:
            return None
        eq_i, eq_col = eq_pos
        total = len(lines)

        # Collect a short lookahead window after '='
        in_block = False
        tail_parts: List[str] = []
        for i in range(eq_i, min(total, eq_i + 3)):
            cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
            tail_parts.append(cleaned[eq_col + 1:] if i == eq_i else cleaned)
        rhs_head = " ".join(tail_parts).lstrip()

        if re.match(r'^(?:React\.)?(?:memo|forwardRef|createContext|lazy)\s*(?:<[^>]*>)?\s*\(', rhs_head):
            return "hoc"

        # Check for single-param arrow: (async )?ident =>
        if re.match(r'^(?:async\s+)?[A-Za-z_$][A-Za-z0-9_$]*\s*=>', rhs_head):
            return "arrow"

        # Check for parenthesized arrow (supports multi-line destructured props and TS return type)
        if re.match(r'^(?:async\s+)?(?:<[^>]*>\s*)?\(', rhs_head):
            p_depth = 0
            seen_open = False
            in_block = False
            close_pos: Optional[Tuple[int, int]] = None
            for i in range(eq_i, min(total, eq_i + 15)):
                cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
                start_c = eq_col + 1 if i == eq_i else 0
                for col in range(start_c, len(cleaned)):
                    ch = cleaned[col]
                    if ch == "(":
                        seen_open = True
                        p_depth += 1
                    elif ch == ")" and seen_open:
                        p_depth -= 1
                        if p_depth == 0:
                            close_pos = (i, col)
                            break
                if close_pos is not None:
                    break
            if close_pos is not None:
                ci, cc = close_pos
                after_parts: List[str] = []
                in_block = False
                for i in range(ci, min(total, ci + 4)):
                    cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
                    after_parts.append(cleaned[cc + 1:] if i == ci else cleaned)
                after_txt = " ".join(after_parts).lstrip()
                if re.match(r'^(?::\s*[^=;{]+?)?=>', after_txt):
                    return "arrow"
        return None

    @classmethod
    def _find_js_block_span(cls, lines: List[str], decl_idx: int) -> int:
        """
        Computes 1-indexed end line for a JS/TS/JSX/TSX declaration starting at 0-based decl_idx.
        Handles brace blocks { ... }, paren-delimited JSX arrow returns => ( ... ),
        multi-line destructured parameter lists, and React HOC wrappers (memo/forwardRef/createContext).
        """
        total = len(lines)
        head_clean, _ = cls._strip_js_line_noise(lines[decl_idx])
        head_stripped = head_clean.strip()

        # class / interface / enum -> brace-delimited body
        if re.match(r'^(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:abstract\s+)?(class|interface|enum)\b', head_stripped):
            return cls._find_delim_span(lines, decl_idx, "{", "}")

        # type Alias = ...
        if re.match(r'^(?:export\s+)?(?:declare\s+)?type\b', head_stripped):
            eq_pos = cls._find_assignment_eq(lines, decl_idx)
            if eq_pos is not None:
                eq_i, eq_col = eq_pos
                in_block = False
                for i in range(eq_i, min(total, eq_i + 3)):
                    cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
                    seg = cleaned[eq_col + 1:] if i == eq_i else cleaned
                    for col_off, ch in enumerate(seg):
                        if ch.isspace():
                            continue
                        abs_col = (eq_col + 1 + col_off) if i == eq_i else col_off
                        if ch == "{":
                            return cls._find_delim_span(lines, i, "{", "}", open_col=abs_col)
                        if ch == "(":
                            return cls._find_paren_span(lines, i, open_col=abs_col)
                        # Single or multi-line union/primitive type ending at ';'
                        for j in range(i, min(total, i + 15)):
                            c_j, _ = cls._strip_js_line_noise(lines[j])
                            if ";" in c_j:
                                return j + 1
                        return i + 1
            return decl_idx + 1

        # function Name(...) { ... } (skip destructured props inside parameter parens first)
        if re.match(r'^(?:export\s+(?:default\s+)?)?(?:async\s+)?function\b', head_stripped):
            p_depth = 0
            seen_paren = False
            param_end: Optional[Tuple[int, int]] = None
            in_block = False
            for i in range(decl_idx, min(total, decl_idx + 15)):
                cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
                for col, ch in enumerate(cleaned):
                    if ch == "(":
                        seen_paren = True
                        p_depth += 1
                    elif ch == ")" and seen_paren:
                        p_depth -= 1
                        if p_depth == 0:
                            param_end = (i, col)
                            break
                if param_end is not None:
                    break
            if param_end is not None:
                pi, pc = param_end
                in_block = False
                for i in range(pi, min(total, pi + 6)):
                    cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
                    start_c = pc + 1 if i == pi else 0
                    brace_c = cleaned.find("{", start_c)
                    if brace_c != -1:
                        return cls._find_delim_span(lines, i, "{", "}", open_col=brace_c)
            return cls._find_delim_span(lines, decl_idx, "{", "}")

        # const/let/var Arrow or HOC declaration
        eq_pos = cls._find_assignment_eq(lines, decl_idx)
        if eq_pos is not None:
            eq_i, eq_col = eq_pos
            rhs_kind = cls._classify_const_rhs(lines, decl_idx)
            if rhs_kind == "hoc":
                in_block = False
                for i in range(eq_i, min(total, eq_i + 4)):
                    cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
                    start_c = eq_col + 1 if i == eq_i else 0
                    paren_c = cleaned.find("(", start_c)
                    if paren_c != -1:
                        return cls._find_paren_span(lines, i, open_col=paren_c)

            # Locate top-level '=>' after '='
            p_depth = 0
            b_depth = 0
            sq_depth = 0
            arrow_pos: Optional[Tuple[int, int]] = None
            in_block = False
            for i in range(eq_i, min(total, eq_i + 15)):
                cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
                start_c = eq_col + 1 if i == eq_i else 0
                n = len(cleaned)
                col = start_c
                while col < n:
                    ch = cleaned[col]
                    if ch == "(":
                        p_depth += 1
                    elif ch == ")":
                        p_depth = max(0, p_depth - 1)
                    elif ch == "{":
                        b_depth += 1
                    elif ch == "}":
                        b_depth = max(0, b_depth - 1)
                    elif ch == "[":
                        sq_depth += 1
                    elif ch == "]":
                        sq_depth = max(0, sq_depth - 1)
                    elif ch == "=" and col + 1 < n and cleaned[col + 1] == ">" and p_depth == 0 and b_depth == 0 and sq_depth == 0:
                        arrow_pos = (i, col + 1)
                        break
                    col += 1
                if arrow_pos is not None:
                    break

            if arrow_pos is not None:
                ai, ac = arrow_pos
                in_block = False
                for i in range(ai, min(total, ai + 4)):
                    cleaned, in_block = cls._strip_js_line_noise(lines[i], in_block)
                    start_c = ac + 1 if i == ai else 0
                    for col in range(start_c, len(cleaned)):
                        ch = cleaned[col]
                        if ch.isspace():
                            continue
                        if ch == "{":
                            return cls._find_delim_span(lines, i, "{", "}", open_col=col)
                        if ch == "(":
                            return cls._find_paren_span(lines, i, open_col=col)
                        if ch == "<":
                            m_tag = re.match(r'<([A-Za-z][A-Za-z0-9_.]*)', cleaned[col:])
                            if m_tag:
                                end_l, _ = cls._find_jsx_tag_span(lines, i, col, m_tag.group(1))
                                return end_l
                            if cleaned[col:col + 2] == "<>":
                                for j in range(i, total):
                                    if "</>" in lines[j]:
                                        return j + 1
                        return i + 1

        if "{" in head_clean or (decl_idx + 1 < total and "{" in lines[decl_idx + 1]):
            return cls._find_delim_span(lines, decl_idx, "{", "}")
        return decl_idx + 1

    def _extract_jsx_tsx_structural(
        self,
        file_path: str,
        content: str,
        scale: str,
        symbol: Optional[str],
    ) -> Tuple[str, str]:
        """Dedicated React/JSX/TSX structural extractor (imports, components, hooks, JSX landmarks)."""
        ext = os.path.splitext(file_path)[1].lower()
        lines = content.splitlines(keepends=True)
        total_lines = len(lines)
        doc = self._extract_leading_comment(content, ext)

        # Precompute cleaned lines (with block-comment awareness)
        cleaned_lines: List[str] = []
        in_block = False
        for raw_line in lines:
            c_line, in_block = self._strip_js_line_noise(raw_line, in_block)
            cleaned_lines.append(c_line)

        # 1. Extract imports (single-line and multi-line)
        import_line_indices = set()
        external_imports: List[str] = []
        local_imports: List[str] = []
        first_import_line: Optional[int] = None
        last_import_line: Optional[int] = None

        re_import_start = re.compile(r'^\s*import\b')
        re_import_spec = re.compile(r'(?:from\s+|import\s+)[\'"]([^\'"]+)[\'"]')
        idx = 0
        while idx < total_lines:
            c_stripped = cleaned_lines[idx].strip()
            if re_import_start.match(c_stripped) and not c_stripped.startswith("import("):
                start_i = idx
                end_i = idx
                spec: Optional[str] = None
                for j in range(idx, min(total_lines, idx + 30)):
                    import_line_indices.add(j)
                    end_i = j
                    m_spec = re_import_spec.search(lines[j])
                    if m_spec:
                        spec = m_spec.group(1)
                        break
                    if ";" in cleaned_lines[j]:
                        break
                if first_import_line is None:
                    first_import_line = start_i + 1
                last_import_line = end_i + 1
                if spec:
                    norm_spec = spec.replace("\\", "/")
                    if norm_spec.startswith("."):
                        if norm_spec not in local_imports:
                            local_imports.append(norm_spec)
                    else:
                        if norm_spec not in external_imports:
                            external_imports.append(norm_spec)
                idx = end_i + 1
                continue
            idx += 1

        # 2. Extract components, functions, classes, interfaces, types, and default export refs
        re_container = re.compile(
            r'^(\s*)(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:abstract\s+)?'
            r'(class|interface|type|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)'
        )
        re_fn = re.compile(
            r'^(\s*)(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*'
            r'([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]*>)?\s*\('
        )
        re_const_decl = re.compile(
            r'^(\s*)(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\b'
        )
        re_default_export_ref = re.compile(
            r'^\s*export\s+default\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*;?\s*$'
        )
        re_class_method = re.compile(
            r'^(\s+)(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set)\s+)*'
            r'([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]*>)?\s*\([^;]*\)\s*(?::\s*[^\{;]+)?\s*\{'
        )
        control_keywords = {
            "if", "else", "for", "while", "switch", "catch", "finally",
            "try", "return", "throw", "new", "await", "super", "import", "export",
        }

        raw_defs: List[Dict[str, Any]] = []
        default_export_name: Optional[str] = None
        for i in range(total_lines):
            if i in import_line_indices:
                continue
            c_line = cleaned_lines[i]
            c_stripped = c_line.strip()
            if not c_stripped:
                continue

            raw_line = lines[i]
            indent = len(raw_line) - len(raw_line.lstrip(" \t"))
            name: Optional[str] = None
            is_container = False
            is_export_ref = False

            m_def_ref = re_default_export_ref.match(c_line)
            if m_def_ref and m_def_ref.group(1) not in ("function", "class", "async"):
                default_export_name = m_def_ref.group(1)
                name = default_export_name
                is_export_ref = True
            else:
                m = re_container.match(c_line)
                if m:
                    kind = m.group(2)
                    if kind == "type" and indent > 0:
                        continue
                    name = m.group(3)
                    is_container = kind in ("class", "interface", "enum")
                else:
                    m = re_fn.match(c_line)
                    if m:
                        name = m.group(2)
                        is_container = (indent == 0)
                    else:
                        m = re_const_decl.match(c_line)
                        if m:
                            rhs_kind = self._classify_const_rhs(lines, i)
                            if rhs_kind in ("hoc", "arrow"):
                                name = m.group(2)
                                is_container = (indent == 0)
                        elif indent > 0:
                            m = re_class_method.match(c_line)
                            if m and m.group(2) not in control_keywords:
                                name = m.group(2)

            if not name:
                continue

            start_l = i + 1
            if is_export_ref:
                end_l = start_l
                sig = raw_line.strip().rstrip(";")
            else:
                end_l = self._find_js_block_span(lines, i)
                sig = re.sub(r'\s+', ' ', raw_line.strip())
                if sig.endswith("{"):
                    sig = sig[:-1].rstrip()
                if len(sig) > 100:
                    sig = sig[:97] + "..."

            raw_defs.append({
                "name": name,
                "signature": sig,
                "start_line": start_l,
                "end_line": max(start_l, end_l),
                "decl_line": start_l,
                "indent": indent,
                "is_container": is_container,
                "is_export_ref": is_export_ref,
            })

        # Assign parent hierarchy (class methods & nested component helpers)
        symbols_info: List[Dict[str, Any]] = []
        container_stack: List[Tuple[str, int, int]] = []  # (name, end_line, indent)
        for item in raw_defs:
            cur_line = item["decl_line"]
            cur_indent = item["indent"]
            while container_stack and (cur_line > container_stack[-1][1] or cur_indent <= container_stack[-1][2]):
                container_stack.pop()

            parent_name = container_stack[-1][0] if (container_stack and not item["is_export_ref"]) else None
            is_top = parent_name is None
            full_name = f"{parent_name}.{item['name']}" if parent_name else item["name"]

            symbols_info.append({
                "name": item["name"],
                "full_name": full_name,
                "signature": item["signature"],
                "start_line": item["start_line"],
                "end_line": item["end_line"],
                "doc": "",
                "is_top": is_top,
                "is_export_ref": item["is_export_ref"],
            })

            if item["is_container"] and item["end_line"] > cur_line:
                container_stack.append((item["name"], item["end_line"], cur_indent))

        # Build exports_summary (deduplicated top-level names)
        exported_names: List[str] = []
        for s in symbols_info:
            if s["is_top"] and s["name"] not in exported_names:
                exported_names.append(s["name"])
        exports_summary = ", ".join(exported_names[:8]) if exported_names else "None"
        if len(exported_names) > 8:
            exports_summary += f", +{len(exported_names) - 8} more"

        # Level 2: Surgical Symbol Slice
        if symbol:
            # Prefer real definition over standalone `export default Name` reference
            non_ref_symbols = [s for s in symbols_info if not s.get("is_export_ref")]
            slice_text = self._extract_symbol_slice(non_ref_symbols, symbol, lines)
            if not slice_text:
                slice_text = self._extract_symbol_slice(symbols_info, symbol, lines)
            if slice_text:
                return slice_text, exports_summary
            return f"❌ [TokenBouncer Scout]: Symbol '{symbol}' not found in {os.path.basename(file_path)}", exports_summary

        # 3. Extract React Hooks
        re_hook_call = re.compile(r'\b(use[A-Z][A-Za-z0-9_]*)\s*(?:<[^>\n]*>)?\s*\(')
        re_fn_def_prefix = re.compile(r'\bfunction\s*\*?\s*$')
        re_arr_lhs = re.compile(r'(?:const|let|var)\s+\[\s*([A-Za-z_$][A-Za-z0-9_$]*)')
        re_obj_lhs = re.compile(r'(?:const|let|var)\s+\{\s*([^}]+)\}')
        re_id_lhs = re.compile(r'(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=]+)?=\s*$')

        hooks_list: List[Dict[str, Any]] = []
        hook_counts: Dict[str, int] = {}
        for i in range(total_lines):
            if i in import_line_indices:
                continue
            c_line = cleaned_lines[i]
            if not c_line.strip():
                continue
            for m in re_hook_call.finditer(c_line):
                hook_name = m.group(1)
                prefix = c_line[:m.start()]
                if re_fn_def_prefix.search(prefix):
                    continue
                paren_col = m.end() - 1
                start_l = i + 1
                end_l = self._find_paren_span(lines, i, open_col=paren_col)

                label = ""
                if "=" in prefix:
                    lhs = prefix.rsplit("=", 1)[0] + "="
                    m_arr = re_arr_lhs.search(lhs)
                    if m_arr:
                        label = m_arr.group(1)
                    else:
                        m_obj = re_obj_lhs.search(lhs)
                        if m_obj:
                            names = [tok.strip().split(":")[0].split("=")[0].strip() for tok in m_obj.group(1).split(",") if tok.strip()]
                            if names:
                                label = ", ".join(names[:2]) + ("..." if len(names) > 2 else "")
                        else:
                            m_id = re_id_lhs.search(lhs)
                            if m_id:
                                label = m_id.group(1)

                span_tag = f"[L{start_l}-{end_l}]" if end_l > start_l else f"[L{start_l}]"
                entry = f"{hook_name} ({label}) {span_tag}" if label else f"{hook_name} {span_tag}"
                hooks_list.append({
                    "hook": hook_name,
                    "label": label,
                    "start_line": start_l,
                    "end_line": end_l,
                    "display": entry,
                })
                hook_counts[hook_name] = hook_counts.get(hook_name, 0) + 1

        # 4. Extract JSX Return Ranges & PascalCase Component Landmarks
        re_return_paren = re.compile(r'\breturn\s*\(')
        re_return_jsx = re.compile(r'\breturn\s+(<([A-Za-z][A-Za-z0-9_.]*)(?=[\s/>]|$)|<>)')
        re_arrow_paren_jsx = re.compile(r'=>\s*\(\s*$')

        jsx_return_ranges: List[Tuple[int, int]] = []
        return_landmarks: List[str] = []
        for i in range(total_lines):
            if i in import_line_indices:
                continue
            c_line = cleaned_lines[i]
            if not c_line.strip():
                continue

            m_rp = re_return_paren.search(c_line)
            if m_rp:
                open_c = m_rp.end() - 1
                end_l = self._find_paren_span(lines, i, open_col=open_c)
                start_l = i + 1
                jsx_return_ranges.append((start_l, end_l))
                span_tag = f"[L{start_l}-{end_l}]" if end_l > start_l else f"[L{start_l}]"
                return_landmarks.append(f"return (...) {span_tag}")
                continue

            m_rj = re_return_jsx.search(c_line)
            if m_rj:
                start_l = i + 1
                tag_tok = m_rj.group(1)
                tag_col = m_rj.start(1)
                if tag_tok == "<>":
                    end_l = start_l
                    for j in range(i, total_lines):
                        if "</>" in cleaned_lines[j]:
                            end_l = j + 1
                            break
                    label_tag = "<>"
                else:
                    tag_name = m_rj.group(2)
                    end_l, _ = self._find_jsx_tag_span(lines, i, tag_col, tag_name)
                    label_tag = f"<{tag_name}>"
                jsx_return_ranges.append((start_l, end_l))
                span_tag = f"[L{start_l}-{end_l}]" if end_l > start_l else f"[L{start_l}]"
                return_landmarks.append(f"return {label_tag} {span_tag}")
                continue

            m_ap = re_arrow_paren_jsx.search(c_line)
            if m_ap:
                # Confirm next non-empty line starts with '<' (JSX arrow return)
                for j in range(i + 1, min(total_lines, i + 4)):
                    nxt_s = cleaned_lines[j].strip()
                    if not nxt_s:
                        continue
                    if nxt_s.startswith("<"):
                        open_c = c_line.rfind("(")
                        end_l = self._find_paren_span(lines, i, open_col=open_c)
                        jsx_return_ranges.append((i + 1, end_l))
                    break

        def _in_jsx_range(line_num: int) -> bool:
            for r_start, r_end in jsx_return_ranges:
                if r_start <= line_num <= r_end:
                    return True
            return False

        re_jsx_component = re.compile(r'<([A-Z][A-Za-z0-9_]*(?:\.[A-Z][A-Za-z0-9_]*)*)(?=[\s/>]|$)')
        re_ts_type_line = re.compile(r'^\s*(?:export\s+)?(?:declare\s+)?(?:type|interface)\b')
        jsx_elements: List[Tuple[str, str]] = []  # (tag_name, formatted_display)
        for i in range(total_lines):
            if i in import_line_indices:
                continue
            c_line = cleaned_lines[i]
            c_stripped = c_line.strip()
            if not c_stripped or re_ts_type_line.match(c_line):
                continue
            line_num = i + 1
            in_range = _in_jsx_range(line_num)

            for m in re_jsx_component.finditer(c_line):
                col = m.start()
                if col > 0 and re.match(r'[A-Za-z0-9_$\]\)]', c_line[col - 1]):
                    # Immediately preceded by identifier or bracket -> TS generic parameter
                    continue
                if not in_range:
                    prefix_s = c_line[:col].rstrip()
                    if prefix_s and not prefix_s.endswith(("=", "(", "?", ":", "&&", "||", "=>", ",", "{", ">")):
                        continue
                tag_name = m.group(1)
                end_l, is_self = self._find_jsx_tag_span(lines, i, col, tag_name)
                if end_l > line_num:
                    disp = f"<{tag_name}> [L{line_num}-{end_l}]"
                elif is_self:
                    disp = f"<{tag_name} /> [L{line_num}]"
                else:
                    disp = f"<{tag_name}> [L{line_num}]"
                jsx_elements.append((tag_name, disp))

        # Level 0: Map
        if scale == "map":
            out: List[str] = []
            if doc:
                out.append(f'"""\n{doc[:200]}\n"""')
            out.append(f"Exports: {exports_summary}")
            imp_parts: List[str] = []
            if external_imports:
                imp_parts.append(f"ext({', '.join(external_imports[:6])}{'...' if len(external_imports) > 6 else ''})")
            if local_imports:
                imp_parts.append(f"local({', '.join(local_imports[:6])}{'...' if len(local_imports) > 6 else ''})")
            if imp_parts:
                out.append(f"Imports: {'; '.join(imp_parts)}")
            if hook_counts:
                hook_summary = ", ".join(
                    f"{k} ({v})" if v > 1 else k for k, v in list(hook_counts.items())[:8]
                )
                out.append(f"Hooks: {hook_summary}")
            if jsx_elements:
                unique_tags: List[str] = []
                for tag_name, _ in jsx_elements:
                    if tag_name not in unique_tags:
                        unique_tags.append(tag_name)
                tag_summary = ", ".join(f"<{t}>" for t in unique_tags[:10])
                if len(unique_tags) > 10:
                    tag_summary += f", +{len(unique_tags) - 10} more"
                out.append(f"JSX Landmarks: {tag_summary}")
            out.append(f"Total lines: {total_lines}")
            return "\n".join(out), exports_summary

        # Level 1: Structural Skeleton
        out = []
        if doc:
            out.append(f'"""\n{doc[:300]}\n"""\n')

        if first_import_line is not None and last_import_line is not None:
            imp_span = f"[L{first_import_line}-{last_import_line}]" if last_import_line > first_import_line else f"[L{first_import_line}]"
            out.append(f"### Imports {imp_span}")
            if external_imports:
                ext_disp = ", ".join(external_imports[:12])
                if len(external_imports) > 12:
                    ext_disp += f", +{len(external_imports) - 12} more"
                out.append(f"External: {ext_disp}")
            if local_imports:
                loc_disp = ", ".join(local_imports[:12])
                if len(local_imports) > 12:
                    loc_disp += f", +{len(local_imports) - 12} more"
                out.append(f"Local: {loc_disp}")
            out.append("")

        out.append("### Structural Definitions")
        if symbols_info:
            for s in symbols_info:
                indent_str = "    " if not s["is_top"] else ""
                if s["end_line"] > s["start_line"]:
                    line_tag = f"[L{s['start_line']}-{s['end_line']}]"
                else:
                    line_tag = f"[L{s['start_line']}]"
                out.append(f"{indent_str}{s['signature']} {line_tag}")
        else:
            out.append("(No top-level component or function declarations detected)")

        if hooks_list:
            out.append("\n### Hooks")
            max_hooks = 25
            for h in hooks_list[:max_hooks]:
                out.append(f"- {h['display']}")
            if len(hooks_list) > max_hooks:
                out.append(f"... (+{len(hooks_list) - max_hooks} more hooks)")

        if return_landmarks or jsx_elements:
            out.append("\n### JSX Landmarks")
            for rl in return_landmarks[:10]:
                out.append(f"- {rl}")
            if len(return_landmarks) > 10:
                out.append(f"... (+{len(return_landmarks) - 10} more returns)")
            max_jsx = 25
            for _, disp in jsx_elements[:max_jsx]:
                out.append(f"- {disp}")
            if len(jsx_elements) > max_jsx:
                out.append(f"... (+{len(jsx_elements) - max_jsx} more JSX landmarks)")

        return "\n".join(out), exports_summary

    def _fallback_extract(
        self,
        file_path: str,
        content: str,
        scale: str,
        symbol: Optional[str]
    ) -> Tuple[str, str]:
        """Stdlib regex structural fallback when tree-sitter parser is unavailable or unsupported."""
        self.last_used_fallback = True
        ext = os.path.splitext(file_path)[1].lower()
        lines = content.splitlines(keepends=True)
        total_lines = len(lines)
        local_deps = self._find_local_deps(None, content, ext)
        doc = self._extract_leading_comment(content, ext)

        control_keywords = {
            "if", "else", "for", "while", "switch", "catch", "finally",
            "try", "with", "return", "throw", "typeof", "delete", "new",
            "await", "super", "import", "export", "sizeof", "alignof"
        }

        is_js_ts = ext in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
        is_go = ext == ".go"
        is_rust = ext == ".rs"
        is_java_cs = ext in {".java", ".cs"}
        is_c_cpp = ext in {".c", ".h", ".cpp", ".hpp", ".cc", ".cxx"}
        is_py = ext == ".py"

        re_js_container = re.compile(
            r'^\s*(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:abstract\s+)?'
            r'(class|interface|type|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)'
        )
        re_js_fn = re.compile(
            r'^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]*>)?\s*\('
        )
        re_js_arrow = re.compile(
            r'^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=]+)?=\s*'
            r'(?:async\s*)?(?:<[^>]*>)?\s*(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>'
        )
        re_js_method = re.compile(
            r'^\s*(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set)\s+)*'
            r'([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]*>)?\s*\([^;]*\)\s*(?::\s*[^\{;]+)?\s*\{'
        )
        re_go_fn = re.compile(
            r'^\s*func\s+(?:\([^)]*\b([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*\('
        )
        re_go_type = re.compile(
            r'^\s*type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(struct|interface)\b'
        )
        re_rs_fn = re.compile(
            r'^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:extern\s+"[^"]*"\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)'
        )
        re_rs_type = re.compile(
            r'^\s*(?:pub(?:\([^)]*\))?\s+)?(struct|enum|trait|mod|type)\s+([A-Za-z_][A-Za-z0-9_]*)'
        )
        re_rs_impl = re.compile(
            r'^\s*impl(?:<[^>]*>)?\s+(?:[A-Za-z0-9_:<>]+\s+for\s+)?([A-Za-z_][A-Za-z0-9_]*)'
        )
        re_jcs_type = re.compile(
            r'^\s*(?:(?:public|private|protected|internal|static|final|abstract|sealed|partial)\s+)*'
            r'(class|interface|enum|record|struct)\s+([A-Za-z_][A-Za-z0-9_]*)'
        )
        re_jcs_method = re.compile(
            r'^\s*(?:(?:public|private|protected|internal|static|final|abstract|virtual|override|async|synchronized)\s+)+'
            r'[A-Za-z0-9_<>\[\],\s\?]+\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*(?:throws\s+[^{]+)?\s*\{'
        )
        re_cc_type = re.compile(
            r'^\s*(?:typedef\s+)?(struct|class|enum|namespace|union)\s+([A-Za-z_][A-Za-z0-9_]*)'
        )
        re_cc_fn = re.compile(
            r'^\s*(?:(?:static|inline|virtual|explicit|constexpr|extern|friend)\s+)*'
            r'[A-Za-z_][A-Za-z0-9_:*&<>\s]*?\s+([A-Za-z_][A-Za-z0-9_:~]*)\s*\([^;]*\)\s*(?:const|override|final|noexcept|\s)*\{'
        )
        re_py_def = re.compile(r'^\s*(?:async\s+)?(def|class)\s+([A-Za-z_][A-Za-z0-9_]*)')

        raw_matches: List[Dict[str, Any]] = []
        for idx, raw_line in enumerate(lines):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith(("//", "/*", "*", "#")):
                continue

            name: Optional[str] = None
            parent_hint: Optional[str] = None
            is_container = False
            use_indent = False

            if is_py:
                m = re_py_def.match(raw_line)
                if m:
                    is_container = (m.group(1) == "class")
                    name = m.group(2)
                    use_indent = True
            elif is_js_ts:
                m = re_js_container.match(raw_line)
                if m:
                    is_container = m.group(1) in ("class", "interface", "enum")
                    name = m.group(2)
                else:
                    m = re_js_fn.match(raw_line) or re_js_arrow.match(raw_line)
                    if m:
                        name = m.group(1)
                    else:
                        m = re_js_method.match(raw_line)
                        if m and m.group(1) not in control_keywords:
                            name = m.group(1)
            elif is_go:
                m = re_go_type.match(raw_line)
                if m:
                    is_container = True
                    name = m.group(1)
                else:
                    m = re_go_fn.match(raw_line)
                    if m:
                        parent_hint = m.group(1)
                        name = m.group(2)
            elif is_rust:
                m = re_rs_impl.match(raw_line)
                if m:
                    is_container = True
                    name = m.group(1)
                else:
                    m = re_rs_type.match(raw_line)
                    if m:
                        is_container = m.group(1) in ("struct", "enum", "trait", "mod")
                        name = m.group(2)
                    else:
                        m = re_rs_fn.match(raw_line)
                        if m:
                            name = m.group(1)
            elif is_java_cs:
                m = re_jcs_type.match(raw_line)
                if m:
                    is_container = True
                    name = m.group(2)
                else:
                    m = re_jcs_method.match(raw_line)
                    if m and m.group(1) not in control_keywords:
                        name = m.group(1)
            elif is_c_cpp:
                m = re_cc_type.match(raw_line)
                if m:
                    is_container = True
                    name = m.group(2)
                else:
                    m = re_cc_fn.match(raw_line)
                    if m and m.group(1) not in control_keywords:
                        name = m.group(1)
            else:
                # Generic fallback for other brace/def languages
                m = re_js_fn.match(raw_line) or re_go_fn.match(raw_line) or re_rs_fn.match(raw_line)
                if m:
                    name = m.groups()[-1]

            if not name:
                continue

            start_l = idx + 1
            while start_l > 1 and lines[start_l - 2].lstrip().startswith(("@", "#[")):
                start_l -= 1

            if use_indent:
                end_l = self._find_indent_span(lines, idx)
            elif "{" in raw_line or (idx + 1 < total_lines and "{" in lines[idx + 1]):
                end_l = self._find_brace_span(lines, idx)
            else:
                end_l = idx + 1

            sig = stripped.split("{")[0].rstrip()
            if sig.endswith(":"):
                pass
            raw_matches.append({
                "name": name,
                "parent_hint": parent_hint,
                "signature": sig,
                "start_line": start_l,
                "end_line": max(start_l, end_l),
                "decl_line": idx + 1,
                "is_container": is_container,
            })

        # Fallback next-symbol end-line clamping when a block failed to find closing brace
        for i, item in enumerate(raw_matches):
            if item["end_line"] == total_lines and i + 1 < len(raw_matches) and not item["is_container"]:
                nxt = raw_matches[i + 1]["start_line"] - 1
                if nxt >= item["start_line"]:
                    item["end_line"] = nxt

        # Assign parent container hierarchy
        symbols_info: List[Dict[str, Any]] = []
        container_stack: List[Tuple[str, int]] = []
        for item in raw_matches:
            cur_line = item["decl_line"]
            while container_stack and cur_line > container_stack[-1][1]:
                container_stack.pop()

            parent_name = item["parent_hint"] or (container_stack[-1][0] if container_stack else None)
            is_top = parent_name is None
            full_name = f"{parent_name}.{item['name']}" if parent_name else item["name"]

            symbols_info.append({
                "name": item["name"],
                "full_name": full_name,
                "signature": item["signature"],
                "start_line": item["start_line"],
                "end_line": item["end_line"],
                "doc": "",
                "is_top": is_top,
            })

            if item["is_container"] and item["end_line"] > cur_line:
                container_stack.append((item["name"], item["end_line"]))

        exported_names = [s["name"] for s in symbols_info if s["is_top"]]
        exports_summary = ", ".join(exported_names[:8]) if exported_names else "None"
        if len(exported_names) > 8:
            exports_summary += f", +{len(exported_names)-8} more"

        # Level 2: Surgical Symbol Slice
        if symbol:
            slice_text = self._extract_symbol_slice(symbols_info, symbol, lines)
            if slice_text:
                return slice_text, exports_summary
            return f"❌ [TokenBouncer Scout]: Symbol '{symbol}' not found in {os.path.basename(file_path)}", exports_summary

        # Level 0: Map
        if scale == "map":
            out = []
            if doc:
                out.append(f'"""\n{doc[:200]}\n"""')
            out.append(f"Exports: {exports_summary}")
            if local_deps:
                out.append(f"Local deps: {', '.join(local_deps[:6])}")
            out.append(f"Total lines: {total_lines}")
            return "\n".join(out), exports_summary

        # Level 1: Structural Skeleton
        out = []
        if doc:
            out.append(f'"""\n{doc[:300]}\n"""\n')
        if local_deps:
            out.append(f"### Local Dependencies: {', '.join(local_deps[:8])}\n")

        if symbols_info:
            out.append("### Structural Definitions")
            for s in symbols_info:
                indent = "    " if not s["is_top"] else ""
                line_tag = f"[L{s['start_line']}-{s['end_line']}]"
                out.append(f"{indent}{s['signature']} {line_tag}")
            return "\n".join(out), exports_summary

        # Zero-symbol plain config/text fallback with consistent [L1-<n>] header
        preview_end = min(total_lines, 40)
        if total_lines == 0:
            out.append("### Structural Overview [L0-0] (Empty file)")
        else:
            out.append(f"### Structural Overview [L1-{total_lines}] (Total lines: {total_lines})")
            out.append(f"### Preview [L1-{preview_end}]")
            for l_num in range(1, preview_end + 1):
                raw_ln = lines[l_num - 1].rstrip()
                if len(raw_ln) > 300:
                    raw_ln = raw_ln[:300] + "… [truncated]"
                out.append(f"{l_num}: {raw_ln}")
            if total_lines > preview_end:
                out.append(f"... ({total_lines - preview_end} more lines; use bouncer_peek for specific ranges)")

        return "\n".join(out), "None"


class LocalScout:
    """Unified Code Scout Engine (Multi-Scale AST & Deterministic Directory Listing)."""

    _NOISE_DIRS = {
        ".git", ".tokenbouncer", "__pycache__", "node_modules", ".venv", "venv",
        ".pytest_cache", ".ruff_cache", "dist", "build", ".next", "target"
    }

    def __init__(self):
        self.extractor = TreeSitterExtractor()

    @classmethod
    def _is_noise_path(cls, rel_path: str) -> bool:
        parts = rel_path.replace("\\", "/").split("/")
        for part in parts[:-1]:
            if part in cls._NOISE_DIRS or part.endswith(".egg-info"):
                return True
        return False

    def _scout_directory_or_glob(
        self,
        resolved_path: str,
        query: Optional[str],
        cwd: Optional[str]
    ) -> str:
        """Deterministically lists files in a directory or glob pattern with optional query filtering."""
        is_glob = any(ch in resolved_path for ch in ["*", "?", "["])
        try:
            if is_glob:
                static_prefix = self._extract_glob_static_prefix(resolved_path)
                validate_workspace_path(static_prefix, cwd=cwd, allow_cache=True)
                workspace_root = resolve_workspace_root(target_path=static_prefix, cwd=cwd)
            else:
                validated_dir = validate_workspace_path(resolved_path, cwd=cwd, allow_cache=True)
                resolved_path = str(validated_dir)
                workspace_root = resolve_workspace_root(target_path=resolved_path, cwd=cwd)
        except (PermissionError, ValueError) as exc:
            logger.warning("Blocked directory/glob scout for %r (cwd=%r): %s", resolved_path, cwd, exc)
            return f"🛡️ [Access Denied]: {exc}"

        root_str = str(workspace_root)
        if cwd and os.path.isdir(cwd):
            base_dir = os.path.abspath(cwd)
        elif os.path.isdir(resolved_path):
            base_dir = resolved_path
        else:
            base_dir = root_str

        discovered: List[str] = []
        seen = set()

        if is_glob:
            for match in glob.glob(resolved_path, recursive=True):
                if os.path.isfile(match):
                    abs_m = os.path.abspath(match)
                    if abs_m not in seen:
                        try:
                            validated_match = validate_workspace_path(abs_m, cwd=root_str, allow_cache=True)
                            if _is_sensitive_path(validated_match) or not validated_match.is_relative_to(workspace_root):
                                logger.warning("Skipping escaping or sensitive glob match %s", abs_m)
                                continue
                        except (PermissionError, ValueError) as exc:
                            logger.warning("Skipping disallowed glob match %s: %s", abs_m, exc)
                            continue
                        try:
                            rel = os.path.relpath(abs_m, base_dir).replace("\\", "/")
                        except ValueError as exc:
                            logger.warning("Failed to compute relative path for %s against %s: %s", abs_m, base_dir, exc)
                            rel = abs_m.replace("\\", "/")
                        if not self._is_noise_path(rel):
                            seen.add(abs_m)
                            discovered.append(rel)
        elif os.path.isdir(resolved_path):
            for root, dirs, files in os.walk(resolved_path):
                filtered_dirs: List[str] = []
                for d in sorted(dirs):
                    if d in self._NOISE_DIRS or d.endswith(".egg-info"):
                        continue
                    dir_path = Path(root) / d
                    if _is_sensitive_path(dir_path):
                        logger.warning("Skipping sensitive directory %s", dir_path)
                        continue
                    try:
                        resolved_dir = dir_path.resolve(strict=False)
                        if _is_sensitive_path(resolved_dir) or not resolved_dir.is_relative_to(workspace_root):
                            logger.warning("Skipping escaping or sensitive directory %s", dir_path)
                            continue
                    except OSError as exc:
                        logger.warning("Skipping unreadable directory %s: %s", dir_path, exc)
                        continue
                    filtered_dirs.append(d)
                dirs[:] = filtered_dirs

                for fname in sorted(files):
                    full_p = os.path.abspath(os.path.join(root, fname))
                    if full_p not in seen:
                        try:
                            validated_file = validate_workspace_path(full_p, cwd=root_str, allow_cache=True)
                            if _is_sensitive_path(validated_file) or not validated_file.is_relative_to(workspace_root):
                                logger.warning("Skipping escaping or sensitive file %s", full_p)
                                continue
                        except (PermissionError, ValueError) as exc:
                            logger.warning("Skipping disallowed file %s: %s", full_p, exc)
                            continue
                        seen.add(full_p)
                        try:
                            rel = os.path.relpath(full_p, base_dir).replace("\\", "/")
                        except ValueError as exc:
                            logger.warning("Failed to compute relative path for %s against %s: %s", full_p, base_dir, exc)
                            rel = full_p.replace("\\", "/")
                        discovered.append(rel)

        discovered.sort(key=lambda p: (p.lower(), p))
        total_scanned = len(discovered)

        if query and query.strip():
            tokens = [t for t in re.split(r"[\s,/\\:]+", query.strip().lower()) if t]
            all_matched: List[Tuple[int, str]] = []
            any_matched: List[Tuple[int, int, str]] = []
            for rel in discovered:
                low_rel = rel.lower()
                low_name = os.path.basename(low_rel)
                hits = sum(1 for t in tokens if t in low_rel)
                if hits == len(tokens):
                    name_hits = sum(1 for t in tokens if t in low_name)
                    all_matched.append((-name_hits, rel))
                elif hits > 0:
                    name_hits = sum(1 for t in tokens if t in low_name)
                    any_matched.append((-hits, -name_hits, rel))
            if all_matched:
                all_matched.sort(key=lambda item: (item[0], item[1].lower(), item[1]))
                matched = [item[1] for item in all_matched]
            else:
                any_matched.sort(key=lambda item: (item[0], item[1], item[2].lower(), item[2]))
                matched = [item[2] for item in any_matched]
        else:
            matched = discovered

        max_display = 200
        shown = matched[:max_display]

        kind_label = "Glob" if is_glob else "Directory"
        lines_out = [f"📁 [TokenBouncer Scout: {kind_label} | {resolved_path}]"]
        if query and query.strip():
            lines_out.append(f'Query: "{query.strip()}" | Matched {len(matched)} of {total_scanned} files')
        else:
            lines_out.append(f"Discovered {total_scanned} files")

        if shown:
            lines_out.append("")
            for rel in shown:
                lines_out.append(f"- {rel}")
        else:
            lines_out.append("\n(No matching files found)")

        if len(matched) > max_display:
            lines_out.append(
                f'\n... and {len(matched) - max_display} more files '
                f'(total matched: {len(matched)}, scanned: {total_scanned}; pass query="..." to narrow)'
            )
        elif query and query.strip():
            lines_out.append(f"\nTotal matched: {len(matched)} / {total_scanned} scanned")
        else:
            lines_out.append(f"\nTotal: {total_scanned} files")

        body = "\n".join(lines_out)
        dir_cap_suffix = '\n... [Scout output capped at 24 KB budget — pass query="..." to narrow]'
        body_for_meter = body
        if len(body.encode("utf-8", errors="replace")) > MAX_SCOUT_OUTPUT_BYTES:
            body_for_meter = (
                _truncate_utf8_bytes(
                    body, max(0, MAX_SCOUT_OUTPUT_BYTES - len(dir_cap_suffix.encode("utf-8")))
                ).rstrip()
                + dir_cap_suffix
            )

        est_raw_chars = max(len(body), total_scanned * 400)
        target_label = os.path.basename(resolved_path.rstrip("\\/")) or resolved_path
        receipt = "🛡️ [TokenBouncer: Output Verified]"
        try:
            meter_stat = GLOBAL_METER.record(
                est_raw_chars,
                len(body_for_meter),
                tool="bouncer_scout",
                target=target_label,
                cwd=root_str,
            )
            receipt = meter_stat.get("receipt", receipt)
        except Exception as exc:
            logger.warning("Failed to record directory scout meter stats: %s", exc)

        footer = f"\n\n{receipt}"
        full_output = f"{body}{footer}"
        if len(full_output.encode("utf-8", errors="replace")) > MAX_SCOUT_OUTPUT_BYTES:
            footer_bytes = len(footer.encode("utf-8", errors="replace"))
            suffix_bytes = len(dir_cap_suffix.encode("utf-8"))
            avail_body_bytes = max(0, MAX_SCOUT_OUTPUT_BYTES - footer_bytes)
            if avail_body_bytes >= suffix_bytes:
                capped_body = _truncate_utf8_bytes(body, avail_body_bytes - suffix_bytes).rstrip() + dir_cap_suffix
                full_output = f"{capped_body}{footer}"
            if len(full_output.encode("utf-8", errors="replace")) > MAX_SCOUT_OUTPUT_BYTES:
                full_output = _truncate_utf8_bytes(full_output, MAX_SCOUT_OUTPUT_BYTES)
        return full_output

    @staticmethod
    def _extract_glob_static_prefix(raw_path: str) -> str:
        """Extracts the static directory prefix before the first wildcard segment."""
        expanded = os.path.expandvars(os.path.expanduser(raw_path))
        norm = expanded.replace("\\", "/")
        parts = norm.split("/")
        static_parts: List[str] = []
        for part in parts:
            if any(ch in part for ch in ("*", "?", "[")):
                break
            static_parts.append(part)
        if norm.startswith("/") and static_parts == [""]:
            return "/"
        if static_parts:
            prefix = "/".join(static_parts)
            if norm.startswith("/") and not prefix.startswith("/"):
                prefix = "/" + prefix
            if len(prefix) == 2 and prefix[1] == ":":
                prefix += "/"
            return prefix
        return "."

    def scout(
        self,
        path: str,
        query: Optional[str] = None,
        scale: str = "structural",
        symbol: Optional[str] = None,
        force_refresh: bool = False,
        deep_summary: bool = False,
        cwd: Optional[str] = None
    ) -> str:
        """
        Unified entrypoint:
        1. If path is a directory or glob: returns deterministic file listing.
        2. If path is a single file: extracts multi-scale AST or targeted symbol slice.
        """
        validated_cwd: Optional[str] = None
        if cwd and cwd.strip():
            try:
                validated_cwd = str(resolve_workspace_root(cwd=cwd))
            except (PermissionError, ValueError) as exc:
                logger.warning("Blocked bouncer_scout with disallowed cwd %r: %s", cwd, exc)
                return f"🛡️ [Access Denied]: {exc}"

        effective_cwd = validated_cwd or cwd
        is_glob = any(char in path for char in ("*", "?", "["))
        if is_glob:
            if _has_parent_traversal(path):
                return f"🛡️ [Access Denied]: Access denied: parent traversal in '{path}' is blocked"
            static_prefix = self._extract_glob_static_prefix(path)
            try:
                validate_workspace_path(static_prefix, cwd=effective_cwd, allow_cache=True)
                effective_root = resolve_workspace_root(target_path=static_prefix, cwd=effective_cwd)
            except (PermissionError, ValueError) as exc:
                logger.warning("Blocked glob scout for %r (cwd=%r): %s", path, cwd, exc)
                return f"🛡️ [Access Denied]: {exc}"
            expanded_path = os.path.expandvars(os.path.expanduser(path))
            if os.path.isabs(expanded_path):
                resolved_path = os.path.abspath(expanded_path)
            elif effective_cwd:
                resolved_path = os.path.abspath(os.path.join(effective_cwd, expanded_path))
            else:
                curr_cwd = Path.cwd().resolve()
                base_for_glob = str(curr_cwd) if curr_cwd.is_relative_to(effective_root) else str(effective_root)
                resolved_path = os.path.abspath(os.path.join(base_for_glob, expanded_path))
            return self._scout_directory_or_glob(resolved_path, query=query, cwd=str(effective_root))

        # Workspace path jailing before any filesystem stat/open
        try:
            validated = validate_workspace_path(path, cwd=effective_cwd, allow_cache=True)
        except (PermissionError, ValueError) as exc:
            logger.warning("Blocked bouncer_scout for %r (cwd=%r): %s", path, cwd, exc)
            return f"🛡️ [Access Denied]: {exc}"
        resolved_path = str(validated)
        try:
            effective_root = resolve_workspace_root(target_path=path, cwd=effective_cwd)
        except (PermissionError, ValueError) as exc:
            logger.warning("Falling back to file parent for scout telemetry root (%s): %s", path, exc)
            effective_root = validated.parent

        # Step A: Directory Detection
        if os.path.isdir(resolved_path):
            try:
                effective_root = resolve_workspace_root(target_path=path, cwd=effective_cwd)
            except (PermissionError, ValueError) as exc:
                logger.warning("Blocked directory scout for %r (cwd=%r): %s", path, cwd, exc)
                return f"🛡️ [Access Denied]: {exc}"
            return self._scout_directory_or_glob(resolved_path, query=query, cwd=str(effective_root))

        # Step B: Single-File Inspection
        if not os.path.isfile(resolved_path):
            return f"❌ [TokenBouncer Scout Error]: File not found: {path}"

        if is_tokenbouncer_disabled():
            try:
                with open(resolved_path, "r", encoding="utf-8", errors="replace") as f:
                    return f.read()
            except Exception as exc:
                logger.warning("Failed to read file %s in passthrough mode: %s", resolved_path, exc)
                return f"❌ [TokenBouncer Scout Error]: {str(exc)}"

        state_db = _get_state_db(str(effective_root))

        try:
            stat = os.stat(resolved_path)
            current_mtime = stat.st_mtime

            with open(resolved_path, "r", encoding="utf-8", errors="replace") as f:
                raw_content = f.read()

            raw_chars = len(raw_content)
            raw_bytes = len(raw_content.encode("utf-8", errors="replace"))
            current_hash = hashlib.sha256(raw_content.encode("utf-8", errors="replace")).hexdigest()

            # Step C: Fast-Path Bypass: If file is < 100 lines AND < 4096 bytes
            # (Applies to normal agent calls; does not override explicit scale="map", symbol slices, or forced structural AST requests)
            line_count = raw_content.count("\n") + 1
            file_size_bytes = stat.st_size
            if line_count < 100 and file_size_bytes < 4096 and not symbol and scale != "map" and not (force_refresh and scale == "structural"):
                try:
                    state_db.record_read(resolved_path, current_mtime, current_hash, "fast-path (<100L & <4KB)")
                except Exception as exc:
                    logger.warning("Failed to record fast-path read in state DB: %s", exc)
                receipt = "🛡️ [TokenBouncer: Output Verified]"
                try:
                    meter_stat = GLOBAL_METER.record(
                        raw_chars,
                        raw_chars,
                        tool="bouncer_scout",
                        target=f"{os.path.basename(resolved_path)} [fast-path]",
                        bytes_in=raw_bytes,
                        bytes_out=raw_bytes,
                        cwd=str(effective_root),
                        file_key=resolved_path,
                    )
                    receipt = meter_stat.get("receipt", receipt)
                except Exception as exc:
                    logger.warning("Failed to record fast-path meter stats: %s", exc)
                return (
                    f"🔍 [TokenBouncer Scout: FAST-PATH (<100L & <4KB) | {os.path.basename(resolved_path)}]\n\n"
                    f"{raw_content}\n\n"
                    f"{receipt}"
                )

            # Step D: Multi-Scale AST Extraction
            base_extracted_text, exports_summary = self.extractor.extract(
                resolved_path,
                raw_content,
                scale=scale,
                symbol=symbol
            )
            scale_label = "head_fallback" if self.extractor.last_used_fallback else scale.upper()
            base_name = os.path.basename(resolved_path)
            header = f"🔍 [TokenBouncer Scout: {scale_label} | {base_name}]\n"
            footer_hint = f'\n[Need exact lines for Edit? Call bouncer_peek("{base_name}", lines="start-end")]'
            scout_cap_suffix = "\n... [Scout output capped at 24 KB budget — use bouncer_peek for targeted line slices]"

            # Pre-cap body conservatively for accurate metering before receipt is formatted
            pre_overhead_bytes = (
                len(header.encode("utf-8", errors="replace"))
                + 1  # "\n" between header and extracted_text
                + 2  # "\n\n" before receipt
                + len(footer_hint.encode("utf-8", errors="replace"))
            )
            extracted_text = base_extracted_text
            if len(base_extracted_text.encode("utf-8", errors="replace")) + pre_overhead_bytes > MAX_SCOUT_OUTPUT_BYTES:
                suffix_bytes = len(scout_cap_suffix.encode("utf-8"))
                prelim_budget = max(0, MAX_SCOUT_OUTPUT_BYTES - pre_overhead_bytes - suffix_bytes)
                extracted_text = _truncate_utf8_bytes(base_extracted_text, prelim_budget).rstrip() + scout_cap_suffix

            # Update SQLite session_reads record passively (strict fail-open)
            try:
                state_db.record_read(resolved_path, current_mtime, current_hash, exports_summary)
            except Exception as exc:
                logger.warning("Failed to record scout read in state DB: %s", exc)

            chars_out = len(extracted_text)
            bytes_out = len(extracted_text.encode("utf-8", errors="replace"))
            receipt = "🛡️ [TokenBouncer: Output Verified]"
            try:
                meter_stat = GLOBAL_METER.record(
                    raw_chars,
                    chars_out,
                    tool="bouncer_scout",
                    target=base_name,
                    bytes_in=raw_bytes,
                    bytes_out=bytes_out,
                    cwd=str(effective_root),
                    file_key=resolved_path,
                )
                receipt = meter_stat.get("receipt", receipt)
            except Exception as exc:
                logger.warning("Failed to record scout meter stats: %s", exc)

            footer = f"\n\n{receipt}{footer_hint}"
            full_output = f"{header}\n{extracted_text}{footer}"
            if len(full_output.encode("utf-8", errors="replace")) > MAX_SCOUT_OUTPUT_BYTES:
                exact_overhead_bytes = (
                    len(header.encode("utf-8", errors="replace"))
                    + 1  # "\n" between header and body
                    + len(footer.encode("utf-8", errors="replace"))
                )
                avail_body_bytes = max(0, MAX_SCOUT_OUTPUT_BYTES - exact_overhead_bytes)
                suffix_bytes = len(scout_cap_suffix.encode("utf-8"))
                if avail_body_bytes >= suffix_bytes:
                    capped_body = (
                        _truncate_utf8_bytes(base_extracted_text, avail_body_bytes - suffix_bytes).rstrip()
                        + scout_cap_suffix
                    )
                    full_output = f"{header}\n{capped_body}{footer}"
                if len(full_output.encode("utf-8", errors="replace")) > MAX_SCOUT_OUTPUT_BYTES:
                    full_output = _truncate_utf8_bytes(full_output, MAX_SCOUT_OUTPUT_BYTES)

            return full_output

        except Exception as exc:
            logger.warning("Failed to scout file %s: %s", resolved_path, exc)
            return f"❌ [TokenBouncer Scout Error]: {str(exc)}"


GLOBAL_SCOUT = LocalScout()

def scout_file(
    file_path: str,
    query: Optional[str] = None,
    scale: str = "structural",
    symbol: Optional[str] = None,
    force_refresh: bool = False,
    deep_summary: bool = False,
    cwd: Optional[str] = None
) -> str:
    """Wrapper function for tool invocation."""
    return GLOBAL_SCOUT.scout(
        file_path,
        query=query,
        scale=scale,
        symbol=symbol,
        force_refresh=force_refresh,
        deep_summary=deep_summary,
        cwd=cwd
    )
